"""Entry Expert: selects candidate instruments, then researches raw candles before decisions."""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from app.agents.base import AgentResult, BaseAgent
from app.agents.prompts import build_entry_prompt
from app.agents.tools import (
    ENTRY_ANALYSIS_TOOLS,
    ENTRY_COUNCIL_ANALYSIS_TOOLS,
    ENTRY_SELECTION_TOOLS,
    dispatch_tool,
    parse_tool_arguments,
    validate_tool_call,
)
from app.providers.openai_compatible import AIClient
from config.instruments import WATCHLIST, resolve_canonical_instrument
from config.timeframes import TIMEFRAMES

logger = logging.getLogger(__name__)


class EntryExpert(BaseAgent):
    """Chooses pairs from summary + news, then requires raw-candle analysis per choice."""

    name = "entry_expert"
    role = "Entry Expert"

    def run(self, context: dict[str, Any]) -> AgentResult:
        started = time.monotonic()
        ai_client: AIClient | None = context.get("ai_client")
        summaries: dict[str, Any] = context.get("summaries") or {}
        hard_limits: dict[str, Any] = context.get("hard_limits") or {}
        usage: dict[str, Any] = context.get("usage") or {}
        costs: dict[str, Any] = context.get("costs") or {}
        news_biases: dict[str, Any] = context.get("news_biases") or {}
        news_details: dict[str, Any] = context.get("news_details") or {}
        proposal_mode = bool(context.get("proposal_mode", False))
        max_steps = max(1, int(context.get("max_agent_steps") or 20))
        details_map = context.get("details_map")
        candles_cache = context.get("candles_cache") or {}
        eligible = [inst for inst in WATCHLIST if inst in summaries]

        if not eligible:
            return AgentResult(
                status="skip", agent_name=self.name, summary="No eligible instruments to analyze.",
                data={"decisions": [], "proposals": [], "entry_analyses": [], "selected_instruments": [], "steps_used": 0},
                latency_ms=int((time.monotonic() - started) * 1000),
            )
        if ai_client is None or not ai_client.configured:
            return AgentResult(
                status="error", agent_name=self.name, summary="AI client is not configured.",
                data={"decisions": [], "proposals": [], "entry_analyses": [], "selected_instruments": [], "steps_used": 0},
                latency_ms=int((time.monotonic() - started) * 1000),
            )

        decisions: list[dict[str, Any]] = []
        proposals: list[dict[str, Any]] = []
        entry_analyses: list[dict[str, Any]] = []
        candles_fetched: list[dict[str, Any]] = []
        selection_reason = ""
        total_steps = 0

        # Stage one: pair selection is based on the complete eligible summary and news details.
        from app.agents.handlers import register_tool_handlers

        selection_context = register_tool_handlers({**context, "eligible_instruments": eligible})
        selection_messages = build_entry_prompt(
            summaries=summaries,
            hard_limits=hard_limits,
            usage=usage,
            costs=costs,
            news_biases=news_biases,
            proposal_mode=proposal_mode,
            news_details=news_details,
        )
        selected: list[str] = []
        selection_done = False
        for _ in range(max_steps):
            total_steps += 1
            call_res = self._call_ai(
                ai_client=ai_client,
                messages=selection_messages,
                tools=ENTRY_SELECTION_TOOLS,
                tool_choice="required",
                temperature=0.2,
            )
            if not call_res["ok"]:
                return self._failure(
                    started, "error", f"Entry pair selection failed: {call_res['error']}",
                    decisions, proposals, entry_analyses, [], total_steps,
                )
            assistant_msg = call_res["message"]
            tool_calls = assistant_msg.get("tool_calls") or []
            selection_messages.append({
                "role": "assistant", "content": assistant_msg.get("content") or "",
                **({"tool_calls": tool_calls} if tool_calls else {}),
            })
            if not tool_calls:
                break
            for tc in tool_calls:
                tc_id = str(tc.get("id") or f"select_{total_steps}")
                func = tc.get("function") or {}
                tool_name = str(func.get("name") or "")
                args = parse_tool_arguments(func.get("arguments") or "{}")
                valid, error = validate_tool_call(tool_name, args, ENTRY_SELECTION_TOOLS)
                if valid:
                    result = dispatch_tool(tool_name, args, selection_context)
                else:
                    result = {"status": "rejected", "error": error}
                selection_messages.append({
                    "role": "tool", "tool_call_id": tc_id,
                    "content": json.dumps(result, ensure_ascii=False, default=str),
                })
                decisions.append({"tool": tool_name, "instrument": "", "args": args, "result": result})
                if tool_name == "select_instruments" and result.get("status") == "selected":
                    selected = list(result.get("instruments") or [])
                    selection_reason = str(result.get("reason") or "")
                    selection_done = True
            if selection_done:
                break

        if not selection_done:
            result = self._failure(
                started, "incomplete", "Entry did not complete the required pair-selection stage.",
                decisions, proposals, entry_analyses, selected, total_steps,
            )
            result.data["incomplete_instruments"] = []
            return result

        if not selected:
            return AgentResult(
                status="ok",
                agent_name=self.name,
                summary="Entry selected no instruments for raw-candle analysis.",
                data={
                    "decisions": decisions,
                    "proposals": [],
                    "entry_analyses": [],
                    "selected_instruments": [],
                    "selection_reason": selection_reason,
                    "candles_fetched": [],
                    "steps_used": total_steps,
                    "hit_step_cap": False,
                    "incomplete_instruments": [],
                },
                latency_ms=int((time.monotonic() - started) * 1000),
            )

        # Stage two: feed each selected pair all seven x 60 raw candles in its own prompt.
        # A separate call per pair avoids a giant combined prompt when Entry selects many pairs.
        incomplete_pairs: list[str] = []
        active_tools = ENTRY_COUNCIL_ANALYSIS_TOOLS if proposal_mode else ENTRY_ANALYSIS_TOOLS
        for position, instrument in enumerate(selected):
            if total_steps >= max_steps:
                for remaining in selected[position:]:
                    if remaining not in incomplete_pairs:
                        incomplete_pairs.append(remaining)
                    decisions.append({
                        "tool": "raw_review",
                        "instrument": remaining,
                        "args": {},
                        "result": {
                            "status": "incomplete",
                            "error": "Agent step budget exhausted before raw review.",
                        },
                    })
                break

            per_tf = candles_cache.get(instrument) or {}
            raw_by_tf = {tf: list((per_tf.get(tf) or [])[-60:]) for tf in TIMEFRAMES}
            missing = [tf for tf in TIMEFRAMES if len(raw_by_tf[tf]) < 60]
            if missing:
                incomplete_pairs.append(instrument)
                decisions.append({
                    "tool": "raw_review", "instrument": instrument, "args": {},
                    "result": {"status": "incomplete", "missing_timeframes": missing},
                })
                continue

            from app.agents.handlers import register_tool_handlers

            raw_review = {
                "instrument": instrument,
                "candles_by_timeframe": raw_by_tf,
                "counts": {tf: len(raw_by_tf[tf]) for tf in TIMEFRAMES},
                "first_timestamp": {
                    tf: str(raw_by_tf[tf][0].get("snapshotTimeUTC") or raw_by_tf[tf][0].get("snapshotTime") or "")
                    for tf in TIMEFRAMES
                },
                "last_timestamp": {
                    tf: str(raw_by_tf[tf][-1].get("snapshotTimeUTC") or raw_by_tf[tf][-1].get("snapshotTime") or "")
                    for tf in TIMEFRAMES
                },
            }
            pair_context = register_tool_handlers(
                {
                    **context,
                    "eligible_instruments": eligible,
                    "selected_instruments": [instrument],
                    "require_raw_review": True,
                    "required_timeframes": TIMEFRAMES,
                    "reviewed_raw": {instrument: raw_review},
                    "analyzed_instruments": set(),
                    "entry_analyses": [],
                }
            )
            messages = build_entry_prompt(
                summaries={instrument: summaries[instrument]},
                hard_limits=hard_limits,
                usage=usage,
                costs={instrument: costs.get(instrument, {})},
                news_biases={instrument: news_biases.get(instrument, {})},
                proposal_mode=proposal_mode,
                news_details={instrument: news_details.get(instrument, {})},
                selected_instruments=[instrument],
                raw_candles={instrument: raw_by_tf},
            )
            pair_decisions_start = len(decisions)
            pair_proposals_start = len(proposals)
            pair_complete = False
            remaining_pair_steps = max_steps - total_steps
            remaining_pairs = max(1, len(selected) - position)
            pair_step_budget = max(1, remaining_pair_steps // remaining_pairs)

            for _ in range(pair_step_budget):
                total_steps += 1
                call_res = self._call_ai(
                    ai_client=ai_client,
                    messages=messages,
                    tools=active_tools,
                    tool_choice="auto",
                    temperature=0.2,
                )
                if not call_res["ok"]:
                    incomplete_pairs.append(instrument)
                    decisions.append({
                        "tool": "analysis_error", "instrument": instrument, "args": {},
                        "result": {"status": "error", "error": call_res["error"]},
                    })
                    break

                assistant_msg = call_res["message"]
                tool_calls = assistant_msg.get("tool_calls") or []
                messages.append({
                    "role": "assistant", "content": assistant_msg.get("content") or "",
                    **({"tool_calls": tool_calls} if tool_calls else {}),
                })
                if not tool_calls:
                    pair_complete = instrument in pair_context["analyzed_instruments"] and any(
                        decision.get("instrument") == instrument
                        and decision.get("tool") in {"propose_setup", "skip"}
                        and decision.get("result", {}).get("status") in {"proposed", "skipped"}
                        for decision in decisions[pair_decisions_start:]
                    )
                    break

                for tc in tool_calls:
                    tc_id = str(tc.get("id") or f"call_{total_steps}")
                    func = tc.get("function") or {}
                    tool_name = str(func.get("name") or "")
                    args = parse_tool_arguments(func.get("arguments") or "{}")
                    canonical_inst = resolve_canonical_instrument(str(args.get("instrument") or instrument), details_map)
                    valid, error = validate_tool_call(tool_name, args, active_tools)
                    if valid:
                        result = dispatch_tool(tool_name, args, pair_context)
                    else:
                        result = {"status": "rejected", "error": error}
                    if tool_name in {"get_candles", "get_candles_mtf"}:
                        candles_fetched.append({
                            "instrument": canonical_inst,
                            "timeframe": args.get("timeframe"),
                            "timeframes": args.get("timeframes", []),
                            "count": args.get("count", 60),
                        })
                    else:
                        decisions.append({"tool": tool_name, "instrument": canonical_inst, "args": args, "result": result})
                        if tool_name == "propose_setup" and result.get("status") == "proposed":
                            proposals.append(result)
                        if tool_name in {"propose_setup", "skip"} and result.get("status") in {"proposed", "skipped"}:
                            pair_complete = instrument in pair_context["analyzed_instruments"]
                    messages.append({
                        "role": "tool", "tool_call_id": tc_id,
                        "content": json.dumps(result, ensure_ascii=False, default=str),
                    })

                if pair_complete:
                    break

            # Include only the Python-generated audit metadata, not the full candles, in reports.
            pair_report = next(
                (a for a in pair_context.get("entry_analyses", []) if a.get("instrument") == instrument),
                None,
            )
            if pair_report:
                entry_analyses.append(pair_report)
            if not pair_complete or pair_proposals_start == len(proposals) and not any(
                decision.get("tool") == "skip" and decision.get("instrument") == instrument
                and decision.get("result", {}).get("status") == "skipped"
                for decision in decisions[pair_decisions_start:]
            ):
                if instrument not in incomplete_pairs:
                    incomplete_pairs.append(instrument)

        hit_step_cap = bool(incomplete_pairs)
        status = "incomplete" if hit_step_cap else "ok"
        proposed = len(proposals)
        skipped = sum(1 for d in decisions if d["tool"] == "skip" and d["result"].get("status") == "skipped")
        rejected = sum(1 for d in decisions if d["result"].get("status") in {"rejected", "error", "incomplete"})
        summary_tail = f"{proposed} proposed" if proposal_mode else "analysis complete"
        summary = (
            f"Entry selected {len(selected)} pair(s), completed raw analysis for "
            f"{len(entry_analyses)}, {summary_tail}, {skipped} skipped, {rejected} rejected."
        )
        if incomplete_pairs:
            summary += f" Incomplete: {', '.join(dict.fromkeys(incomplete_pairs))}."
        return AgentResult(
            status=status,
            agent_name=self.name,
            summary=summary,
            data={
                "decisions": decisions,
                "proposals": proposals,
                "entry_analyses": entry_analyses,
                "selected_instruments": selected,
                "selection_reason": selection_reason,
                "candles_fetched": candles_fetched,
                "steps_used": total_steps,
                "hit_step_cap": hit_step_cap,
                "incomplete_instruments": list(dict.fromkeys(incomplete_pairs)),
            },
            latency_ms=int((time.monotonic() - started) * 1000),
        )

    @staticmethod
    def _failure(
        started: float,
        status: str,
        summary: str,
        decisions: list[dict[str, Any]],
        proposals: list[dict[str, Any]],
        analyses: list[dict[str, Any]],
        selected: list[str],
        steps: int,
    ) -> AgentResult:
        return AgentResult(
            status=status,
            agent_name="entry_expert",
            summary=summary,
            data={
                "decisions": decisions,
                "proposals": proposals,
                "entry_analyses": analyses,
                "selected_instruments": selected,
                "steps_used": steps,
                "hit_step_cap": True,
            },
            latency_ms=int((time.monotonic() - started) * 1000),
        )

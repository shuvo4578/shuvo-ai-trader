"""Management Expert (Agent 5): independent open-position tactical manager."""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from app.agents.base import AgentResult, BaseAgent
from app.agents.prompts import build_management_prompt
from app.agents.tools import (
    MANAGEMENT_TOOLS,
    dispatch_tool,
    parse_tool_arguments,
    validate_tool_call,
)
from app.providers.openai_compatible import AIClient
from config.instruments import resolve_canonical_instrument

logger = logging.getLogger(__name__)


class ManagementExpert(BaseAgent):
    """Manages open ledger positions independently with unrestricted discretion."""

    name = "management_expert"
    role = "Management Expert"

    def run(self, context: dict[str, Any]) -> AgentResult:
        started = time.monotonic()
        ai_client: AIClient | None = context.get("ai_client")
        positions: list[dict[str, Any]] = context.get("positions") or []
        summaries: dict[str, Any] = context.get("summaries") or {}
        hard_limits: dict[str, Any] = context.get("hard_limits") or {}
        usage: dict[str, Any] = context.get("usage") or {}
        costs: dict[str, Any] = context.get("costs") or {}
        news_biases: dict[str, Any] = context.get("news_biases") or {}
        max_steps: int = max(1, int(context.get("max_agent_steps") or 20))
        ledger = context.get("ledger")
        details_map = context.get("details_map")

        if context.get("broker_positions_verified") is False:
            return AgentResult(
                status="error",
                agent_name=self.name,
                summary="Broker positions are not verified; management actions are blocked.",
                data={"actions": [], "steps_used": 0, "hit_step_cap": False, "unreviewed_deals": [
                    str(pos.get("deal_id") or pos.get("dealId") or "")
                    for pos in positions
                    if pos.get("deal_id") or pos.get("dealId")
                ]},
                latency_ms=int((time.monotonic() - started) * 1000),
            )

        if not positions:
            return AgentResult(
                status="skip",
                agent_name=self.name,
                summary="No open positions to manage.",
                data={"actions": [], "steps_used": 0},
                latency_ms=int((time.monotonic() - started) * 1000),
            )

        if ai_client is None or not ai_client.configured:
            return AgentResult(
                status="error",
                agent_name=self.name,
                summary="AI client is not configured.",
                data={"actions": [], "steps_used": 0},
                latency_ms=int((time.monotonic() - started) * 1000),
            )

        deal_to_inst: dict[str, str] = {}
        for pos in positions:
            did = str(pos.get("deal_id") or pos.get("dealId") or "")
            raw = str(pos.get("instrument") or pos.get("epic") or "")
            if did and raw:
                deal_to_inst[did] = resolve_canonical_instrument(raw, details_map)

        messages = build_management_prompt(
            positions=positions,
            summaries=summaries,
            hard_limits=hard_limits,
            usage=usage,
            costs=costs,
            news_biases=news_biases,
        )

        actions: list[dict[str, Any]] = []
        candles_fetched: list[dict[str, Any]] = []
        steps_used = 0
        reviewed_deals: set[str] = set()
        acted_deals: set[str] = set()
        all_deals = set(deal_to_inst)
        stopped_early = False
        action_tools = {
            "keep_position", "modify_position", "scale_in", "scale_out",
            "close_position", "reverse_position",
        }

        for step in range(max_steps):
            steps_used = step + 1
            call_res = self._call_ai(
                ai_client=ai_client,
                messages=messages,
                tools=MANAGEMENT_TOOLS,
                tool_choice="auto",
                temperature=0.2,
            )

            if not call_res["ok"]:
                err = call_res["error"]
                if not ai_client.supports_tool_calling:
                    return AgentResult(
                        status="error",
                        agent_name=self.name,
                        summary=f"Endpoint does not support tool calling; no management actions sent. ({err})",
                        data={"actions": actions, "steps_used": steps_used, "tool_calling_unsupported": True},
                        latency_ms=int((time.monotonic() - started) * 1000),
                    )
                return AgentResult(
                    status="error",
                    agent_name=self.name,
                    summary=f"Management Expert AI call failed on step {steps_used}: {err}",
                    data={"actions": actions, "steps_used": steps_used},
                    latency_ms=int((time.monotonic() - started) * 1000),
                )

            assistant_msg = call_res["message"]
            tool_calls = assistant_msg.get("tool_calls") or []

            messages.append(
                {
                    "role": "assistant",
                    "content": assistant_msg.get("content") or "",
                    **({"tool_calls": tool_calls} if tool_calls else {}),
                }
            )

            if not tool_calls:
                stopped_early = True
                break

            for tc in tool_calls:
                tc_id = str(tc.get("id") or f"call_{steps_used}")
                func = tc.get("function") or {}
                tool_name = str(func.get("name") or "")
                raw_args = func.get("arguments") or "{}"
                parsed_args = parse_tool_arguments(raw_args)

                deal_id = str(parsed_args.get("deal_id") or "")
                inst = deal_to_inst.get(deal_id, "")
                if not inst and ledger is not None and deal_id:
                    entry = ledger.get_position(deal_id) or {}
                    if entry.get("epic"):
                        inst = resolve_canonical_instrument(str(entry.get("epic")), details_map)

                if tool_name in action_tools and deal_id in acted_deals:
                    tool_result = {
                        "status": "rejected",
                        "error": f"A position action for deal '{deal_id}' was already accepted this cycle.",
                    }
                    actions.append({
                        "tool": tool_name,
                        "deal_id": deal_id,
                        "instrument": inst,
                        "args": parsed_args,
                        "result": tool_result,
                    })
                else:
                    is_valid, val_err = validate_tool_call(tool_name, parsed_args, MANAGEMENT_TOOLS)
                    if not is_valid:
                        tool_result = {"status": "rejected", "error": val_err}
                        actions.append({
                            "tool": tool_name,
                            "deal_id": deal_id,
                            "instrument": inst,
                            "args": parsed_args,
                            "result": tool_result,
                        })
                    else:
                        tool_result = dispatch_tool(tool_name, parsed_args, context)
                        if tool_name == "get_candles":
                            candles_fetched.append({
                                "instrument": resolve_canonical_instrument(
                                    str(parsed_args.get("instrument") or ""), details_map
                                ),
                                "timeframe": parsed_args.get("timeframe", ""),
                                "count": parsed_args.get("count", 200),
                            })
                        elif tool_name == "get_candles_mtf":
                            candles_fetched.append({
                                "instrument": resolve_canonical_instrument(
                                    str(parsed_args.get("instrument") or ""), details_map
                                ),
                                "timeframes": parsed_args.get("timeframes", []),
                                "count": parsed_args.get("count", 60),
                            })
                        else:
                            resolved_inst = str(tool_result.get("instrument") or inst)
                            actions.append({
                                "tool": tool_name,
                                "deal_id": deal_id,
                                "instrument": resolved_inst,
                                "args": parsed_args,
                                "result": tool_result,
                            })
                            status = str(tool_result.get("status") or "").lower()
                            if tool_name in action_tools and status in {
                                "kept", "filled", "closed", "modified", "scaled_in", "scaled_out", "reversed"
                            }:
                                acted_deals.add(deal_id)
                                reviewed_deals.add(deal_id)

                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "content": json.dumps(tool_result, default=str),
                    }
                )

        hit_step_cap = (not stopped_early) and steps_used >= max_steps
        unreviewed_deals = sorted(all_deals - reviewed_deals)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        summary = f"Management Expert completed in {steps_used} step(s): {len(actions)} position action(s)."
        if hit_step_cap:
            summary = (
                f"Management Expert hit the {max_steps}-step cap with "
                f"{len(unreviewed_deals)} deal(s) unreviewed."
            )
        return AgentResult(
            status="incomplete" if hit_step_cap else "ok",
            agent_name=self.name,
            summary=summary,
            data={
                "actions": actions,
                "candles_fetched": candles_fetched,
                "steps_used": steps_used,
                "hit_step_cap": hit_step_cap,
                "unreviewed_deals": unreviewed_deals,
            },
            latency_ms=elapsed_ms,
        )

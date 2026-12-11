"""Risk & Portfolio Officer (Agent 3): independent correlation, cost, and exposure auditor."""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from app.agents.base import AgentResult, BaseAgent
from app.agents.prompts import build_risk_officer_prompt
from app.agents.tools import (
    RISK_TOOLS,
    dispatch_tool,
    parse_tool_arguments,
    validate_tool_call,
)
from app.providers.openai_compatible import AIClient
from config.instruments import resolve_canonical_instrument

logger = logging.getLogger(__name__)


class RiskOfficer(BaseAgent):
    """Audits proposed setups and portfolio correlation/cost headroom prior to Trade Council."""

    name = "risk_officer"
    role = "Risk & Portfolio Officer"

    def run(self, context: dict[str, Any]) -> AgentResult:
        started = time.monotonic()
        ai_client: AIClient | None = context.get("ai_client")
        proposals: list[dict[str, Any]] = list(context.get("proposals") or [])
        positions: list[dict[str, Any]] = list(context.get("positions") or [])
        hard_limits: dict[str, Any] = context.get("hard_limits") or {}
        usage: dict[str, Any] = context.get("usage") or {}
        costs: dict[str, Any] = context.get("costs") or {}
        news_biases: dict[str, Any] = context.get("news_biases") or {}
        max_steps: int = max(1, min(int(context.get("max_agent_steps") or 12), 16))

        if ai_client is None or not ai_client.configured:
            return AgentResult(
                status="error",
                agent_name=self.name,
                summary="AI client is not configured for Risk Officer.",
                data={"reviews": [], "steps_used": 0},
                latency_ms=int((time.monotonic() - started) * 1000),
            )

        messages = build_risk_officer_prompt(
            proposals=proposals,
            positions=positions,
            hard_limits=hard_limits,
            usage=usage,
            costs=costs,
            news_biases=news_biases,
        )

        reviews: list[dict[str, Any]] = []
        audits: list[dict[str, Any]] = []
        steps_used = 0
        final_note = ""

        for step in range(max_steps):
            steps_used = step + 1
            call_res = self._call_ai(
                ai_client=ai_client,
                messages=messages,
                tools=RISK_TOOLS,
                tool_choice="auto",
                temperature=0.1,
            )

            if not call_res["ok"]:
                return AgentResult(
                    status="error",
                    agent_name=self.name,
                    summary=f"Risk Officer AI call failed on step {steps_used}: {call_res['error']}",
                    data={"reviews": reviews, "audits": audits, "steps_used": steps_used},
                    latency_ms=int((time.monotonic() - started) * 1000),
                )

            assistant_msg = call_res["message"]
            tool_calls = assistant_msg.get("tool_calls") or []
            if assistant_msg.get("content"):
                final_note = str(assistant_msg["content"]).strip()

            messages.append(
                {
                    "role": "assistant",
                    "content": assistant_msg.get("content") or "",
                    **({"tool_calls": tool_calls} if tool_calls else {}),
                }
            )

            if not tool_calls:
                break

            for tc in tool_calls:
                tc_id = str(tc.get("id") or f"risk_{steps_used}")
                func = tc.get("function") or {}
                tool_name = str(func.get("name") or "")
                parsed_args = parse_tool_arguments(func.get("arguments") or "{}")

                is_valid, val_err = validate_tool_call(tool_name, parsed_args, RISK_TOOLS)
                if not is_valid:
                    tool_result: dict[str, Any] = {"status": "rejected", "error": val_err}
                else:
                    tool_result = dispatch_tool(tool_name, parsed_args, context)
                    if tool_name == "audit_setup_risk":
                        audits.append(tool_result)
                    elif tool_name in {"approve_setup", "veto_setup"}:
                        inst = resolve_canonical_instrument(
                            str(parsed_args.get("instrument") or ""),
                            context.get("details_map"),
                        )
                        reason = str(parsed_args.get("reason") or "")
                        if tool_name == "veto_setup":
                            decision = "VETO"
                        elif str(tool_result.get("status") or "").lower() in {"approved", "ok", "accepted"}:
                            decision = "APPROVE"
                        else:
                            # A rejected approval handler call is not valid review evidence.
                            decision = "VETO"
                            detail = str(tool_result.get("error") or tool_result.get("reason") or "").strip()
                            reason = f"approve_setup did not emit a valid approval: {detail or 'handler rejected'}"
                        reviews.append(
                            {
                                "instrument": inst,
                                "decision": decision,
                                "reason": reason,
                                "tool": tool_name,
                            }
                        )

                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "content": json.dumps(tool_result, default=str),
                    }
                )

        approved = sum(1 for r in reviews if r["decision"] == "APPROVE")
        vetoed = sum(1 for r in reviews if r["decision"] == "VETO")
        elapsed_ms = int((time.monotonic() - started) * 1000)

        if not proposals:
            summary = final_note or (
                f"Risk check idle: 0 setups proposed ({usage.get('open_count', len(positions))}/"
                f"{hard_limits.get('max_concurrent_trades', '?')} slots used)."
            )
        else:
            summary = f"Risk audit complete: {approved} approved, {vetoed} vetoed across {len(proposals)} setup(s)."

        return AgentResult(
            status="ok",
            agent_name=self.name,
            summary=summary,
            data={
                "reviews": reviews,
                "audits": audits,
                "summary_note": final_note,
                "steps_used": steps_used,
            },
            latency_ms=elapsed_ms,
        )

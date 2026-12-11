"""Trade Council (Agent 4): convenes every scan cycle to debate and vote on setups."""

from __future__ import annotations

import logging
import time
from typing import Any

from app.agents.base import AgentResult, BaseAgent
from app.agents.prompts import build_trade_council_prompt
from app.providers.openai_compatible import AIClient
from config.instruments import resolve_canonical_instrument

logger = logging.getLogger(__name__)


class TradeCouncil(BaseAgent):
    """Central meeting hub convening News Expert, Entry Expert, and Risk Officer every scan."""

    name = "trade_council"
    role = "Trade Council"

    def run(self, context: dict[str, Any]) -> AgentResult:
        started = time.monotonic()
        ai_client: AIClient | None = context.get("ai_client")
        proposals: list[dict[str, Any]] = list(context.get("proposals") or [])
        skipped_samples: list[dict[str, Any]] = list(context.get("skipped_samples") or [])
        news_biases: dict[str, Any] = context.get("news_biases") or {}
        news_details: dict[str, Any] = context.get("news_details") or {}
        entry_analyses: list[dict[str, Any]] = list(context.get("entry_analyses") or [])
        risk_reviews: list[dict[str, Any]] = list(context.get("risk_reviews") or [])
        hard_limits: dict[str, Any] = context.get("hard_limits") or {}
        usage: dict[str, Any] = context.get("usage") or {}
        details_map = context.get("details_map")

        if ai_client is None or not ai_client.configured:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            return AgentResult(
                status="error",
                agent_name=self.name,
                summary="AI client is not configured for Trade Council.",
                data={
                    "market_outlook": "AI কনফিগার করা না থাকায় ট্রেড কাউন্সিল মিটিং শুরু করা যায়নি।",
                    "debate_transcript": [],
                    "verdicts": [
                        {
                            "instrument": resolve_canonical_instrument(str(p.get("instrument") or ""), details_map),
                            "decision": "VETO",
                            "reason": "AI কনফিগারেশন অনুপস্থিত থাকায় নিরাপদভাবে VETO করা হয়েছে।",
                            "votes": {"news": "VETO", "entry": "APPROVE", "risk": "VETO"},
                        }
                        for p in proposals
                    ],
                },
                latency_ms=elapsed_ms,
            )

        messages = build_trade_council_prompt(
            proposals=proposals,
            skipped_samples=skipped_samples,
            news_biases=news_biases,
            risk_reviews=risk_reviews,
            hard_limits=hard_limits,
            usage=usage,
            entry_analyses=entry_analyses,
            news_details=news_details,
            selected_instruments=list(context.get("entry_selections") or []),
        )

        call_res = self._call_ai(
            ai_client=ai_client,
            messages=messages,
            response_format={"type": "json_object"},
            temperature=0.2,
        )
        elapsed_ms = int((time.monotonic() - started) * 1000)

        if not call_res["ok"]:
            return AgentResult(
                status="error",
                agent_name=self.name,
                summary=f"Trade Council AI call failed: {call_res['error']}",
                data={
                    "market_outlook": "কাউন্সিল মিটিংয়ে সংযোগ ত্রুটি হয়েছে; কোনো সেটআপ অনুমোদিত হয়নি।",
                    "debate_transcript": [],
                    "verdicts": [
                        {
                            "instrument": resolve_canonical_instrument(str(p.get("instrument") or ""), details_map),
                            "decision": "VETO",
                            "reason": "কাউন্সিল কল ব্যর্থ হওয়ায় অর্ডার অনুমোদন স্থগিত।",
                            "votes": {"news": "VETO", "entry": "APPROVE", "risk": "VETO"},
                        }
                        for p in proposals
                    ],
                },
                latency_ms=elapsed_ms,
            )

        raw_content = str(call_res["message"].get("content") or "")
        parsed = AIClient._parse_json_safe(raw_content)

        if not isinstance(parsed, dict):
            return AgentResult(
                status="error",
                agent_name=self.name,
                summary="Trade Council returned malformed JSON; failing closed with VETO.",
                data={
                    "market_outlook": "কাউন্সিলের উত্তর সঠিকভাবে পাওয়া যায়নি; নিরাপত্তার জন্য সব সেটআপ বাতিল।",
                    "debate_transcript": [],
                    "verdicts": [
                        {
                            "instrument": resolve_canonical_instrument(str(p.get("instrument") or ""), details_map),
                            "decision": "VETO",
                            "reason": "কাউন্সিল আউটপুট অস্পষ্ট থাকায় VETO।",
                            "votes": {"news": "VETO", "entry": "APPROVE", "risk": "VETO"},
                        }
                        for p in proposals
                    ],
                },
                latency_ms=elapsed_ms,
            )

        market_outlook = str(parsed.get("market_outlook") or "").strip() or (
            "মার্কেট সার্বিকভাবে পর্যবেক্ষণে আছে; কাউন্সিল সকল ডেটা যাচাই সম্পন্ন করেছে।"
        )

        transcript: list[dict[str, str]] = []
        raw_transcript = parsed.get("debate_transcript")
        if isinstance(raw_transcript, list):
            for item in raw_transcript[:6]:
                if isinstance(item, dict):
                    transcript.append(
                        {
                            "agent": str(item.get("agent") or "trade_council"),
                            "stance": str(item.get("stance") or "NOTE").upper(),
                            "statement": str(item.get("statement") or "").strip(),
                        }
                    )

        raw_verdicts = parsed.get("verdicts")
        verdict_by_inst: dict[str, dict[str, Any]] = {}
        if isinstance(raw_verdicts, list):
            for v in raw_verdicts:
                if not isinstance(v, dict):
                    continue
                inst = resolve_canonical_instrument(str(v.get("instrument") or ""), details_map)
                decision = str(v.get("decision") or "VETO").strip().upper()
                if decision not in {"APPROVE", "VETO"}:
                    decision = "VETO"
                votes = v.get("votes") if isinstance(v.get("votes"), dict) else {}
                verdict_by_inst[inst] = {
                    "instrument": inst,
                    "decision": decision,
                    "reason": str(v.get("reason") or "").strip() or "কাউন্সিলের চূড়ান্ত সিদ্ধান্ত।",
                    "votes": {
                        "news": str(votes.get("news") or "NEUTRAL").upper(),
                        "entry": str(votes.get("entry") or "APPROVE").upper(),
                        "risk": str(votes.get("risk") or "APPROVE").upper(),
                    },
                }

        # Ensure every proposed setup has an explicit verdict (fail closed to VETO if missing)
        # AND enforce Risk Officer veto if Risk Officer explicitly vetoed an instrument.
        risk_vetoes = {
            resolve_canonical_instrument(str(r.get("instrument") or ""), details_map): r.get("reason")
            for r in risk_reviews
            if str(r.get("decision") or "").upper() == "VETO"
        }

        final_verdicts: list[dict[str, Any]] = []
        for p in proposals:
            inst = resolve_canonical_instrument(str(p.get("instrument") or ""), details_map)
            v = verdict_by_inst.get(inst) or {
                "instrument": inst,
                "decision": "VETO",
                "reason": "কাউন্সিল ভোটে এই পেয়ারের স্পষ্ট অনুমোদন পাওয়া যায়নি।",
                "votes": {"news": "NEUTRAL", "entry": "APPROVE", "risk": "VETO"},
            }
            if inst in risk_vetoes and v["decision"] == "APPROVE":
                v["decision"] = "VETO"
                v["votes"]["risk"] = "VETO"
                v["reason"] = f"Risk Officer VETO কার্যকর: {risk_vetoes[inst]}"
            final_verdicts.append(v)

        approved_count = sum(1 for v in final_verdicts if v["decision"] == "APPROVE")
        vetoed_count = sum(1 for v in final_verdicts if v["decision"] == "VETO")

        return AgentResult(
            status="ok",
            agent_name=self.name,
            summary=(
                f"Trade Council met ({len(transcript)} turns): "
                f"{approved_count} APPROVE, {vetoed_count} VETO out of {len(proposals)} setup(s)."
            ),
            data={
                "market_outlook": market_outlook,
                "debate_transcript": transcript,
                "verdicts": final_verdicts,
            },
            latency_ms=elapsed_ms,
        )

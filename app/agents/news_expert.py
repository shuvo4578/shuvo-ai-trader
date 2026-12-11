"""News Expert (Agent 1): macro, calendar, yield, and headline sentiment analyzer."""

from __future__ import annotations

import logging
import re
import time
from typing import Any

from app.agents.base import AgentResult, BaseAgent
from app.agents.prompts import build_news_prompt
from app.providers.news import collect_all_news
from app.providers.openai_compatible import AIClient
from config.instruments import WATCHLIST

logger = logging.getLogger(__name__)

_VALID_BIASES = frozenset({"BULLISH", "BEARISH", "NEUTRAL"})


def _pair_news_details(instruments: list[str], news_data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Attach only collected events plausibly relevant to each instrument."""
    calendar = news_data.get("calendar") if isinstance(news_data.get("calendar"), list) else []
    headlines = news_data.get("headlines") if isinstance(news_data.get("headlines"), list) else []
    yields = news_data.get("yields") if isinstance(news_data.get("yields"), dict) else {}
    provider_status = news_data.get("provider_status") if isinstance(news_data.get("provider_status"), dict) else {}
    providers_failed = bool(news_data.get("all_failed"))
    succeeded_count = int(news_data.get("succeeded_count") or 0)
    total_providers = int(news_data.get("total_providers") or 0)
    providers_partial = total_providers > 0 and succeeded_count < total_providers

    currency_aliases = {
        "USD": ("USD", "UNITED STATES", "U.S.", "FED", "FEDERAL RESERVE", "TREASURY"),
        "EUR": ("EUR", "EUROZONE", "EURO AREA", "ECB", "EUROPEAN CENTRAL BANK"),
        "GBP": ("GBP", "UNITED KINGDOM", "BRITAIN", "BOE", "BANK OF ENGLAND"),
        "JPY": ("JPY", "JAPAN", "BOJ", "BANK OF JAPAN"),
        "AUD": ("AUD", "AUSTRALIA", "RBA", "RESERVE BANK OF AUSTRALIA"),
        "NZD": ("NZD", "NEW ZEALAND", "RBNZ"),
        "CAD": ("CAD", "CANADA", "BOC", "BANK OF CANADA"),
        "CHF": ("CHF", "SWITZERLAND", "SNB", "SWISS NATIONAL BANK"),
    }

    def matches_currency(text: str, currency: str) -> bool:
        upper = text.upper()
        for alias in currency_aliases.get(currency, (currency,)):
            if len(alias) == 3:
                if re.search(rf"(?<![A-Z]){re.escape(alias)}(?![A-Z])", upper):
                    return True
            elif alias in upper:
                return True
        return False

    details: dict[str, dict[str, Any]] = {}
    for instrument in instruments:
        relevant_currencies = (instrument[:3], instrument[3:]) if len(instrument) == 6 else ("USD",)
        pair_calendar = []
        for event in calendar:
            if not isinstance(event, dict):
                continue
            country = str(event.get("country") or "").upper()
            currency_match = any(matches_currency(country, currency) for currency in relevant_currencies)
            if not country:
                searchable = " ".join(str(event.get(key) or "") for key in ("title", "impact"))
                currency_match = any(matches_currency(searchable, currency) for currency in relevant_currencies)
            if currency_match:
                pair_calendar.append(event)
        pair_headlines = []
        for headline in headlines:
            if not isinstance(headline, dict):
                continue
            searchable = " ".join(str(headline.get(key) or "") for key in ("title", "summary", "source", "domain"))
            if any(matches_currency(searchable, currency) for currency in relevant_currencies):
                pair_headlines.append(headline)
        if instrument == "XAUUSD":
            pair_headlines.extend(h for h in headlines if isinstance(h, dict) and "gold" in str(h).lower() and h not in pair_headlines)
        elif instrument == "XAGUSD":
            pair_headlines.extend(h for h in headlines if isinstance(h, dict) and "silver" in str(h).lower() and h not in pair_headlines)
        elif instrument in {"BTCUSD", "ETHUSD"}:
            asset = "bitcoin" if instrument == "BTCUSD" else "ethereum"
            pair_headlines.extend(h for h in headlines if isinstance(h, dict) and asset in str(h).lower() and h not in pair_headlines)

        direct_sources_found = bool(pair_calendar or pair_headlines)
        details[instrument] = {
            "calendar_events": pair_calendar[:8],
            "headlines": pair_headlines[:6],
            "yields": yields if "USD" in relevant_currencies else {},
            "status": (
                "providers_unavailable" if providers_failed else
                "partial_sources" if providers_partial else
                "data_available" if direct_sources_found else
                "no_direct_news"
            ),
            "note": (
                "সব নিউজ উৎস অনুপলব্ধ; কোনো খবর নিশ্চিত করা যায়নি" if providers_failed else
                "কিছু নিউজ উৎস অনুপলব্ধ; নিচের তথ্য আংশিক হতে পারে" if providers_partial else
                "কোনো সরাসরি মেলা খবর বা ক্যালেন্ডার ইভেন্ট নেই; USD হলে yield তথ্য আলাদা প্রেক্ষাপট হিসেবে আছে" if not direct_sources_found else
                "শুধু সংগৃহীত তথ্য; কোনো খবর অনুমান করা হয়নি"
            ),
        }
    return details


class NewsExpert(BaseAgent):
    """Collects macro news and produces per-instrument BULLISH/BEARISH/NEUTRAL bias."""

    name = "news_expert"
    role = "News Expert"

    def run(self, context: dict[str, Any]) -> AgentResult:
        started = time.monotonic()
        ai_client: AIClient | None = context.get("ai_client")
        instruments: list[str] = list(context.get("instruments") or WATCHLIST)

        if not instruments:
            return AgentResult(
                status="skip",
                agent_name=self.name,
                summary="No eligible instruments for news analysis.",
                data={"biases": {}, "news_status": "skipped"},
                latency_ms=int((time.monotonic() - started) * 1000),
            )

        # Allow pre-fetched news_data in tests or callers; otherwise collect live
        news_data = context.get("news_data")
        if news_data is None:
            news_data = collect_all_news(instruments)

        details = _pair_news_details(instruments, news_data)

        if news_data.get("all_failed"):
            elapsed_ms = int((time.monotonic() - started) * 1000)
            fallback = {
                inst: {
                    "bias": "NEUTRAL",
                    "reason": "All news providers unavailable this cycle.",
                    "status": "unavailable",
                    "details": details.get(inst, {}),
                }
                for inst in instruments
            }
            return AgentResult(
                status="error",
                agent_name=self.name,
                summary="All news providers failed; cycle could not complete news stage.",
                data={
                    "biases": fallback,
                    "news_details": details,
                    "news_data": news_data,
                    "news_status": "providers_unavailable",
                },
                latency_ms=elapsed_ms,
            )

        if ai_client is None or not ai_client.configured:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            fallback = {
                inst: {
                    "bias": "NEUTRAL",
                    "reason": "AI client not configured.",
                    "status": "unavailable",
                    "details": details.get(inst, {}),
                }
                for inst in instruments
            }
            return AgentResult(
                status="error",
                agent_name=self.name,
                summary="AI client not configured for News Expert.",
                data={
                    "biases": fallback,
                    "news_details": details,
                    "news_data": news_data,
                    "news_status": "ai_unconfigured",
                },
                latency_ms=elapsed_ms,
            )

        messages = build_news_prompt(instruments, news_data, pair_details=details)
        call_res = self._call_ai(
            ai_client=ai_client,
            messages=messages,
            response_format={"type": "json_object"},
            temperature=0.1,
        )
        elapsed_ms = int((time.monotonic() - started) * 1000)

        if not call_res["ok"]:
            fallback = {
                inst: {
                    "bias": "NEUTRAL",
                    "reason": "News AI call failed.",
                    "status": "unavailable",
                    "details": details.get(inst, {}),
                }
                for inst in instruments
            }
            return AgentResult(
                status="error",
                agent_name=self.name,
                summary=f"News Expert AI call failed: {call_res['error']}",
                data={
                    "biases": fallback,
                    "news_details": details,
                    "news_data": news_data,
                    "news_status": "ai_error",
                },
                latency_ms=elapsed_ms,
            )

        raw_content = str(call_res["message"].get("content") or "")
        parsed = AIClient._parse_json_safe(raw_content)

        if not isinstance(parsed, dict):
            fallback = {
                inst: {
                    "bias": "NEUTRAL",
                    "reason": "Malformed news AI output; treated as unavailable.",
                    "status": "malformed",
                    "details": details.get(inst, {}),
                }
                for inst in instruments
            }
            return AgentResult(
                status="error",
                agent_name=self.name,
                summary="News Expert returned malformed JSON; treated as unavailable.",
                data={
                    "biases": fallback,
                    "news_details": details,
                    "news_data": news_data,
                    "news_status": "malformed",
                },
                latency_ms=elapsed_ms,
            )

        biases: dict[str, dict[str, Any]] = {}
        for inst in instruments:
            entry = parsed.get(inst)
            if isinstance(entry, dict):
                raw_bias = str(entry.get("bias") or "NEUTRAL").strip().upper()
                bias = raw_bias if raw_bias in _VALID_BIASES else "NEUTRAL"
                reason = str(entry.get("reason") or "").strip()[:240] or "No specific macro catalyst."
                note = str(entry.get("details") or entry.get("note") or "").strip()[:600]
                status = "ok" if raw_bias in _VALID_BIASES else "malformed"
                biases[inst] = {
                    "bias": bias,
                    "reason": reason,
                    "note": note,
                    "status": status,
                    "details": details.get(inst, {}),
                }
            else:
                biases[inst] = {
                    "bias": "NEUTRAL",
                    "reason": "Missing from news response.",
                    "status": "missing",
                    "details": details.get(inst, {}),
                }

        # Carry the News Expert's grounded explanation alongside the matched sources
        # so Entry and the Council receive both the raw evidence and the interpretation.
        for inst, bias_payload in biases.items():
            if inst not in details:
                continue
            if details[inst].get("status") == "no_direct_news":
                details[inst]["expert_note"] = (
                    "সংগৃহীত ক্যালেন্ডার ও হেডলাইন উৎসে এই পেয়ারের জন্য সরাসরি প্রাসঙ্গিক খবর পাওয়া যায়নি। "
                    "USD yield থাকলে সেটি আলাদা সামষ্টিক প্রেক্ষাপট, সরাসরি খবর নয়।"
                )
                continue
            if details[inst].get("status") == "providers_unavailable":
                details[inst]["expert_note"] = "সব নিউজ উৎস ব্যর্থ; এই পেয়ারের খবর যাচাই করা যায়নি।"
                continue
            expert_note = str(bias_payload.get("note") or "").strip()
            if details[inst].get("status") == "partial_sources":
                prefix = "কিছু নিউজ উৎস অনুপলব্ধ; এই পেয়ারের খবরের তথ্য আংশিক হতে পারে।"
                details[inst]["expert_note"] = f"{prefix} {expert_note}".strip()
                continue
            if expert_note:
                details[inst]["expert_note"] = expert_note

        served_from_cache_only = (
            "fresh_succeeded_count" in news_data
            and int(news_data.get("fresh_succeeded_count") or 0) == 0
        )
        news_status = "stale-cache" if served_from_cache_only else "ok"
        summary_suffix = " (cache only; no fresh provider response)" if served_from_cache_only else ""
        return AgentResult(
            status="ok",
            agent_name=self.name,
            summary=(
                f"Analyzed news for {len(instruments)} instruments "
                f"({news_data.get('succeeded_count', 0)}/{news_data.get('total_providers', 0)} providers ok){summary_suffix}."
            ),
            data={
                "biases": biases,
                "news_details": details,
                "news_data": news_data,
                "news_status": news_status,
            },
            latency_ms=elapsed_ms,
        )

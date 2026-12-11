"""Scan pipeline: Eligibility -> Market Analysis -> News -> Entry -> Risk Officer -> Trade Council -> Execution."""

from __future__ import annotations

import logging
import time
from typing import Any

from app.agents.handlers import register_tool_handlers
from config.instruments import WATCHLIST, resolve_broker_epic, resolve_canonical_instrument

log = logging.getLogger("ai_trader.pipeline")


def _dedupe_proposals_by_instrument(
    proposals: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Keep the first proposal per instrument and mark later ones superseded."""
    kept: list[dict[str, Any]] = []
    superseded: list[dict[str, Any]] = []
    seen: set[str] = set()
    for proposal in proposals:
        if not isinstance(proposal, dict):
            continue
        instrument = str(proposal.get("instrument") or "")
        if not instrument:
            continue
        if instrument in seen:
            superseded.append(
                {
                    "instrument": instrument,
                    "args": dict(proposal),
                    "result": {
                        "status": "superseded",
                        "reason": f"{instrument} already proposed earlier this cycle",
                    },
                }
            )
            continue
        seen.add(instrument)
        kept.append(proposal)
    return kept, superseded


def _execution_evidence_ready(
    proposals: list[dict[str, Any]],
    news_status: str,
    entry_status: str,
) -> bool:
    """Fail closed unless the cycle has enough fresh evidence to execute.

    Any proposal requires fresh news and a successful final decision stage. With no
    proposals there is nothing to execute, so only fresh news is required.
    """
    if str(news_status or "").lower() != "ok":
        return False
    if not proposals:
        return True
    return str(entry_status or "").lower() == "done"


class ScanPipeline:
    """Orchestrates a single scan cycle through all institutional stages (no ManagementExpert here)."""

    def __init__(
        self,
        capital_client: Any,
        ai_client: Any,
        config: Any,
        ledger: Any,
        audit: Any,
        telegram: Any,
        scheduler: Any,
    ) -> None:
        self.capital = capital_client
        self.ai = ai_client
        self.config = config
        self.ledger = ledger
        self.audit = audit
        self.telegram = telegram
        self.scheduler = scheduler

        self._news_expert = None
        self._entry_expert = None
        self._risk_officer = None
        self._trade_council = None
        self._execution_results: list[dict[str, Any]] = []

    def _get_agents(self) -> None:
        if self._news_expert is None:
            from app.agents.entry_expert import EntryExpert
            from app.agents.news_expert import NewsExpert
            from app.agents.risk_officer import RiskOfficer
            from app.agents.trade_council import TradeCouncil

            self._news_expert = NewsExpert()
            self._entry_expert = EntryExpert()
            self._risk_officer = RiskOfficer()
            self._trade_council = TradeCouncil()

    def _build_costs(self, eligible: list[tuple[str, dict[str, Any]]]) -> dict[str, dict[str, Any]]:
        """Per-instrument live costs and broker dealing rules for the experts."""
        costs: dict[str, dict[str, Any]] = {}
        for inst, details in eligible:
            snap = details.get("snapshot", {})
            instrument_info = details.get("instrument", {})
            rules = details.get("dealingRules", {}) or {}
            bid = float(snap.get("bid", 0) or 0)
            offer = float(snap.get("offer", 0) or 0)
            overnight = instrument_info.get("overnightFee", {}) or {}

            def rule_value(key: str) -> Any:
                rule = rules.get(key)
                if isinstance(rule, dict):
                    return rule.get("value")
                return rule

            costs[inst] = {
                "spread": round(max(0.0, offer - bid), 6),
                "overnight_long": overnight.get("longRate"),
                "overnight_short": overnight.get("shortRate"),
                "currency": instrument_info.get("currency"),
                "min_deal_size": rule_value("minDealSize"),
                "max_deal_size": rule_value("maxDealSize"),
                "size_increment": rule_value("minSizeIncrement"),
                "min_stop_distance": rule_value("minStopOrProfitDistance"),
                "min_limit_distance": rule_value("minStopOrProfitDistance"),
            }
        return costs

    def _compute_usage(
        self,
        account_balance: float,
        max_trades: int,
        max_risk_pct: float,
        account_currency: str = "USD",
    ) -> dict[str, Any]:
        from app.trading.fx import build_position_risk_metadata
        from app.trading.risk import active_risk_metadata, get_current_usage

        self.account_currency = str(account_currency or "USD").upper()
        account_currency = self.account_currency

        try:
            from app.capital.orders import get_positions
            broker_positions = get_positions(self.capital)
        except Exception as exc:
            self.audit.log_activity("ERROR", "risk", f"Cannot read broker positions for risk: {type(exc).__name__}")
            self._broker_positions_verified = False
            ledger_entries = self.ledger.get_open_positions()
            return {
                "open_count": len(ledger_entries),
                "total_risk": float("inf"),
                "total_risk_pct": float("inf"),
                "remaining_slots": 0,
                "remaining_risk_pct": 0.0,
                "risk_data_reliable": False,
            }

        # Import any broker-open deal missing from the ledger (for example manual trades)
        # so every open trade counts towards max concurrent trades and total risk.
        self._broker_positions_verified = True
        self.ledger.reconcile(broker_positions)
        ledger_entries = self.ledger.get_open_positions()
        risk_metadata = build_position_risk_metadata(
            self.capital,
            ledger_entries,
            account_currency,
            int(self.config.quote_freshness_seconds),
        )
        usage = get_current_usage(broker_positions, ledger_entries, account_balance, risk_metadata=risk_metadata)
        active_metadata = active_risk_metadata(ledger_entries, risk_metadata)
        usage["risk_data_reliable"] = all(x.get("reliable") for x in active_metadata.values())
        usage["remaining_slots"] = max(0, max_trades - int(usage.get("open_count", 0)))
        usage["remaining_risk_pct"] = round(max(0.0, max_risk_pct - float(usage.get("total_risk_pct", 0.0))), 2)
        return usage

    def _publish_watchlist(
        self,
        state: dict[str, Any],
        instruments_info: list[tuple[str, dict[str, Any], str]],
        quotes: dict[str, dict[str, float]],
        candles_cache: dict[str, dict[str, list[dict[str, Any]]]],
        skipped_all: list[tuple[str, str]],
    ) -> None:
        skip_lookup = {inst: reason for inst, reason in skipped_all}
        watchlist_map: dict[str, dict[str, Any]] = {}
        info_lookup = {inst: details for inst, details, _ in instruments_info}

        for inst in WATCHLIST:
            details = info_lookup.get(inst) or {}
            snap = details.get("snapshot", {}) if isinstance(details, dict) else {}
            q = quotes.get(inst) or {}
            bid = q.get("bid") if q.get("bid") is not None else snap.get("bid")
            ask = q.get("ask") if q.get("ask") is not None else (snap.get("offer") or snap.get("ask"))
            entry: dict[str, Any] = {
                "instrument": inst,
                "bid": bid,
                "ask": ask,
                "market_status": str(snap.get("marketStatus") or ""),
            }
            if inst in skip_lookup:
                entry["skip_reason"] = skip_lookup[inst]
            watchlist_map[inst] = entry

        state["watchlist"] = watchlist_map
        state["candles"] = {
            inst: {tf: series[-120:] for tf, series in per_tf.items() if series}
            for inst, per_tf in candles_cache.items()
        }
        state["skipped_instruments"] = list(skipped_all)

    def run(self) -> dict[str, Any]:
        """Execute a full 6-planet scan cycle. Returns summary dict."""
        from app.capital.accounts import verify_account_environment
        from app.capital.prices import get_closed_candles
        from app.storage.settings_store import load_runtime_settings
        from app.trading.eligibility import get_eligible_instruments
        from app.trading.summaries import build_all_summaries
        from config.settings import MIN_CLOSED_CANDLES_REQUIRED
        from config.timeframes import TIMEFRAMES, TIMEFRAME_TO_CAPITAL_RESOLUTION

        self._get_agents()
        cycle_start = time.time()
        self._execution_results = []
        self.scheduler.set_execution_results([])
        result: dict[str, Any] = {
            "status": "ok",
            "agent_statuses": {},
            "eligible_count": 0,
            "skipped_instruments": [],
            "news_biases": {},
            "news_details": {},
            "proposals": [],
            "entry_selections": [],
            "entry_analyses": [],
            "entry_decisions": [],
            "risk_reviews": [],
            "council_meeting": {},
            "execution_results": [],
            "watchlist": {},
            "errors": [],
        }

        state: dict[str, Any] = {
            "summaries": {},
            "quotes": {},
            "details_map": {},
            "watchlist": {},
            "candles": {},
            "costs": {},
            "news_biases": {},
            "news_details": {},
            "entry_selections": [],
            "entry_analyses": [],
            "entry_decisions": [],
            "risk_reviews": [],
            "council_meeting": {},
            "skipped_instruments": [],
        }

        # Stage 1: Eligibility
        self.scheduler.set_stage("eligibility")
        self.scheduler.set_stage_info("Connecting to Capital.com and checking 24 markets...")
        self.audit.log_activity("INFO", "pipeline", "Checking market eligibility")
        try:
            self.capital.ensure_session()
            acct_info = verify_account_environment(self.capital, self.config)
            account_balance = float((acct_info.get("balance") or {}).get("balance") or 0.0)
            instruments_info = get_eligible_instruments(self.capital, self.config)
        except Exception as exc:
            msg = f"Eligibility check failed: {exc}"
            log.error(msg)
            result["status"] = "error"
            result["errors"].append(msg)
            self.audit.log_activity("ERROR", "pipeline", msg)
            self.scheduler.set_stage_info(msg, status="error")
            return result

        eligible = [(inst, details) for inst, details, reason in instruments_info if not reason]
        skipped = [(inst, reason) for inst, _, reason in instruments_info if reason]
        result["eligible_count"] = len(eligible)
        result["skipped_instruments"] = skipped

        if not eligible:
            self._publish_watchlist(state, instruments_info, {}, {}, skipped)
            self.scheduler.set_state(state, {})
            result["status"] = "no_eligible"
            result["watchlist"] = state["watchlist"]
            reason_hint = skipped[0][1] if skipped else "unknown reason"
            self.audit.log_activity("INFO", "pipeline", f"No eligible instruments ({len(skipped)} skipped, e.g. {reason_hint}); zero AI calls")
            self.scheduler.set_stage_info(f"No eligible instruments — {reason_hint}", status="done")
            return result
        self.scheduler.set_stage_info(f"{len(eligible)} of 24 instruments eligible — loading 7-TF candles...")

        # Stage 2: Fetch closed candles across all 7 timeframes, enforce depth, build summaries
        self.scheduler.set_stage("market_analysis")
        self.audit.log_activity("INFO", "pipeline", f"Analyzing {len(eligible)} eligible instruments across 7 timeframes")
        summaries: dict[str, Any] = {}
        candles_cache: dict[str, dict[str, list[dict[str, Any]]]] = {}
        quotes: dict[str, dict[str, float]] = {}
        details_map: dict[str, dict[str, Any]] = {}
        enough_history: list[tuple[str, dict[str, Any]]] = []

        try:
            for instrument, details in eligible:
                details_map[instrument] = details
                epic = resolve_broker_epic(instrument, details_map)
                snap = details.get("snapshot", {})
                bid = float(snap.get("bid", 0) or 0)
                ask = float(snap.get("offer", 0) or 0)
                quotes[instrument] = {"bid": bid, "ask": ask}

                per_tf: dict[str, list[dict[str, Any]]] = {}
                for tf in TIMEFRAMES:
                    resolution = TIMEFRAME_TO_CAPITAL_RESOLUTION[tf]
                    try:
                        per_tf[tf] = get_closed_candles(self.capital, epic, resolution, count=300)
                    except Exception as exc:
                        log.warning("Candle fetch failed: %s %s: %s", instrument, tf, exc)
                        per_tf[tf] = []
                candles_cache[instrument] = per_tf

                history_ok = all(
                    len(per_tf.get(tf) or []) >= MIN_CLOSED_CANDLES_REQUIRED
                    for tf in ("1h", "4h", "1d")
                )
                if history_ok:
                    enough_history.append((instrument, details))
                else:
                    result["skipped_instruments"].append(
                        (instrument, "Insufficient closed candle history")
                    )

            eligible = enough_history
            result["eligible_count"] = len(eligible)
            self._publish_watchlist(state, instruments_info, quotes, candles_cache, result["skipped_instruments"])
            result["watchlist"] = state["watchlist"]

            if not eligible:
                self.scheduler.set_state(state, state.get("candles", {}))
                result["status"] = "no_eligible"
                self.scheduler.set_stage_info(
                    "No instruments with sufficient closed candle history — zero AI calls",
                    status="done",
                )
                self.audit.log_activity("INFO", "pipeline", "No instruments with sufficient history; zero AI calls")
                return result

            summaries = build_all_summaries(eligible, candles_cache, quotes, {})
            state["summaries"] = summaries
            state["quotes"] = quotes
            state["details_map"] = details_map
            costs = self._build_costs(eligible)
            state["costs"] = costs
            self.scheduler.set_state(state, state.get("candles", {}))

            loaded = sum(1 for per_tf in candles_cache.values() for c in per_tf.values() if c)
            self.scheduler.set_stage_info(
                f"Analyzed {len(eligible)} instruments x 7 timeframes ({loaded} candle sets)",
                status="done",
            )
            self.audit.log_activity("INFO", "pipeline", f"Market analysis done: {loaded} candle sets")
        except Exception as exc:
            msg = f"Market analysis failed: {exc}"
            log.exception("Market analysis failed")
            result["errors"].append(msg)
            self.audit.log_activity("ERROR", "pipeline", msg)
            costs = self._build_costs(eligible)

        # Stage 3: News Expert (Planet 1)
        self.scheduler.set_stage("news_expert")
        self.scheduler.set_stage_info("News Expert is analyzing macro headlines, calendar, and yields...")
        self.audit.log_activity("INFO", "pipeline", "Running News Expert")
        news_biases: dict[str, Any] = {}
        news_details: dict[str, Any] = {}
        news_status = "ok"
        try:
            news_result = self._news_expert.run(
                {
                    "ai_client": self.ai,
                    "instruments": [inst for inst, _ in eligible],
                    "summaries": summaries,
                }
            )
            news_biases = (news_result.data or {}).get("biases", {})
            news_details = (news_result.data or {}).get("news_details", {}) or {}
            news_status = str((news_result.data or {}).get("news_status") or news_result.status)
            result["agent_statuses"]["news_expert"] = {"status": news_status}
            result["news_biases"] = news_biases
            result["news_details"] = news_details
            result["news_status"] = news_status
            if news_result.status == "error":
                result["errors"].append(f"News stage incomplete: {news_result.summary}")
            bullish = sum(1 for b in news_biases.values() if str(b.get("bias", "")).upper() == "BULLISH")
            bearish = sum(1 for b in news_biases.values() if str(b.get("bias", "")).upper() == "BEARISH")
            neutral = len(news_biases) - bullish - bearish
            self.scheduler.set_stage_info(
                f"{news_result.summary} ({bullish} bullish / {bearish} bearish / {neutral} neutral)",
                status="done",
                detail=news_result.summary,
                latency_ms=news_result.latency_ms,
            )
            for inst, summary in summaries.items():
                if inst in news_biases:
                    summary["news_bias"] = news_biases[inst]
            state["summaries"] = summaries
            state["news_biases"] = news_biases
            state["news_details"] = news_details
            state["news_status"] = news_status
            self.scheduler.set_state(state, state.get("candles", {}))
            self.audit.record_cycle(
                self.scheduler.current_cycle_id or "unknown",
                self.config.bot_mode,
                "news_expert",
                news_result.summary,
                {"biases": news_biases, "news_details": news_details},
            )
        except Exception as exc:
            msg = f"News Expert failed: {exc}"
            log.exception("News Expert failed")
            news_status = "error"
            result["agent_statuses"]["news_expert"] = {"status": "error"}
            result["errors"].append(msg)
            self.audit.log_activity("ERROR", "news_expert", msg)
            self.scheduler.set_stage_info(msg, status="error")

        # Load runtime limits & live usage before Entry / Risk / Council
        settings = load_runtime_settings()
        max_trades = settings["max_concurrent_trades"]
        max_risk_pct = settings["max_risk_percent"]
        account_currency = str(acct_info.get("currency") or "USD")
        usage = self._compute_usage(
            account_balance,
            max_trades,
            max_risk_pct,
            account_currency=account_currency,
        )
        hard_limits = {
            "max_concurrent_trades": max_trades,
            "max_risk_percent": max_risk_pct,
        }

        # Shared execution/tool context
        shared_ctx = register_tool_handlers(
            {
                "ai_client": self.ai,
                "capital_client": self.capital,
                "ledger": self.ledger,
                "config": self.config,
                "telegram": self.telegram,
                "summaries": summaries,
                "news_biases": news_biases,
                "news_details": news_details,
                "candles_cache": candles_cache,
                "details_map": details_map,
                "quotes": quotes,
                "positions": self.ledger.get_open_positions(),
                "eligible_instruments": [inst for inst, _ in eligible],
                "account_balance": account_balance,
                "account_currency": account_currency,
                "hard_limits": hard_limits,
                "usage": usage,
                "costs": costs,
                "max_agent_steps": self.config.max_agent_steps,
                "scheduler": self.scheduler,
                "execution_results": self._execution_results,
                "broker_positions_verified": getattr(self, "_broker_positions_verified", False),
                "proposal_mode": True,
            }
        )

        # Stage 4: Entry Expert (select from summary+news, then mandatory raw-candle review)
        proposals: list[dict[str, Any]] = []
        entry_decisions: list[dict[str, Any]] = []
        entry_analyses: list[dict[str, Any]] = []
        entry_selections: list[str] = []
        entry_status = "error"
        entry_evidence_status = "error"
        self.scheduler.set_stage("entry_expert")
        self.scheduler.set_stage_info(
            f"Entry Expert is shortlisting {len(eligible)} open instruments from summaries and news..."
        )
        self.audit.log_activity("INFO", "pipeline", "Running Entry Expert")
        try:
            entry_result = self._entry_expert.run(shared_ctx)
            entry_data = entry_result.data or {}
            entry_decisions = list(entry_data.get("decisions", []))
            proposals, superseded_proposals = _dedupe_proposals_by_instrument(
                list(entry_data.get("proposals", []))
            )
            entry_decisions.extend(superseded_proposals)
            entry_analyses = list(entry_data.get("entry_analyses", []))
            entry_selections = list(entry_data.get("selected_instruments", []))
            entry_status = "incomplete" if entry_data.get("hit_step_cap") else entry_result.status
            entry_evidence_status = "done" if entry_result.status == "ok" else entry_status
            result["agent_statuses"]["entry_expert"] = {"status": entry_status}
            result["entry_decisions"] = entry_decisions
            result["proposals"] = proposals
            result["entry_analyses"] = entry_analyses
            result["entry_selections"] = entry_selections
            self.scheduler.set_stage_info(
                entry_result.summary,
                status="done" if entry_status in {"ok", "skip", "incomplete"} else "error",
                detail=entry_result.summary,
                latency_ms=entry_result.latency_ms,
                steps_used=entry_data.get("steps_used"),
            )
            state["entry_decisions"] = entry_decisions
            state["entry_analyses"] = entry_analyses
            state["entry_selections"] = entry_selections
            self.scheduler.set_state(state, state.get("candles", {}))
            self.audit.record_cycle(
                self.scheduler.current_cycle_id or "unknown",
                self.config.bot_mode,
                "entry_expert",
                entry_result.summary,
                {
                    "decisions": entry_decisions,
                    "proposals": proposals,
                    "entry_selections": entry_selections,
                    "entry_analyses": entry_analyses,
                },
            )
            if entry_result.status not in {"ok", "skip"}:
                result["errors"].append(f"Entry stage incomplete: {entry_result.summary}")
        except Exception as exc:
            msg = f"Entry Expert failed: {exc}"
            log.exception("Entry Expert failed")
            entry_status = "error"
            entry_evidence_status = "error"
            result["agent_statuses"]["entry_expert"] = {"status": "error"}
            result["errors"].append(msg)
            self.audit.log_activity("ERROR", "entry_expert", msg)
            self.scheduler.set_stage_info(msg, status="error")

        # Stage 5: Risk & Portfolio Officer (Planet 3)
        risk_reviews: list[dict[str, Any]] = []
        self.scheduler.set_stage("risk_officer")
        self.scheduler.set_stage_info(
            f"Risk & Portfolio Officer is auditing {len(proposals)} proposed setup(s) and portfolio correlation..."
        )
        self.audit.log_activity("INFO", "pipeline", "Running Risk & Portfolio Officer")
        try:
            risk_result = self._risk_officer.run(
                {
                    **shared_ctx,
                    "proposals": proposals,
                }
            )
            risk_reviews = list((risk_result.data or {}).get("reviews", []))
            result["agent_statuses"]["risk_officer"] = {"status": risk_result.status}
            result["risk_reviews"] = risk_reviews
            state["risk_reviews"] = risk_reviews
            self.scheduler.set_state(state, state.get("candles", {}))
            self.scheduler.set_stage_info(
                risk_result.summary,
                status="done" if risk_result.status == "ok" else "error",
                detail=risk_result.summary,
                latency_ms=risk_result.latency_ms,
            )
            self.audit.record_cycle(
                self.scheduler.current_cycle_id or "unknown",
                self.config.bot_mode,
                "risk_officer",
                risk_result.summary,
                {"reviews": risk_reviews},
            )
        except Exception as exc:
            msg = f"Risk Officer failed: {exc}"
            log.exception("Risk Officer failed")
            result["agent_statuses"]["risk_officer"] = {"status": "error"}
            result["errors"].append(msg)
            self.audit.log_activity("ERROR", "risk_officer", msg)
            self.scheduler.set_stage_info(msg, status="error")

        # Stage 6: Trade Council Meeting (Central Solar Hub — convenes EVERY scan cycle)
        council_data: dict[str, Any] = {}
        council_status = "error"
        self.scheduler.set_stage("trade_council")
        self.scheduler.set_stage_info(
            "Trade Council Meeting convened: News, Entry & Risk Officer debating and voting..."
        )
        self.audit.log_activity("INFO", "pipeline", "Convening Trade Council meeting")
        try:
            skipped_samples = [
                {
                    "instrument": d.get("instrument"),
                    "reason": (d.get("args") or {}).get("reason", ""),
                }
                for d in entry_decisions
                if d.get("tool") == "skip"
            ]
            council_result = self._trade_council.run(
                {
                    "ai_client": self.ai,
                    "proposals": proposals,
                    "skipped_samples": skipped_samples,
                    "news_biases": news_biases,
                    "news_details": news_details,
                    "entry_analyses": entry_analyses,
                    "entry_selections": entry_selections,
                    "risk_reviews": risk_reviews,
                    "hard_limits": hard_limits,
                    "usage": usage,
                    "details_map": details_map,
                }
            )
            council_data = dict(council_result.data or {})
            council_status = str(council_result.status or "error").lower()
            result["agent_statuses"]["trade_council"] = {"status": council_status}
            result["council_meeting"] = council_data
            state["council_meeting"] = council_data
            self.scheduler.set_state(state, state.get("candles", {}))
            self.scheduler.set_stage_info(
                council_result.summary,
                status="done" if council_status == "ok" else "error",
                detail=council_data.get("market_outlook") or council_result.summary,
                latency_ms=council_result.latency_ms,
            )
            self.audit.record_cycle(
                self.scheduler.current_cycle_id or "unknown",
                self.config.bot_mode,
                "trade_council",
                council_result.summary,
                council_data,
            )
        except Exception as exc:
            msg = f"Trade Council failed: {exc}"
            log.exception("Trade Council failed")
            result["agent_statuses"]["trade_council"] = {"status": "error"}
            result["errors"].append(msg)
            self.audit.log_activity("ERROR", "trade_council", msg)
            self.scheduler.set_stage_info(msg, status="error")

        # Stage 7: Capital.com Execution (Planet 6 — runs approved setups only)
        self.scheduler.set_stage("execution")
        cycle_id = self.scheduler.current_cycle_id or "unknown"
        evidence_ready = _execution_evidence_ready(proposals, news_status, entry_evidence_status)
        result["execution_evidence_ready"] = evidence_ready
        verdicts = list(council_data.get("verdicts") or [])
        approved_insts = {
            resolve_canonical_instrument(str(v.get("instrument") or ""), details_map): v
            for v in verdicts
            if str(v.get("decision") or "").upper() == "APPROVE"
        }
        vetoed_insts = {
            resolve_canonical_instrument(str(v.get("instrument") or ""), details_map): v
            for v in verdicts
            if str(v.get("decision") or "").upper() == "VETO"
        }

        proposal_by_inst = {
            resolve_canonical_instrument(str(p.get("instrument") or ""), details_map): p
            for p in proposals
        }
        risk_review_by_inst = {
            resolve_canonical_instrument(str(r.get("instrument") or ""), details_map): r
            for r in risk_reviews
        }
        news_bias_by_inst = {
            resolve_canonical_instrument(str(k), details_map): v
            for k, v in news_biases.items()
        }
        news_details_by_inst = {
            resolve_canonical_instrument(str(k), details_map): v
            for k, v in news_details.items()
        }
        analysis_by_inst = {
            resolve_canonical_instrument(str(a.get("instrument") or ""), details_map): a
            for a in entry_analyses
            if isinstance(a, dict)
        }

        risk_approved_insts = {
            inst
            for inst, review in risk_review_by_inst.items()
            if str(review.get("decision") or "").upper() == "APPROVE"
        }
        risk_status = str(
            result["agent_statuses"].get("risk_officer", {}).get("status") or "error"
        ).lower()
        risk_ready = risk_status == "ok" and all(
            inst in risk_approved_insts for inst in proposal_by_inst
        )
        council_ready = council_status == "ok"
        execution_blocked = bool(proposals) and not (evidence_ready and risk_ready and council_ready)
        result["execution_blocked"] = execution_blocked
        block_reason = ""
        if execution_blocked:
            missing: list[str] = []
            if not evidence_ready:
                missing.append("fresh news and a completed Entry review")
            if not risk_ready:
                missing.append("Risk Officer approval")
            if not council_ready:
                missing.append("a successful Trade Council")
            block_reason = "Execution blocked: missing " + ", ".join(missing)
            result["agent_statuses"]["execution"] = {"status": "error", "reason": block_reason}
            self.scheduler.set_stage_info(block_reason, status="error")
            self.audit.log_activity("ERROR", "execution", block_reason)
            approved_insts = {}
            vetoed_insts = {}
        else:
            result["agent_statuses"]["execution"] = {"status": "done" if proposals else "skip"}

        exec_count = 0
        open_fn = shared_ctx.get("open_position_fn") if not execution_blocked else None
        for inst, proposal in proposal_by_inst.items():
            if inst in approved_insts and open_fn is not None:
                self.scheduler.set_stage_info(
                    f"Executing approved setup for {inst} ({proposal.get('direction')})..."
                )
                meeting_context = {
                    "opened_by": "trade_council",
                    "cycle_id": cycle_id,
                    "instrument": inst,
                    "entry_proposal": dict(proposal),
                    "entry_analysis": analysis_by_inst.get(inst, {}),
                    "risk_review": risk_review_by_inst.get(inst, {}),
                    "news_bias": news_bias_by_inst.get(inst, {}),
                    "news_details": news_details_by_inst.get(inst, {}),
                    "council_verdict": approved_insts.get(inst, {}),
                    "market_outlook": council_data.get("market_outlook", ""),
                    "debate_transcript": council_data.get("debate_transcript", []),
                }
                exec_res = open_fn(
                    {
                        "instrument": inst,
                        "timeframe": proposal.get("timeframe"),
                        "direction": proposal.get("direction"),
                        "entry": proposal.get("entry"),
                        "size": proposal.get("size"),
                        "stop_loss": proposal.get("stop_loss"),
                        "take_profit": proposal.get("take_profit"),
                        "reason": proposal.get("reason"),
                        "confidence": proposal.get("confidence"),
                        "cycle_id": cycle_id,
                        "meeting_context": meeting_context,
                    }
                )
                exec_count += 1
                entry_decisions.append(
                    {
                        "tool": "open_position",
                        "instrument": inst,
                        "args": dict(proposal),
                        "result": exec_res,
                    }
                )
            elif inst in vetoed_insts:
                veto_info = vetoed_insts[inst]
                self._execution_results.append(
                    {
                        "action": "council_veto",
                        "instrument": inst,
                        "status": "vetoed",
                        "reason": veto_info.get("reason", "Vetoed by Trade Council"),
                    }
                )
                entry_decisions.append(
                    {
                        "tool": "council_veto",
                        "instrument": inst,
                        "args": dict(proposal),
                        "result": {"status": "vetoed", "reason": veto_info.get("reason", "Vetoed by Trade Council")},
                    }
                )

        self.scheduler.set_execution_results(self._execution_results)
        result["execution_results"] = list(self._execution_results)
        result["entry_decisions"] = entry_decisions

        if exec_count > 0:
            filled = sum(1 for e in self._execution_results if e.get("status") == "filled")
            self.scheduler.set_stage_info(
                f"Execution complete: {filled}/{exec_count} approved trade(s) filled on Capital.com.",
                status="done",
            )
        elif execution_blocked:
            self.scheduler.set_stage_info(block_reason, status="error")
        elif vetoed_insts:
            self.scheduler.set_stage_info(
                f"Execution skipped: {len(vetoed_insts)} setup(s) vetoed by Risk/Council.",
                status="done",
            )
        else:
            self.scheduler.set_stage_info(
                "No setups approved for execution this cycle.",
                status="done",
            )

        self.scheduler.set_stage("complete")
        state["summaries"] = summaries
        state["news_biases"] = news_biases
        state["news_details"] = news_details
        state["entry_selections"] = entry_selections
        state["entry_analyses"] = entry_analyses
        state["entry_decisions"] = entry_decisions
        state["risk_reviews"] = risk_reviews
        state["council_meeting"] = council_data
        state["skipped_instruments"] = result.get("skipped_instruments", [])
        self.scheduler.set_state(state, state.get("candles", {}))

        elapsed = round(time.time() - cycle_start, 2)
        completion = (
            f"Cycle complete in {elapsed}s — {len(proposals)} setup(s) proposed, "
            f"{len(approved_insts)} council approved, {exec_count} executed"
        )
        if execution_blocked:
            completion += " — execution blocked by safety evidence"
        self.scheduler.set_stage_info(completion, status="error" if execution_blocked else "done")
        self.audit.log_activity(
            "INFO",
            "pipeline",
            f"Cycle complete in {elapsed}s: {len(eligible)} eligible, {len(proposals)} proposed, {len(approved_insts)} approved",
        )
        return result

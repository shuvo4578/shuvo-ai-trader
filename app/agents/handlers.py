"""Bridge model tool calls to deterministic Python trading execution and risk audits."""

from __future__ import annotations

import logging
from typing import Any, Callable

from app.trading.lifecycle import (
    execute_close_position,
    execute_modify_position,
    execute_open_position,
    execute_reverse_position,
)
from config.instruments import (
    get_asset_class,
    get_base_quote,
    resolve_broker_epic,
    resolve_canonical_instrument,
)
from config.timeframes import TIMEFRAMES

logger = logging.getLogger(__name__)


def build_get_candles_fn(context: dict[str, Any]) -> Callable[[str, str, int], list[dict[str, Any]]]:
    cache: dict[str, dict[str, list[dict[str, Any]]]] = context.get("candles_cache") or {}
    details_map = context.get("details_map")

    def get_candles(instrument: str, timeframe: str, count: int) -> list[dict[str, Any]]:
        inst = resolve_canonical_instrument(instrument, details_map)
        per_tf = cache.get(inst) or {}
        series = per_tf.get(str(timeframe)) or []
        limit = max(1, min(int(count or 200), 300))
        return list(series[-limit:])

    return get_candles


def build_get_candles_mtf_fn(context: dict[str, Any]) -> Callable[[str, list[str], int], dict[str, Any]]:
    cache: dict[str, dict[str, list[dict[str, Any]]]] = context.get("candles_cache") or {}
    details_map = context.get("details_map")

    def get_candles_mtf(instrument: str, timeframes: list[str], count: int) -> dict[str, Any]:
        inst = resolve_canonical_instrument(instrument, details_map)
        per_tf = cache.get(inst) or {}
        limit = max(1, min(int(count or 60), 150))
        candles_by_tf: dict[str, list[dict[str, Any]]] = {}
        for tf in timeframes:
            series = per_tf.get(str(tf)) or []
            candles_by_tf[str(tf)] = list(series[-limit:])
        return {"instrument": inst, "candles_by_timeframe": candles_by_tf}

    return get_candles_mtf


def build_select_instruments_fn(context: dict[str, Any]) -> Callable[[dict[str, Any]], dict[str, Any]]:
    details_map = context.get("details_map")
    allowed_raw = context.get("eligible_instruments")
    allowed = (
        {resolve_canonical_instrument(x, details_map) for x in allowed_raw}
        if allowed_raw is not None
        else set()
    )

    def select_instruments(args: dict[str, Any]) -> dict[str, Any]:
        selected: list[str] = []
        dropped: list[str] = []
        for raw in args.get("instruments") or []:
            inst = resolve_canonical_instrument(str(raw), details_map)
            if inst not in allowed or inst in selected:
                dropped.append(str(raw))
                continue
            selected.append(inst)
        return {
            "status": "selected",
            "instruments": selected,
            "dropped": dropped,
            "reason": str(args.get("reason") or ""),
        }

    return select_instruments


def build_submit_entry_analysis_fn(context: dict[str, Any]) -> Callable[[dict[str, Any]], dict[str, Any]]:
    details_map = context.get("details_map")

    def submit_entry_analysis(args: dict[str, Any]) -> dict[str, Any]:
        inst = resolve_canonical_instrument(str(args.get("instrument") or ""), details_map)
        raw_review = (context.get("reviewed_raw") or {}).get(inst, {})
        per_tf = raw_review.get("candles_by_timeframe") if isinstance(raw_review, dict) else {}
        expected_tfs = tuple(context.get("required_timeframes") or TIMEFRAMES)
        if not isinstance(per_tf, dict) or any(len(per_tf.get(tf) or []) < 60 for tf in expected_tfs):
            return {
                "status": "rejected",
                "error": "Raw OHLC review requires at least 60 closed candles for every required timeframe.",
            }
        record = {
            "status": "recorded",
            "instrument": inst,
            "recommendation": str(args.get("recommendation") or "").upper(),
            "analysis": str(args.get("analysis") or "").strip()[:4000],
            "raw_review": {
                "counts": dict((raw_review or {}).get("counts") or {}),
                "first_timestamp": dict((raw_review or {}).get("first_timestamp") or {}),
                "last_timestamp": dict((raw_review or {}).get("last_timestamp") or {}),
            },
        }
        analyses = context.setdefault("entry_analyses", [])
        analyses[:] = [a for a in analyses if a.get("instrument") != inst]
        analyses.append(record)
        context.setdefault("analyzed_instruments", set()).add(inst)
        return record

    return submit_entry_analysis


def build_propose_setup_fn(context: dict[str, Any]) -> Callable[[dict[str, Any]], dict[str, Any]]:
    details_map = context.get("details_map")

    def propose_setup(args: dict[str, Any]) -> dict[str, Any]:
        inst = resolve_canonical_instrument(str(args.get("instrument") or ""), details_map)
        return {
            "status": "proposed",
            "instrument": inst,
            "timeframe": str(args.get("timeframe") or ""),
            "direction": str(args.get("direction") or "").upper(),
            "entry": float(args.get("entry") or 0.0),
            "size": float(args.get("size") or 0.0),
            "stop_loss": float(args.get("stop_loss") or 0.0),
            "take_profit": float(args.get("take_profit") or 0.0),
            "reason": str(args.get("reason") or ""),
            "confidence": args.get("confidence"),
        }

    return propose_setup


def build_open_position_fn(context: dict[str, Any]) -> Callable[..., dict[str, Any]]:
    client = context.get("capital_client")
    ledger = context.get("ledger")
    config = context.get("config")
    telegram = context.get("telegram")

    def open_position(args: dict[str, Any], is_scale_in: bool = False) -> dict[str, Any]:
        if client is None or ledger is None or config is None:
            return {"status": "rejected", "reason": "Execution context is incomplete"}

        details_map = context.get("details_map")
        instrument = resolve_canonical_instrument(str(args.get("instrument") or ""), details_map)
        epic = resolve_broker_epic(instrument, details_map)
        result = execute_open_position(
            client=client,
            ledger=ledger,
            config=config,
            epic=epic,
            direction=str(args.get("direction") or "").upper(),
            size=float(args.get("size") or 0),
            stop_level=float(args.get("stop_loss") or 0),
            profit_level=float(args.get("take_profit") or 0) or None,
            timeframe=str(args.get("timeframe") or ""),
            reason=str(args.get("reason") or ""),
            confidence=args.get("confidence"),
            requested_entry=float(args.get("entry") or 0) or None,
            is_scale_in=is_scale_in,
            parent_deal_id=str(args.get("scale_in_of") or "") or None,
            cycle_id=str(args.get("cycle_id") or "") or None,
            meeting_context=args.get("meeting_context") if isinstance(args.get("meeting_context"), dict) else None,
        )
        result["instrument"] = instrument
        result["timeframe"] = str(args.get("timeframe") or "")
        execution_results = context.setdefault("execution_results", [])
        execution_results.append({
            "action": "scale_in" if is_scale_in else "open_position",
            "instrument": instrument,
            "status": result.get("status", "unknown"),
            "deal_id": result.get("deal_id"),
            "reason": result.get("reason"),
        })
        scheduler = context.get("scheduler")
        if scheduler is not None:
            scheduler.set_execution_results(execution_results)
        if result.get("status") == "filled" and telegram is not None:
            fill = dict(result)
            fill["technical_reason"] = args.get("reason")
            try:
                telegram.send_trade_alert(fill, getattr(config, "bot_mode", "demo"))
            except Exception as exc:
                logger.warning("Telegram trade alert failed: %s", exc)
        return result

    return open_position


def build_skip_fn(context: dict[str, Any]) -> Callable[[dict[str, Any]], dict[str, Any]]:
    details_map = context.get("details_map")

    def skip(args: dict[str, Any]) -> dict[str, Any]:
        inst = resolve_canonical_instrument(str(args.get("instrument") or ""), details_map)
        return {
            "status": "skipped",
            "instrument": inst,
            "reason": str(args.get("reason") or ""),
        }

    return skip


def build_get_portfolio_exposure_fn(context: dict[str, Any]) -> Callable[[dict[str, Any]], dict[str, Any]]:
    details_map = context.get("details_map")

    def get_portfolio_exposure(_args: dict[str, Any]) -> dict[str, Any]:
        positions = context.get("positions") or (context.get("ledger").get_open_positions() if context.get("ledger") else [])
        usage = context.get("usage") or {}
        hard_limits = context.get("hard_limits") or {}
        currency_exposure: dict[str, int] = {}
        open_instruments: list[str] = []
        for pos in positions:
            inst = resolve_canonical_instrument(str(pos.get("instrument") or pos.get("epic") or ""), details_map)
            open_instruments.append(inst)
            direction = str(pos.get("direction") or "").upper()
            base, quote = get_base_quote(inst)
            delta = 1 if direction == "BUY" else -1
            currency_exposure[base] = currency_exposure.get(base, 0) + delta
            currency_exposure[quote] = currency_exposure.get(quote, 0) - delta
        return {
            "open_instruments": open_instruments,
            "currency_net_exposure": currency_exposure,
            "hard_limits": hard_limits,
            "usage": usage,
        }

    return get_portfolio_exposure


def build_audit_setup_risk_fn(context: dict[str, Any]) -> Callable[[dict[str, Any]], dict[str, Any]]:
    details_map = context.get("details_map")

    def audit_setup_risk(args: dict[str, Any]) -> dict[str, Any]:
        inst = resolve_canonical_instrument(str(args.get("instrument") or ""), details_map)
        direction = str(args.get("direction") or "").upper()
        entry = float(args.get("entry") or 0.0)
        sl = float(args.get("stop_loss") or 0.0)
        tp = float(args.get("take_profit") or 0.0)
        costs = (context.get("costs") or {}).get(inst, {})
        spread = float(costs.get("spread") or 0.0)
        tp_dist = abs(tp - entry)
        sl_dist = abs(entry - sl)
        spread_pct_of_tp = round((spread / tp_dist) * 100.0, 2) if tp_dist > 0 else 0.0
        rr = round(tp_dist / sl_dist, 2) if sl_dist > 0 else 0.0
        positions = context.get("positions") or (context.get("ledger").get_open_positions() if context.get("ledger") else [])
        open_same_class = [
            resolve_canonical_instrument(str(p.get("epic") or ""), details_map)
            for p in positions
            if get_asset_class(resolve_canonical_instrument(str(p.get("epic") or ""), details_map)) == get_asset_class(inst)
        ]
        return {
            "instrument": inst,
            "direction": direction,
            "spread": spread,
            "spread_percent_of_tp": spread_pct_of_tp,
            "reward_to_risk": rr,
            "overnight_long": costs.get("overnight_long"),
            "overnight_short": costs.get("overnight_short"),
            "same_asset_class_open": open_same_class,
            "usage": context.get("usage") or {},
        }

    return audit_setup_risk


def build_approve_setup_fn(context: dict[str, Any]) -> Callable[[dict[str, Any]], dict[str, Any]]:
    details_map = context.get("details_map")

    def approve_setup(args: dict[str, Any]) -> dict[str, Any]:
        inst = resolve_canonical_instrument(str(args.get("instrument") or ""), details_map)
        return {"status": "approved", "instrument": inst, "reason": str(args.get("reason") or "")}

    return approve_setup


def build_veto_setup_fn(context: dict[str, Any]) -> Callable[[dict[str, Any]], dict[str, Any]]:
    details_map = context.get("details_map")

    def veto_setup(args: dict[str, Any]) -> dict[str, Any]:
        inst = resolve_canonical_instrument(str(args.get("instrument") or ""), details_map)
        return {"status": "vetoed", "instrument": inst, "reason": str(args.get("reason") or "")}

    return veto_setup


def build_keep_position_fn(context: dict[str, Any]) -> Callable[[dict[str, Any]], dict[str, Any]]:
    ledger = context.get("ledger")
    details_map = context.get("details_map")

    def keep_position(args: dict[str, Any]) -> dict[str, Any]:
        deal_id = str(args.get("deal_id") or "")
        entry = ledger.get_position(deal_id) if ledger else None
        inst = resolve_canonical_instrument(str((entry or {}).get("epic") or ""), details_map)
        return {
            "status": "kept",
            "deal_id": deal_id,
            "instrument": inst,
            "reason": str(args.get("reason") or ""),
        }

    return keep_position


def build_modify_position_fn(context: dict[str, Any]) -> Callable[[dict[str, Any]], dict[str, Any]]:
    client = context.get("capital_client")
    ledger = context.get("ledger")
    details_map = context.get("details_map")

    def modify_position(args: dict[str, Any]) -> dict[str, Any]:
        if client is None or ledger is None:
            return {"status": "rejected", "reason": "Execution context is incomplete"}
        deal_id = str(args.get("deal_id") or "")
        entry = ledger.get_position(deal_id) or {}
        inst = resolve_canonical_instrument(str(entry.get("epic") or ""), details_map)
        try:
            result = execute_modify_position(
                client=client,
                ledger=ledger,
                deal_id=deal_id,
                stop_level=float(args["stop_loss"]) if args.get("stop_loss") is not None else None,
                profit_level=float(args["take_profit"]) if args.get("take_profit") is not None else None,
                reason=str(args.get("reason") or ""),
            )
            result["instrument"] = inst
            context.setdefault("execution_results", []).append({
                "action": "modify_position",
                "instrument": inst,
                "status": result.get("status", "unknown"),
                "deal_id": deal_id,
                "reason": result.get("reason"),
            })
            if context.get("scheduler") is not None:
                context["scheduler"].set_execution_results(context["execution_results"])
            return result
        except (TypeError, ValueError, OverflowError):
            return {"status": "rejected", "reason": "Invalid numeric modification values"}

    return modify_position


def build_scale_out_fn(context: dict[str, Any]) -> Callable[[dict[str, Any]], dict[str, Any]]:
    client = context.get("capital_client")

    def scale_out(args: dict[str, Any]) -> dict[str, Any]:
        hedging = None
        if client is not None and hasattr(client, "get"):
            try:
                from app.capital.accounts import get_account_preferences
                hedging = get_account_preferences(client).get("hedgingMode")
            except Exception:
                hedging = None
        return {
            "status": "rejected",
            "error": (
                "scale_out is not supported by the Capital.com REST API "
                "(no partial-close size parameter on DELETE /positions/{dealId})"
                + (f"; account hedgingMode={hedging}" if hedging is not None else "")
                + ". Use modify_position to protect profit or close_position to exit."
            ),
        }

    return scale_out


def build_scale_in_fn(context: dict[str, Any]) -> Callable[[dict[str, Any]], dict[str, Any]]:
    open_fn = build_open_position_fn(context)
    ledger = context.get("ledger")
    details_map = context.get("details_map")

    def scale_in(args: dict[str, Any]) -> dict[str, Any]:
        deal_id = str(args.get("deal_id") or "")
        if ledger is None:
            return {"status": "rejected", "reason": "Execution context is incomplete"}
        entry = ledger.get_position(deal_id)
        if entry is None or entry.get("status") != "OPEN":
            return {"status": "rejected", "reason": f"Deal {deal_id} is not currently open"}

        if getattr(context.get("config"), "bot_mode", "observe") not in {"demo", "live"}:
            return {"status": "rejected", "reason": "Trading is disabled in observe mode"}

        inst = resolve_canonical_instrument(str(entry.get("epic") or ""), details_map)
        open_args = {
            "instrument": inst,
            "direction": entry.get("direction"),
            "size": args.get("size"),
            "stop_loss": args.get("stop_loss"),
            "take_profit": args.get("take_profit") or entry.get("limit_level"),
            "timeframe": entry.get("timeframe"),
            "reason": f"Scale-in on {deal_id}: {args.get('reason')}",
            "scale_in_of": deal_id,
            "cycle_id": entry.get("cycle_id"),
            "meeting_context": {
                "type": "scale_in",
                "scale_in_of": deal_id,
                "scale_in_reason": str(args.get("reason") or ""),
                "original_meeting": entry.get("meeting_context") or {},
            },
        }
        result = open_fn(open_args, is_scale_in=True)
        result["scale_in_of"] = deal_id
        result["instrument"] = inst
        return result

    return scale_in


def build_close_position_fn(context: dict[str, Any]) -> Callable[[dict[str, Any]], dict[str, Any]]:
    client = context.get("capital_client")
    ledger = context.get("ledger")
    config = context.get("config")
    telegram = context.get("telegram")
    details_map = context.get("details_map")

    def close_position(args: dict[str, Any]) -> dict[str, Any]:
        if client is None or ledger is None:
            return {"status": "rejected", "reason": "Execution context is incomplete"}
        deal_id = str(args.get("deal_id") or "")
        entry = ledger.get_position(deal_id) or {}
        inst = resolve_canonical_instrument(str(entry.get("epic") or ""), details_map)
        try:
            result = execute_close_position(
                client=client,
                ledger=ledger,
                deal_id=deal_id,
                reason=str(args.get("reason") or ""),
            )
        except (TypeError, ValueError, OverflowError):
            return {"status": "rejected", "reason": "Invalid close position arguments"}
        result["instrument"] = inst
        context.setdefault("execution_results", []).append({
            "action": "close_position",
            "instrument": inst,
            "status": result.get("status", "unknown"),
            "deal_id": deal_id,
            "reason": result.get("reason"),
        })
        if context.get("scheduler") is not None:
            context["scheduler"].set_execution_results(context["execution_results"])
        if result.get("status") == "filled" and telegram is not None and config is not None:
            try:
                telegram.send_close_alert(
                    {
                        "deal_id": deal_id,
                        "epic": str(entry.get("epic") or ""),
                        "profit": result.get("profit"),
                        "close_price": result.get("close_price"),
                        "reason": args.get("reason"),
                    },
                    getattr(config, "bot_mode", "demo"),
                )
            except Exception as exc:
                logger.warning("Telegram close alert failed: %s", exc)
        return result

    return close_position


def build_reverse_position_fn(context: dict[str, Any]) -> Callable[[dict[str, Any]], dict[str, Any]]:
    client = context.get("capital_client")
    ledger = context.get("ledger")
    config = context.get("config")
    details_map = context.get("details_map")

    def reverse_position(args: dict[str, Any]) -> dict[str, Any]:
        if client is None or ledger is None or config is None:
            return {"status": "rejected", "reason": "Execution context is incomplete"}
        deal_id = str(args.get("deal_id") or "")
        entry = ledger.get_position(deal_id) or {}
        inst = resolve_canonical_instrument(str(entry.get("epic") or ""), details_map)
        try:
            result = execute_reverse_position(
                client=client,
                ledger=ledger,
                config=config,
                deal_id=deal_id,
                new_epic=str(entry.get("epic") or ""),
                new_direction=str(args.get("new_direction") or "").upper(),
                new_size=float(args.get("size") or 0),
                new_stop=float(args.get("stop_loss") or 0),
                new_profit=float(args["take_profit"]) if args.get("take_profit") is not None else None,
                timeframe=str(entry.get("timeframe") or ""),
                reason=str(args.get("reason") or ""),
            )
            result["instrument"] = inst
            context.setdefault("execution_results", []).append({
                "action": "reverse_position",
                "instrument": inst,
                "status": result.get("status", "unknown"),
                "deal_id": result.get("deal_id") or deal_id,
                "reason": result.get("reason"),
            })
            if context.get("scheduler") is not None:
                context["scheduler"].set_execution_results(context["execution_results"])
            return result
        except (TypeError, ValueError, OverflowError):
            return {"status": "rejected", "reason": "Invalid numeric reversal values"}

    return reverse_position


def register_tool_handlers(context: dict[str, Any]) -> dict[str, Any]:
    """Attach every dispatch handler to a cycle context (mutates and returns it)."""
    context["get_candles_fn"] = build_get_candles_fn(context)
    context["get_candles_mtf_fn"] = build_get_candles_mtf_fn(context)
    context["select_instruments_fn"] = build_select_instruments_fn(context)
    context["submit_entry_analysis_fn"] = build_submit_entry_analysis_fn(context)
    context["open_position_fn"] = build_open_position_fn(context)
    context["propose_setup_fn"] = build_propose_setup_fn(context)
    context["skip_fn"] = build_skip_fn(context)
    context["get_portfolio_exposure_fn"] = build_get_portfolio_exposure_fn(context)
    context["audit_setup_risk_fn"] = build_audit_setup_risk_fn(context)
    context["approve_setup_fn"] = build_approve_setup_fn(context)
    context["veto_setup_fn"] = build_veto_setup_fn(context)
    context["keep_position_fn"] = build_keep_position_fn(context)
    context["modify_position_fn"] = build_modify_position_fn(context)
    context["scale_in_fn"] = build_scale_in_fn(context)
    context["scale_out_fn"] = build_scale_out_fn(context)
    context["close_position_fn"] = build_close_position_fn(context)
    context["reverse_position_fn"] = build_reverse_position_fn(context)
    return context

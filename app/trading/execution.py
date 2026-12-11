"""Deterministic Capital.com order preflight validation and execution helpers."""

from __future__ import annotations

import math
from decimal import Decimal, ROUND_DOWN
from typing import Any

from app.trading.risk import calculate_trade_risk, check_hard_limits


def calculate_spread(bid: float, ask: float) -> float:
    """Return non-negative bid-ask spread."""
    if not (math.isfinite(bid) and math.isfinite(ask)):
        return 0.0
    return round(max(0.0, float(ask) - float(bid)), 6)


def round_size_to_increment(
    size: float,
    min_size: float,
    max_size: float,
    increment: float,
) -> float:
    """Round deal size down to broker size increment and validate min/max bounds."""
    if not all(math.isfinite(x) for x in (size, min_size, max_size, increment)):
        return 0.0
    if size <= 0 or increment <= 0 or min_size <= 0 or max_size < min_size:
        return 0.0

    capped = min(float(size), float(max_size))
    d_size = Decimal(str(capped))
    d_inc = Decimal(str(increment))
    steps = (d_size / d_inc).to_integral_value(rounding=ROUND_DOWN)
    rounded = float(steps * d_inc)

    if rounded < min_size:
        return 0.0
    return rounded


def build_order_report(
    entry: float,
    sl: float,
    tp: float | None,
    spread: float,
    risk: float,
    rr_ratio: float | None,
) -> dict[str, Any]:
    """Build structured order report returned to the AI model."""
    return {
        "entry": round(float(entry), 6),
        "stop_level": round(float(sl), 6),
        "profit_level": round(float(tp), 6) if tp is not None else None,
        "spread": round(float(spread), 6),
        "risk_amount": round(float(risk), 2),
        "reward_to_risk": round(float(rr_ratio), 2) if rr_ratio is not None else None,
    }


def _extract_rule_value(rules: dict[str, Any], key: str, default: float) -> float:
    val = rules.get(key)
    if isinstance(val, dict):
        val = val.get("value")
    if val is None:
        return default
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _convert_rule(
    rules: dict[str, Any],
    key: str,
    reference_price: float,
    tick_size: float = 0.0,
) -> float | None:
    """Convert a broker distance rule ({unit, value}) into a real price distance.

    POINTS values from Capital.com are already expressed in price units for these epics.
    PERCENTAGE values scale with the current price.
    """
    rule = rules.get(key)
    if not isinstance(rule, dict):
        return None
    raw = rule.get("value")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value <= 0:
        return None

    unit = str(rule.get("unit") or "").upper()
    if unit == "PERCENTAGE":
        if reference_price <= 0:
            return None
        return reference_price * (value / 100.0)
    if unit == "POINTS" and tick_size > 0:
        return value * tick_size
    return value


def validate_order_preflight(
    epic: str,
    direction: str,
    size: float,
    stop_level: float,
    profit_level: float | None,
    entry_price: float,
    dealing_rules: dict[str, Any],
    market_status: str,
    account_balance: float,
    current_usage: dict[str, Any],
    max_trades: int,
    max_risk_pct: float,
    instrument_details: dict[str, Any],
    is_scale_in: bool = False,
) -> tuple[bool, str, dict[str, Any]]:
    """Run deterministic preflight validation before submitting an order to Capital.com."""
    status = str(market_status or "").upper()
    if status != "TRADEABLE":
        return False, f"Market {epic} is not TRADEABLE (status={status or 'UNKNOWN'})", {}

    dir_norm = str(direction or "").upper()
    if dir_norm not in ("BUY", "SELL"):
        return False, f"Invalid direction {direction!r}; expected BUY or SELL", {}

    for label, val in (("entry_price", entry_price), ("stop_level", stop_level), ("size", size)):
        if val is None or not math.isfinite(float(val)) or float(val) <= 0:
            return False, f"{label} must be a finite positive number", {}

    entry = float(entry_price)
    sl = float(stop_level)
    tp: float | None = None
    if profit_level is not None:
        if not math.isfinite(float(profit_level)) or float(profit_level) <= 0:
            return False, "profit_level must be a finite positive number", {}
        tp = float(profit_level)

    # Validate SL/TP sides relative to entry
    if dir_norm == "BUY":
        if sl >= entry:
            return False, f"BUY stop_level ({sl}) must be below entry_price ({entry})", {}
        if tp is not None and tp <= entry:
            return False, f"BUY profit_level ({tp}) must be above entry_price ({entry})", {}
    else:
        if sl <= entry:
            return False, f"SELL stop_level ({sl}) must be above entry_price ({entry})", {}
        if tp is not None and tp >= entry:
            return False, f"SELL profit_level ({tp}) must be below entry_price ({entry})", {}

    # Dealing rules: size bounds and increment
    min_size = _extract_rule_value(dealing_rules, "minDealSize", 0.01)
    max_size = _extract_rule_value(dealing_rules, "maxDealSize", 100000.0)
    increment = _extract_rule_value(dealing_rules, "minSizeIncrement", _extract_rule_value(dealing_rules, "sizeIncrement", min_size))
    if increment <= 0:
        increment = min_size

    rounded_size = round_size_to_increment(float(size), min_size, max_size, increment)
    if rounded_size <= 0:
        return (
            False,
            f"Size {size} invalid for dealing rules (min={min_size}, max={max_size}, inc={increment})",
            {},
        )

    # Dealing rules: stop and limit distance (unit-aware)
    tick_size = float(instrument_details.get("tickSize") or 0.0) or 0.0
    min_stop_dist = _convert_rule(dealing_rules, "minStopOrProfitDistance", entry, tick_size) or 0.0
    max_stop_dist = _convert_rule(dealing_rules, "maxStopOrProfitDistance", entry, tick_size)

    stop_dist = abs(entry - sl)
    if stop_dist < min_stop_dist:
        return (
            False,
            f"Stop distance {stop_dist:.6f} is below broker minimum {min_stop_dist:.6f}",
            {},
        )
    if max_stop_dist is not None and stop_dist > max_stop_dist:
        return (
            False,
            f"Stop distance {stop_dist:.6f} exceeds broker maximum {max_stop_dist:.6f}",
            {},
        )

    if tp is not None:
        tp_dist = abs(tp - entry)
        if tp_dist < min_stop_dist:
            return (
                False,
                f"Profit distance {tp_dist:.6f} is below broker minimum {min_stop_dist:.6f}",
                {},
            )
        if max_stop_dist is not None and tp_dist > max_stop_dist:
            return (
                False,
                f"Profit distance {tp_dist:.6f} exceeds broker maximum {max_stop_dist:.6f}",
                {},
            )

    # Margin check if broker margin metadata is present
    available_margin = instrument_details.get("available_margin", current_usage.get("available_margin"))
    margin_factor = instrument_details.get("marginFactor")
    if available_margin is not None and margin_factor is not None:
        try:
            avail = float(available_margin)
            mf = float(margin_factor)
            mf_unit = str(instrument_details.get("marginFactorUnit", "PERCENTAGE")).upper()
            rate = mf / 100.0 if mf_unit == "PERCENTAGE" else mf
            lot_sz = float(instrument_details.get("lotSize", 1.0) or 1.0)
            req_margin = rounded_size * lot_sz * entry * rate
            if req_margin > avail:
                return (
                    False,
                    f"Insufficient margin: required {req_margin:.2f} > available {avail:.2f}",
                    {},
                )
        except (TypeError, ValueError):
            pass

    # Risk calculation & hard limits
    lot_size = float(instrument_details.get("lotSize", 1.0) or 1.0)
    scaling_factor = float(instrument_details.get("scalingFactor", 1.0) or 1.0)
    inst_ccy = str(instrument_details.get("currency", "USD") or "USD")
    acct_ccy = str(instrument_details.get("account_currency", "USD") or "USD")
    fx_rate = instrument_details.get("fx_rate")
    if fx_rate is not None:
        fx_rate = float(fx_rate)

    try:
        trade_risk = calculate_trade_risk(
            stop_distance=stop_dist,
            size=rounded_size,
            lot_size=lot_size,
            scaling_factor=scaling_factor,
            instrument_currency=inst_ccy,
            account_currency=acct_ccy,
            fx_rate=fx_rate,
        )
    except ValueError as exc:
        return False, f"Cannot determine trade risk: {exc}", {}

    open_count = int(current_usage.get("open_count", 0))
    total_risk = float(current_usage.get("total_risk", 0.0))
    allowed, limit_reason = check_hard_limits(
        current_open_count=open_count,
        current_total_risk=total_risk,
        account_balance=float(account_balance),
        new_trade_risk=trade_risk,
        max_trades=int(max_trades),
        max_risk_pct=float(max_risk_pct),
        is_scale_in=is_scale_in,
    )
    if not allowed:
        return False, limit_reason, {}

    rr_ratio: float | None = None
    if tp is not None and stop_dist > 0:
        rr_ratio = abs(tp - entry) / stop_dist

    bid = float(instrument_details.get("bid", entry) or entry)
    ask = float(instrument_details.get("ask", entry) or entry)
    spread = calculate_spread(bid, ask)

    adjusted = {
        "epic": epic,
        "direction": dir_norm,
        "size": rounded_size,
        "entry_price": entry,
        "stop_level": sl,
        "profit_level": tp,
        "trade_risk": trade_risk,
        "spread": spread,
        "reward_to_risk": round(rr_ratio, 2) if rr_ratio is not None else None,
        "report": build_order_report(entry, sl, tp, spread, trade_risk, rr_ratio),
    }
    return True, "", adjusted

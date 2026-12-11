"""Hard-limit risk management: load/save limits, calculate trade risk, enforce limits."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from config.settings import (
    DATA_DIR,
    DEFAULT_MAX_CONCURRENT_TRADES,
    DEFAULT_MAX_RISK_PERCENT,
)

SETTINGS_FILE = DATA_DIR / "settings.json"


# ---------------------------------------------------------------------------
# Hard-limit persistence
# ---------------------------------------------------------------------------

def load_hard_limits(settings_path: Path | None = None) -> tuple[int, float]:
    """Read MAX_CONCURRENT_TRADES and MAX_RISK_PERCENT from local settings.json."""
    path = settings_path or SETTINGS_FILE
    max_trades = DEFAULT_MAX_CONCURRENT_TRADES
    max_risk_pct = DEFAULT_MAX_RISK_PERCENT
    try:
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                max_trades = max(1, int(raw.get("max_concurrent_trades", max_trades)))
                loaded_pct = float(raw.get("max_risk_percent", max_risk_pct))
                if math.isfinite(loaded_pct):
                    max_risk_pct = min(100.0, max(0.1, loaded_pct))
    except Exception:
        pass
    return max_trades, max_risk_pct


def save_hard_limits(
    settings_path: Path | None = None,
    max_trades: int | None = None,
    max_risk_pct: float | None = None,
) -> None:
    """Persist the two hard limits to local settings.json (preserves other keys)."""
    path = settings_path or SETTINGS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, Any] = {}
    try:
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                existing = raw
    except Exception:
        pass
    if max_trades is not None:
        existing["max_concurrent_trades"] = max(1, int(max_trades))
    if max_risk_pct is not None:
        value = float(max_risk_pct)
        if not math.isfinite(value) or value < 0.1 or value > 100:
            raise ValueError("max_risk_percent must be between 0.1 and 100")
        existing["max_risk_percent"] = round(value, 2)
    path.write_text(json.dumps(existing, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# Trade risk calculation
# ---------------------------------------------------------------------------

def calculate_trade_risk(
    stop_distance: float,
    size: float,
    lot_size: float,
    scaling_factor: float,
    instrument_currency: str,
    account_currency: str,
    fx_rate: float | None = None,
) -> float:
    """Return risk in account currency for a single trade.

    Risk = abs(stop_distance) * size * lot_size * scaling_factor * fx_conversion.

    Parameters
    ----------
    stop_distance:
        Distance from entry to stop in price units (absolute).
    size:
        Deal size in units of the instrument.
    lot_size:
        Contract value-per-point (e.g. 1 for FX, 100 for indices).
    scaling_factor:
        Additional multiplier for the instrument (usually 1.0).
    instrument_currency:
        3-letter currency the instrument profit/loss settles in.
    account_currency:
        3-letter currency of the trading account balance.
    fx_rate:
        Conversion rate from instrument_currency to account_currency.
        Required when they differ.

    Raises
    ------
    ValueError
        If the risk cannot be determined reliably.
    """
    if not all(math.isfinite(v) for v in (stop_distance, size, lot_size, scaling_factor)):
        raise ValueError("One or more numeric parameters are not finite")
    if abs(stop_distance) < 1e-12 or size <= 0 or lot_size <= 0 or scaling_factor <= 0:
        raise ValueError("stop_distance, size, lot_size, and scaling_factor must be positive")

    risk_instrument_ccy = abs(stop_distance) * size * lot_size * scaling_factor

    inst_ccy = instrument_currency.upper().strip()
    acct_ccy = account_currency.upper().strip()

    if inst_ccy == acct_ccy:
        return round(risk_instrument_ccy, 2)

    if fx_rate is None or not math.isfinite(fx_rate) or fx_rate <= 0:
        raise ValueError(
            f"Cannot determine FX rate from {inst_ccy} to {acct_ccy}: "
            f"fx_rate={fx_rate}"
        )
    return round(risk_instrument_ccy * fx_rate, 2)


# ---------------------------------------------------------------------------
# Hard-limit enforcement
# ---------------------------------------------------------------------------

def check_hard_limits(
    current_open_count: int,
    current_total_risk: float,
    account_balance: float,
    new_trade_risk: float,
    max_trades: int,
    max_risk_pct: float,
    is_scale_in: bool = False,
) -> tuple[bool, str]:
    """Check whether a new trade (or scale-in) is allowed by both hard limits.

    Returns (allowed, reason_if_rejected).
    """
    if account_balance <= 0:
        return False, "Account balance is zero or negative"

    # Trade-count check: scale-in does not add a new slot
    if not is_scale_in:
        if current_open_count >= max_trades:
            return (
                False,
                f"Max concurrent trades reached: {current_open_count}/{max_trades}",
            )

    # Risk-percent check
    new_total_risk = current_total_risk + new_trade_risk
    max_risk_amount = account_balance * (max_risk_pct / 100.0)
    if new_total_risk > max_risk_amount:
        used_pct = round((current_total_risk / account_balance) * 100.0, 2) if account_balance > 0 else 0.0
        new_pct = round((new_total_risk / account_balance) * 100.0, 2) if account_balance > 0 else 0.0
        return (
            False,
            f"Max risk exceeded: adding {new_trade_risk:.2f} would bring total risk to "
            f"{new_total_risk:.2f} ({new_pct:.2f}% of {account_balance:.2f}), "
            f"limit is {max_risk_pct:.2f}% ({max_risk_amount:.2f}). "
            f"Currently using {used_pct:.2f}%.",
        )

    return True, ""


# ---------------------------------------------------------------------------
# Current usage for model context
# ---------------------------------------------------------------------------

def unwrap_broker_position(pos: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Normalise a Capital.com position row into (position_data, market_data).

    Capital.com returns {"position": {...}, "market": {...}}; newer mock/legacy shapes
    may be flat. Both are handled here so every caller sees the same structure.
    """
    if not isinstance(pos, dict):
        return {}, {}
    data = pos.get("position")
    market = pos.get("market") or pos.get("marketData") or {}
    if isinstance(data, dict):
        return data, market if isinstance(market, dict) else {}
    return pos, market if isinstance(market, dict) else {}


def position_deal_id(pos: dict[str, Any]) -> str:
    data, _ = unwrap_broker_position(pos)
    return str(data.get("dealId") or data.get("deal_id") or "")


def position_epic(pos: dict[str, Any]) -> str:
    data, market = unwrap_broker_position(pos)
    return str(market.get("epic") or data.get("epic") or "")


def _stop_distance(entry: float, sl: float, direction: str) -> float:
    """Price distance at risk. A position without a stop is valued at its full entry
    price (fail closed) instead of being treated as risk-free."""
    if sl <= 0:
        return entry
    if direction == "BUY":
        return max(0.0, entry - sl)
    if direction == "SELL":
        return max(0.0, sl - entry)
    return abs(entry - sl)


def _position_risk(pos: dict[str, Any], ledger_entry: dict[str, Any] | None = None) -> float:
    """Estimate a single position's stop risk in account currency.

    Risk = stop distance x size x contract value (lotSize x scaling factor).
    A stop at or beyond break-even counts as zero risk.
    """
    data, market = unwrap_broker_position(pos)
    entry = float(data.get("level") or (ledger_entry or {}).get("entry_price") or 0.0)
    sl = float(data.get("stopLevel") or (ledger_entry or {}).get("stop_level") or 0.0)
    if entry <= 0:
        return 0.0

    direction = str(data.get("direction") or (ledger_entry or {}).get("direction") or "").upper()
    distance = _stop_distance(entry, sl, direction)
    if distance <= 0:
        return 0.0

    size = float(
        data.get("size")
        or data.get("dealSize")
        or (ledger_entry or {}).get("size")
        or 0.0
    )
    if size <= 0:
        return 0.0

    lot_size = float(market.get("lotSize") or data.get("contractSize") or 1.0)
    scaling = float(market.get("scalingFactor") or 1.0)
    return abs(distance * size * lot_size * scaling)


def check_risk_delta(
    current_total_risk: float,
    risk_delta: float,
    account_balance: float,
    max_risk_pct: float,
) -> tuple[bool, str]:
    """Allow a modification only when added risk keeps the portfolio inside MAX_RISK_PERCENT."""
    if account_balance <= 0:
        return False, "Account balance is zero or negative"
    max_amount = account_balance * (max_risk_pct / 100.0)
    projected = current_total_risk + max(0.0, risk_delta)
    if projected > max_amount:
        return (
            False,
            f"Risk increase would raise total risk to {projected:.2f} "
            f"({(projected / account_balance) * 100.0:.2f}%), above the {max_risk_pct:.2f}% limit",
        )
    return True, ""


def confirmed_closed_market_deal_ids(
    ledger_entries: list[dict[str, Any]],
    risk_metadata: dict[str, dict[str, Any]] | None = None,
) -> set[str]:
    """Return open deals whose own broker market is confirmed CLOSED.

    Unknown, missing, or failed market status is deliberately not treated as
    closed, so an unverifiable position keeps consuming a slot and risk capacity.
    """
    closed: set[str] = set()
    metadata = risk_metadata or {}
    for entry in ledger_entries:
        if entry.get("status") == "CLOSED":
            continue
        deal_id = str(entry.get("deal_id") or "")
        if not deal_id:
            continue
        status = str((metadata.get(deal_id) or {}).get("market_status") or "").upper()
        if status == "CLOSED":
            closed.add(deal_id)
    return closed


def active_risk_metadata(
    ledger_entries: list[dict[str, Any]],
    risk_metadata: dict[str, dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Return risk metadata excluding deals temporarily parked by a closed market."""
    closed = confirmed_closed_market_deal_ids(ledger_entries, risk_metadata)
    return {
        str(deal_id): meta
        for deal_id, meta in (risk_metadata or {}).items()
        if str(deal_id) not in closed
    }


def get_current_usage(
    positions: list[dict[str, Any]],
    ledger_entries: list[dict[str, Any]],
    account_balance: float,
    risk_metadata: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute current hard-limit usage from open positions."""
    max_trades, max_risk_pct = load_hard_limits()

    risk_metadata = risk_metadata or {}
    # A position whose own market is confirmed closed cannot be traded right now, so
    # it is parked from capacity calculations until that market reopens. The broker
    # position and ledger row stay OPEN; only this derived usage excludes it.
    closed_market_ids = confirmed_closed_market_deal_ids(ledger_entries, risk_metadata)
    live_position_ids = {position_deal_id(pos) for pos in positions}
    excluded_deal_ids = sorted(closed_market_ids & live_position_ids)
    bot_deal_ids = {
        str(e.get("deal_id"))
        for e in ledger_entries
        if e.get("status") != "CLOSED" and str(e.get("deal_id")) not in closed_market_ids
    }
    # Scale-in legs belong to a parent trade and must not consume an extra trade slot.
    live_bot_ids = {position_deal_id(p) for p in positions} & bot_deal_ids
    scale_in_leg_ids = {
        str(e.get("deal_id"))
        for e in ledger_entries
        if e.get("status") != "CLOSED"
        and str(e.get("deal_id")) not in closed_market_ids
        and e.get("parent_deal_id")
        and str(e.get("parent_deal_id")) in live_bot_ids
    }
    open_count = 0
    total_risk = 0.0

    for pos in positions:
        deal_id = position_deal_id(pos)
        if not deal_id or deal_id not in bot_deal_ids:
            continue
        if deal_id not in scale_in_leg_ids:
            open_count += 1
        ledger_match = next((e for e in ledger_entries if str(e.get("deal_id")) == deal_id), None)
        meta = risk_metadata.get(deal_id)
        if risk_metadata and (not meta or not meta.get("reliable")):
            # Fail closed: unknown existing risk is represented as unbounded so no new risk is allowed.
            total_risk = float("inf")
            continue
        risk = _position_risk(pos, ledger_match)
        if meta and meta.get("reliable"):
            entry = float(unwrap_broker_position(pos)[0].get("level") or (ledger_match or {}).get("entry_price") or 0)
            sl = float(unwrap_broker_position(pos)[0].get("stopLevel") or (ledger_match or {}).get("stop_level") or 0)
            size = float(unwrap_broker_position(pos)[0].get("size") or (ledger_match or {}).get("size") or 0)
            direction = str(unwrap_broker_position(pos)[0].get("direction") or (ledger_match or {}).get("direction") or "").upper()
            distance = _stop_distance(entry, sl, direction)
            risk = distance * size * float(meta.get("lot_size") or 0) * float(meta.get("scaling_factor") or 1) * float(meta.get("fx_rate") or 0)
        total_risk += risk

    if account_balance > 0:
        total_risk_pct = round((total_risk / account_balance) * 100.0, 2)
    else:
        # No usable balance: never report spare risk capacity.
        total_risk_pct = max_risk_pct if total_risk > 0 else 0.0
    max_risk_amount = account_balance * (max_risk_pct / 100.0) if account_balance > 0 else 0.0

    return {
        "open_count": open_count,
        # Aliases used by the expert prompts
        "open_trade_count": open_count,
        "max_trades": max_trades,
        "total_risk": round(total_risk, 2),
        "total_risk_pct": total_risk_pct,
        "total_risk_percent": total_risk_pct,
        "max_risk_pct": max_risk_pct,
        "remaining_slots": max(0, max_trades - open_count),
        "remaining_risk_pct": round(max(0.0, max_risk_pct - total_risk_pct), 2),
        "remaining_risk_percent": round(max(0.0, max_risk_pct - total_risk_pct), 2),
        "remaining_risk_amount": round(max(0.0, max_risk_amount - total_risk), 2),
        "account_balance": round(account_balance, 2),
        "balance": round(account_balance, 2),
        "closed_market_deals": excluded_deal_ids,
        "closed_market_count": len(excluded_deal_ids),
    }

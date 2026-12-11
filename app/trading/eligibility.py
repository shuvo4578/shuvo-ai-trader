"""Market eligibility and quote freshness checks."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

from config.instruments import EPIC_CANDIDATES, EPIC_MAP, WATCHLIST
from config.settings import DEFAULT_QUOTE_FRESHNESS_SECONDS, MIN_CLOSED_CANDLES_REQUIRED


def _parse_utc_timestamp(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y/%m/%d %H:%M:%S"):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt


def check_quote_freshness(
    update_time_utc: str | None,
    threshold_seconds: int = DEFAULT_QUOTE_FRESHNESS_SECONDS,
    now: datetime | None = None,
) -> tuple[bool, float]:
    """Return (is_fresh, age_seconds) for a Capital.com UTC quote timestamp."""
    parsed = _parse_utc_timestamp(update_time_utc)
    if parsed is None:
        return False, float("inf")
    ref = now or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    else:
        ref = ref.astimezone(timezone.utc)
    age = max(0.0, (ref - parsed).total_seconds())
    return age <= float(threshold_seconds), age


def _extract_snapshot(market_details: dict[str, Any]) -> dict[str, Any]:
    snap = market_details.get("snapshot")
    if isinstance(snap, dict):
        return snap
    return market_details


def _finite_pos(val: Any) -> float | None:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or f <= 0:
        return None
    return f


def check_instrument_eligibility(
    instrument: str,
    market_details: dict[str, Any] | None,
    freshness_threshold: int = DEFAULT_QUOTE_FRESHNESS_SECONDS,
    now: datetime | None = None,
    quote_time_utc: str | None = None,
) -> tuple[bool, str]:
    """Check the broker's live market status, bid/ask, quote freshness, and candle history.

    `quote_time_utc` is the already-converted true-UTC timestamp for the quote. When it
    is supplied it takes precedence over the raw snapshot fields, because Capital.com's
    `snapshot.updateTime` is in the broker's local clock, not UTC.
    """
    if not market_details or not isinstance(market_details, dict):
        return False, "Epic unavailable or market details missing"

    if market_details.get("error"):
        return False, str(market_details["error"])

    snapshot = _extract_snapshot(market_details)
    status = str(snapshot.get("marketStatus") or market_details.get("marketStatus") or "").upper()
    if status != "TRADEABLE":
        reason = f"Market status is {status or 'UNKNOWN'} (not TRADEABLE)"
        return False, reason

    bid = _finite_pos(snapshot.get("bid"))
    ask = _finite_pos(snapshot.get("offer") if snapshot.get("offer") is not None else snapshot.get("ask"))
    if bid is None or ask is None:
        return False, "Missing or invalid bid/ask quote"

    update_time = (
        quote_time_utc
        or snapshot.get("updateTimeUTC")
        or market_details.get("updateTimeUTC")
    )
    if not update_time:
        # No trustworthy UTC timestamp: never assume a quote is fresh.
        return False, "Quote timestamp unavailable in UTC (cannot verify freshness)"
    is_fresh, age = check_quote_freshness(update_time, freshness_threshold, now=now)
    if not is_fresh:
        if math.isinf(age):
            return False, "Quote timestamp missing or unparseable"
        return False, f"Stale quote ({age:.0f}s > {freshness_threshold}s)"

    candle_count = market_details.get("closed_candles_count")
    if candle_count is not None and int(candle_count) < MIN_CLOSED_CANDLES_REQUIRED:
        return (
            False,
            f"Insufficient closed candles ({int(candle_count)} < {MIN_CLOSED_CANDLES_REQUIRED})",
        )

    return True, ""


def _fetch_market_for_instrument(client: Any, instrument: str) -> tuple[str | None, dict[str, Any] | None, str]:
    from app.capital.markets import get_market_details as capital_get_market_details

    candidates = EPIC_CANDIDATES.get(instrument, (EPIC_MAP.get(instrument, instrument),))
    last_err = "Epic not found"
    for epic in candidates:
        try:
            if hasattr(client, "get_market"):
                details = client.get_market(epic)
            elif hasattr(client, "get_market_details"):
                details = client.get_market_details(epic)
            elif hasattr(client, "get"):
                details = capital_get_market_details(client, epic)
            elif hasattr(client, "request"):
                details = client.request("GET", f"/api/v1/markets/{epic}")
            else:
                return None, None, "Capital client does not support market lookup"

            if isinstance(details, dict) and (details.get("instrument") or details.get("snapshot")):
                details.setdefault("resolved_epic", epic)
                return epic, details, ""
        except Exception as exc:
            last_err = str(exc) or f"Failed lookup for {epic}"
    return None, None, last_err


def get_eligible_instruments(
    client: Any,
    config: Any,
    now: datetime | None = None,
) -> list[tuple[str, dict[str, Any], str]]:
    """Evaluate all 24 watchlist instruments and return (instrument, market_details, skip_reason)."""
    threshold = int(getattr(config, "quote_freshness_seconds", DEFAULT_QUOTE_FRESHNESS_SECONDS))
    results: list[tuple[str, dict[str, Any], str]] = []

    for instrument in WATCHLIST:
        epic, details, fetch_err = _fetch_market_for_instrument(client, instrument)
        if details is None:
            results.append((instrument, {}, f"Unavailable: {fetch_err}"))
            continue

        quote_utc = None
        try:
            from app.capital.markets import quote_time_utc
            quote_utc = quote_time_utc(client, details)
        except Exception:
            quote_utc = None

        eligible, reason = check_instrument_eligibility(
            instrument,
            details,
            freshness_threshold=threshold,
            now=now,
            quote_time_utc=quote_utc,
        )
        results.append((instrument, details, "" if eligible else reason))

    return results

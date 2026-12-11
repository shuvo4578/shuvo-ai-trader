"""Fresh FX conversion helpers used by conservative portfolio-risk valuation."""

from __future__ import annotations

import logging
import math
from typing import Any

from app.capital.markets import get_market_details, quote_time_utc
from app.trading.eligibility import check_quote_freshness
from config.instruments import EPIC_MAP

log = logging.getLogger(__name__)

# Direct FX instruments available in the project watchlist.
_CCY_USD_EPICS = {
    "AUD": EPIC_MAP["AUDUSD"],
    "EUR": EPIC_MAP["EURUSD"],
    "GBP": EPIC_MAP["GBPUSD"],
    "NZD": EPIC_MAP["NZDUSD"],
}
_USD_CCY_EPICS = {
    "CAD": EPIC_MAP["USDCAD"],
    "CHF": EPIC_MAP["USDCHF"],
    "JPY": EPIC_MAP["USDJPY"],
}


def _market_details_compatible(client: Any, epic: str) -> dict[str, Any]:
    """Fetch a market snapshot through either adapter or production client APIs."""
    if hasattr(client, "get_market"):
        try:
            result = client.get_market(epic)
            if isinstance(result, dict):
                return result
        except Exception:
            pass
    if hasattr(client, "get_market_details"):
        try:
            result = client.get_market_details(epic)
            if isinstance(result, dict):
                return result
        except Exception:
            pass
    result = get_market_details(client, epic)
    if not isinstance(result, dict):
        raise ValueError(f"Invalid market response for {epic}")
    return result


def _mid_quote_usd(client: Any, currency: str, threshold_seconds: int) -> float:
    """Return USD per one unit of currency using a fresh tradeable pair quote."""
    ccy = currency.upper()
    if ccy == "USD":
        return 1.0

    if ccy in _CCY_USD_EPICS:
        epic = _CCY_USD_EPICS[ccy]
        inverse = False
    elif ccy in _USD_CCY_EPICS:
        epic = _USD_CCY_EPICS[ccy]
        inverse = True
    else:
        raise ValueError(f"No configured fresh FX conversion pair for {ccy}/USD")

    details = _market_details_compatible(client, epic)
    snapshot = details.get("snapshot") or {}
    if str(snapshot.get("marketStatus") or "").upper() != "TRADEABLE":
        raise ValueError(f"FX conversion market {epic} is not TRADEABLE")
    bid = float(snapshot.get("bid") or 0)
    ask = float(snapshot.get("offer") or snapshot.get("ask") or 0)
    if bid <= 0 or ask <= 0:
        raise ValueError(f"FX conversion market {epic} has no valid bid/ask")
    ts = quote_time_utc(client, details)
    fresh, age = check_quote_freshness(ts, threshold_seconds)
    if not fresh:
        raise ValueError(f"FX conversion quote {epic} is not fresh (age={age:.0f}s)")
    mid = (bid + ask) / 2.0
    return 1.0 / mid if inverse else mid


def get_fx_conversion_rate(
    client: Any,
    from_currency: str,
    to_currency: str,
    threshold_seconds: int = 90,
) -> float:
    """Return a fresh conversion rate from `from_currency` into `to_currency`.

    Converts through USD using only known, fresh Capital.com FX pairs. If a reliable
    rate cannot be established, raises ValueError so risk checks can fail closed.
    """
    source = str(from_currency or "").upper()
    target = str(to_currency or "").upper()
    if not source or not target:
        raise ValueError("Source and target currencies are required for FX conversion")
    if source == target:
        return 1.0
    source_usd = _mid_quote_usd(client, source, threshold_seconds)
    target_usd = _mid_quote_usd(client, target, threshold_seconds)
    rate = source_usd / target_usd
    if not math.isfinite(rate) or rate <= 0:
        raise ValueError(f"Invalid FX conversion rate {source}->{target}")
    return rate


def build_position_risk_metadata(
    client: Any,
    ledger_entries: list[dict[str, Any]],
    account_currency: str,
    threshold_seconds: int = 90,
) -> dict[str, dict[str, Any]]:
    """Fetch fresh contract/FX metadata for each open ledger deal.

    A failed market or conversion lookup is recorded as `reliable=False`; callers must
    block any risk-increasing order until the valuation can be established.
    """
    metadata: dict[str, dict[str, Any]] = {}
    conversion_cache: dict[str, float] = {}
    for entry in ledger_entries:
        deal_id = str(entry.get("deal_id") or "")
        if not deal_id:
            continue
        market_status = "UNKNOWN"
        try:
            epic = str(entry.get("epic") or "")
            details = _market_details_compatible(client, epic)
            instrument = details.get("instrument") or {}
            snapshot = details.get("snapshot") or {}
            market_status = str(snapshot.get("marketStatus") or details.get("marketStatus") or "UNKNOWN").upper()
            if market_status == "CLOSED":
                metadata[deal_id] = {
                    "reliable": False,
                    "market_status": market_status,
                    "error": "Position market is confirmed CLOSED; excluded from capacity",
                }
                continue
            currency = str(instrument.get("currency") or "")
            if not currency:
                raise ValueError(f"Capital.com did not provide settlement currency for {epic}")
            if currency not in conversion_cache:
                conversion_cache[currency] = get_fx_conversion_rate(
                    client,
                    currency,
                    account_currency,
                    threshold_seconds,
                )
            metadata[deal_id] = {
                "reliable": True,
                "market_status": market_status,
                "currency": currency,
                "account_currency": account_currency,
                "fx_rate": conversion_cache[currency],
                "lot_size": float(instrument.get("lotSize") or 0),
                "scaling_factor": float(snapshot.get("scalingFactor") or 1),
            }
            if metadata[deal_id]["lot_size"] <= 0:
                raise ValueError(f"Invalid lotSize for {epic}")
        except Exception as exc:
            log.warning("Cannot value risk for deal %s: %s", deal_id, exc)
            metadata[deal_id] = {
                "reliable": False,
                "market_status": market_status,
                "error": str(exc)[:240],
            }
    return metadata

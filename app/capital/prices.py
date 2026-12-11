"""Capital.com historical candle prices with closed-candle enforcement and caching."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from config.timeframes import TIMEFRAME_CACHE_TTL_SECONDS

from .client import CapitalClient

logger = logging.getLogger(__name__)

_CAPITAL_MAX_CANDLES = 1000
_DEFAULT_CACHE_TTL = 60.0

# Reverse lookup from Capital.com resolution to timeframe key for default cache TTLs
_RESOLUTION_TO_TTL: dict[str, float] = {
    "MINUTE": float(TIMEFRAME_CACHE_TTL_SECONDS.get("1m", 25)),
    "MINUTE_5": float(TIMEFRAME_CACHE_TTL_SECONDS.get("5m", 60)),
    "MINUTE_15": float(TIMEFRAME_CACHE_TTL_SECONDS.get("15m", 120)),
    "MINUTE_30": float(TIMEFRAME_CACHE_TTL_SECONDS.get("30m", 180)),
    "HOUR": float(TIMEFRAME_CACHE_TTL_SECONDS.get("1h", 300)),
    "HOUR_4": float(TIMEFRAME_CACHE_TTL_SECONDS.get("4h", 600)),
    "DAY": float(TIMEFRAME_CACHE_TTL_SECONDS.get("1d", 900)),
}

_cache_lock = threading.Lock()
_price_cache: dict[tuple[str, str], tuple[float, list[dict[str, Any]]]] = {}


def clear_price_cache() -> None:
    """Clear all cached candle series."""
    with _cache_lock:
        _price_cache.clear()


def _normalize_candle(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize a Capital.com candle dict while preserving bid/ask OHLC."""
    candle = dict(raw)
    if "snapshotTimeUTC" not in candle and "snapshotTime" in candle:
        candle["snapshotTimeUTC"] = candle["snapshotTime"]
    if "volume" not in candle:
        candle["volume"] = candle.get("lastTradedVolume", 0)
    return candle


def get_prices(
    client: CapitalClient,
    epic: str,
    resolution: str,
    max_candles: int = 300,
    from_dt: str | None = None,
    to_dt: str | None = None,
) -> list[dict[str, Any]]:
    """Fetch raw candles via GET /api/v1/prices/{epic}.

    Returns a list of candle dicts with snapshotTimeUTC, bid/ask OHLC, and volume.
    """
    client.ensure_session()
    capped = max(1, min(int(max_candles), _CAPITAL_MAX_CANDLES))
    params: dict[str, Any] = {
        "resolution": resolution,
        "max": capped,
    }
    if from_dt:
        params["from"] = from_dt
    if to_dt:
        params["to"] = to_dt

    resp = client.get(f"/api/v1/prices/{epic}", params=params)
    data = resp.json()
    raw_prices = data.get("prices", [])
    if not isinstance(raw_prices, list):
        return []
    return [_normalize_candle(c) for c in raw_prices]


def get_closed_candles(
    client: CapitalClient,
    epic: str,
    resolution: str,
    count: int = 300,
    cache_ttl: float | None = None,
) -> list[dict[str, Any]]:
    """Fetch only closed candles for (epic, resolution), excluding the forming candle.

    Uses an in-memory cache keyed by (epic, resolution) with configurable TTL.
    """
    ttl = (
        float(cache_ttl)
        if cache_ttl is not None
        else _RESOLUTION_TO_TTL.get(resolution, _DEFAULT_CACHE_TTL)
    )
    key = (epic, resolution)
    now = time.monotonic()

    if ttl > 0:
        with _cache_lock:
            cached = _price_cache.get(key)
            if cached is not None:
                cached_at, cached_candles = cached
                if (now - cached_at) < ttl and len(cached_candles) >= count:
                    return list(cached_candles[-count:])

    # Request count + 1 so excluding the last (forming) candle still yields `count` closed bars
    fetch_count = min(count + 1, _CAPITAL_MAX_CANDLES)
    candles = get_prices(client, epic, resolution, max_candles=fetch_count)

    # Causality rule: exclude the latest forming candle
    closed = candles[:-1] if len(candles) > 1 else []
    result = closed[-count:] if count > 0 else []

    if ttl > 0 and result:
        with _cache_lock:
            _price_cache[key] = (time.monotonic(), list(result))

    return result

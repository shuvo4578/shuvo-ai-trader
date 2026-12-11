"""Seven-timeframe definitions and Capital.com resolution mapping."""

from __future__ import annotations

TIMEFRAMES: tuple[str, ...] = ("1m", "5m", "15m", "30m", "1h", "4h", "1d")

TIMEFRAME_TO_CAPITAL_RESOLUTION: dict[str, str] = {
    "1m": "MINUTE",
    "5m": "MINUTE_5",
    "15m": "MINUTE_15",
    "30m": "MINUTE_30",
    "1h": "HOUR",
    "4h": "HOUR_4",
    "1d": "DAY",
}

TIMEFRAME_SECONDS: dict[str, int] = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
}

# Cache TTL per timeframe before checking for newly closed candles
TIMEFRAME_CACHE_TTL_SECONDS: dict[str, int] = {
    "1m": 25,
    "5m": 60,
    "15m": 120,
    "30m": 180,
    "1h": 300,
    "4h": 600,
    "1d": 900,
}


def get_adjacent_timeframes(timeframe: str) -> tuple[str | None, list[str]]:
    """Return (smaller_timeframe, larger_timeframes) for multi-timeframe context."""
    idx = TIMEFRAMES.index(timeframe)
    smaller = TIMEFRAMES[idx - 1] if idx > 0 else None
    larger = list(TIMEFRAMES[idx + 1 :])
    return smaller, larger

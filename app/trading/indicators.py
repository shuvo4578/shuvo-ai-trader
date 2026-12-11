"""Causal technical indicator calculations using pandas and numpy."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd


def ema(series: pd.Series, period: int) -> pd.Series:
    """Exponential moving average."""
    if series.empty:
        return series.astype(float)
    return series.astype(float).ewm(span=period, adjust=False, min_periods=1).mean()


def sma(series: pd.Series, period: int) -> pd.Series:
    """Simple moving average."""
    if series.empty:
        return series.astype(float)
    return series.astype(float).rolling(window=period, min_periods=1).mean()


def wilder_rsi(series: pd.Series, period: int = 14) -> pd.Series:
    """Wilder's Relative Strength Index (alpha = 1 / period)."""
    s = series.astype(float)
    if len(s) < 2:
        return pd.Series(np.full(len(s), 50.0), index=s.index, dtype=float)

    delta = s.diff()
    gain = delta.clip(lower=0.0).fillna(0.0)
    loss = (-delta.clip(upper=0.0)).fillna(0.0)

    avg_gain = gain.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()

    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    # Where avg_loss == 0 and avg_gain > 0 -> 100; both 0 -> 50
    rsi = rsi.where(avg_loss != 0.0, np.where(avg_gain > 0.0, 100.0, 50.0))
    return rsi.fillna(50.0)


def atr(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    """Average True Range using Wilder smoothing."""
    h = high.astype(float)
    l = low.astype(float)
    c = close.astype(float)
    if h.empty:
        return pd.Series(dtype=float)

    prev_close = c.shift(1)
    tr1 = h - l
    tr2 = (h - prev_close).abs()
    tr3 = (l - prev_close).abs()
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / period, adjust=False, min_periods=1).mean()


def find_swing_highs(high: pd.Series, neighbors: int = 2) -> list[tuple[int, float]]:
    """Find local swing highs with `neighbors` lower candles on both sides."""
    vals = high.astype(float).to_numpy()
    n = len(vals)
    swings: list[tuple[int, float]] = []
    if n < (2 * neighbors + 1):
        return swings
    for i in range(neighbors, n - neighbors):
        center = vals[i]
        if not math.isfinite(center):
            continue
        left_ok = all(center > vals[i - k] for k in range(1, neighbors + 1))
        right_ok = all(center > vals[i + k] for k in range(1, neighbors + 1))
        if left_ok and right_ok:
            swings.append((i, float(center)))
    return swings


def find_swing_lows(low: pd.Series, neighbors: int = 2) -> list[tuple[int, float]]:
    """Find local swing lows with `neighbors` higher candles on both sides."""
    vals = low.astype(float).to_numpy()
    n = len(vals)
    swings: list[tuple[int, float]] = []
    if n < (2 * neighbors + 1):
        return swings
    for i in range(neighbors, n - neighbors):
        center = vals[i]
        if not math.isfinite(center):
            continue
        left_ok = all(center < vals[i - k] for k in range(1, neighbors + 1))
        right_ok = all(center < vals[i + k] for k in range(1, neighbors + 1))
        if left_ok and right_ok:
            swings.append((i, float(center)))
    return swings


def _cluster_levels(levels: list[float], tolerance: float) -> list[float]:
    if not levels:
        return []
    sorted_lvls = sorted(levels)
    clusters: list[list[float]] = [[sorted_lvls[0]]]
    for lvl in sorted_lvls[1:]:
        if abs(lvl - clusters[-1][-1]) <= tolerance:
            clusters[-1].append(lvl)
        else:
            clusters.append([lvl])
    # Rank by touch count descending, then return cluster mean
    clusters.sort(key=lambda c: len(c), reverse=True)
    return [float(sum(c) / len(c)) for c in clusters]


def find_support_resistance(
    close: pd.Series,
    high: pd.Series,
    low: pd.Series,
    atr_series: pd.Series,
) -> dict[str, list[float]]:
    """Cluster swing highs/lows within ATR-based distance into support and resistance."""
    if close.empty:
        return {"support": [], "resistance": []}

    current_price = float(close.iloc[-1])
    last_atr = float(atr_series.iloc[-1]) if not atr_series.empty else 0.0
    if not math.isfinite(last_atr) or last_atr <= 0:
        last_atr = max(abs(current_price) * 0.002, 1e-6)
    tolerance = last_atr * 0.6

    swing_h = [p for _, p in find_swing_highs(high, neighbors=2)]
    swing_l = [p for _, p in find_swing_lows(low, neighbors=2)]
    all_levels = swing_h + swing_l

    clustered = _cluster_levels(all_levels, tolerance=tolerance)
    support = sorted([lvl for lvl in clustered if lvl < current_price], reverse=True)[:5]
    resistance = sorted([lvl for lvl in clustered if lvl > current_price])[:5]

    return {
        "support": [round(x, 6) for x in support],
        "resistance": [round(x, 6) for x in resistance],
    }


def daily_pivot(high: float, low: float, close: float) -> dict[str, float]:
    """Classic floor-trader daily pivot points."""
    pp = (high + low + close) / 3.0
    r1 = (2.0 * pp) - low
    s1 = (2.0 * pp) - high
    r2 = pp + (high - low)
    s2 = pp - (high - low)
    return {
        "pp": round(pp, 6),
        "s1": round(s1, 6),
        "s2": round(s2, 6),
        "r1": round(r1, 6),
        "r2": round(r2, 6),
    }


def _extract_ohlc(candles: list[dict[str, Any]]) -> pd.DataFrame:
    rows: list[dict[str, float]] = []
    for c in candles:
        if not isinstance(c, dict):
            continue
        if "closePrice" in c and isinstance(c["closePrice"], dict):
            def _mid(field: str) -> float:
                obj = c.get(field) or {}
                b = obj.get("bid")
                a = obj.get("ask")
                if b is not None and a is not None:
                    return (float(b) + float(a)) / 2.0
                return float(b if b is not None else a)

            rows.append(
                {
                    "open": _mid("openPrice"),
                    "high": _mid("highPrice"),
                    "low": _mid("lowPrice"),
                    "close": _mid("closePrice"),
                    "volume": float(c.get("lastTradedVolume") or c.get("volume") or 0.0),
                }
            )
        else:
            o = c.get("open", c.get("bid_open"))
            h = c.get("high", c.get("bid_high"))
            l = c.get("low", c.get("bid_low"))
            cl = c.get("close", c.get("bid_close"))
            if None in (o, h, l, cl):
                continue
            rows.append(
                {
                    "open": float(o),
                    "high": float(h),
                    "low": float(l),
                    "close": float(cl),
                    "volume": float(c.get("volume") or c.get("lastTradedVolume") or 0.0),
                }
            )
    return pd.DataFrame(rows)


def compute_timeframe_summary(
    candles: list[dict[str, Any]],
    bid: float,
    ask: float,
    timeframe: str = "",
) -> dict[str, Any]:
    """Compute causal technical summary for one closed-candle timeframe."""
    df = _extract_ohlc(candles)
    if df.empty or len(df) < 5:
        return {
            "candles": len(df),
            "trend": "UNAVAILABLE",
            "rsi14": None,
            "atr14": None,
            "ema20": None,
            "ema50": None,
            "ema200": None,
            "swing_high": None,
            "swing_low": None,
            "support": [],
            "resistance": [],
        }

    close = df["close"]
    high = df["high"]
    low = df["low"]

    ema20_s = ema(close, 20)
    ema50_s = ema(close, 50)
    ema200_s = ema(close, 200)
    rsi_s = wilder_rsi(close, 14)
    atr_s = atr(high, low, close, 14)

    last_close = float(close.iloc[-1])
    e20 = float(ema20_s.iloc[-1])
    e50 = float(ema50_s.iloc[-1])
    e200 = float(ema200_s.iloc[-1])
    last_rsi = float(rsi_s.iloc[-1])
    last_atr = float(atr_s.iloc[-1])

    mid = (float(bid) + float(ask)) / 2.0 if (bid and ask) else last_close
    if mid > e20 > e50 and (len(df) < 200 or mid > e200):
        trend = "BULLISH"
    elif mid < e20 < e50 and (len(df) < 200 or mid < e200):
        trend = "BEARISH"
    elif mid > e50:
        trend = "MILD_BULLISH"
    elif mid < e50:
        trend = "MILD_BEARISH"
    else:
        trend = "RANGE"

    swings_h = find_swing_highs(high, neighbors=2)
    swings_l = find_swing_lows(low, neighbors=2)
    sr = find_support_resistance(close, high, low, atr_s)

    summary: dict[str, Any] = {
        "candles": len(df),
        "last_close": round(last_close, 6),
        "trend": trend,
        "ema20": round(e20, 6),
        "ema50": round(e50, 6),
        "ema200": round(e200, 6),
        "rsi14": round(last_rsi, 2),
        "atr14": round(last_atr, 6),
        "swing_high": round(swings_h[-1][1], 6) if swings_h else None,
        "swing_low": round(swings_l[-1][1], 6) if swings_l else None,
        "support": sr["support"][:3],
        "resistance": sr["resistance"][:3],
    }

    if timeframe == "1d" or len(df) >= 20:
        summary["sma20"] = round(float(sma(close, 20).iloc[-1]), 6)
    if timeframe == "1d" and len(df) >= 2:
        summary["daily_pivot"] = daily_pivot(
            float(high.iloc[-1]),
            float(low.iloc[-1]),
            float(close.iloc[-1]),
        )

    return summary

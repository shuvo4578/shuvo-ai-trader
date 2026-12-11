"""Compact multi-timeframe market summary builder for the AI experts."""

from __future__ import annotations

from typing import Any

from app.trading.indicators import compute_timeframe_summary
from config.timeframes import TIMEFRAMES


def build_instrument_summary(
    instrument: str,
    candles_by_tf: dict[str, list[dict[str, Any]]],
    bid: float,
    ask: float,
    news_bias: dict[str, Any] | str | None = None,
) -> dict[str, Any]:
    """Build a compact 7-timeframe summary for one canonical instrument."""
    spread = round(max(0.0, float(ask) - float(bid)), 6) if (bid and ask) else 0.0
    tf_summaries: dict[str, dict[str, Any]] = {}

    for tf in TIMEFRAMES:
        candles = candles_by_tf.get(tf) or []
        tf_summaries[tf] = compute_timeframe_summary(
            candles=candles,
            bid=float(bid),
            ask=float(ask),
            timeframe=tf,
        )

    if isinstance(news_bias, dict):
        bias_payload: dict[str, Any] = {
            "bias": news_bias.get("bias", "NEUTRAL"),
            "reason": str(news_bias.get("reason", ""))[:180],
        }
    else:
        bias_payload = {
            "bias": str(news_bias or "NEUTRAL"),
            "reason": "",
        }

    return {
        "instrument": instrument,
        "bid": float(bid),
        "ask": float(ask),
        "spread": spread,
        "news": bias_payload,
        "timeframes": tf_summaries,
    }


def build_all_summaries(
    eligible_instruments: list[str] | list[tuple[str, dict[str, Any], str]],
    candles_cache: dict[str, dict[str, list[dict[str, Any]]]],
    quotes: dict[str, dict[str, float]],
    news_biases: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Build compact summaries for all eligible instruments keyed by canonical name."""
    summaries: dict[str, dict[str, Any]] = {}

    for item in eligible_instruments:
        if isinstance(item, tuple):
            if len(item) >= 3:
                instrument, details, skip_reason = item[0], item[1], item[2]
                if skip_reason:
                    continue
            elif len(item) == 2:
                instrument, details = item
            else:
                instrument, details = str(item[0]), {}
        else:
            instrument = item
            details = {}
        details = details if isinstance(details, dict) else {}

        quote = quotes.get(instrument, {})
        bid = float(quote.get("bid") or details.get("snapshot", {}).get("bid") or 0.0)
        ask = float(
            quote.get("ask")
            or details.get("snapshot", {}).get("offer")
            or details.get("snapshot", {}).get("ask")
            or 0.0
        )
        candles_by_tf = candles_cache.get(instrument, {})
        news_bias = news_biases.get(instrument, {"bias": "NEUTRAL", "reason": ""})

        summaries[instrument] = build_instrument_summary(
            instrument=instrument,
            candles_by_tf=candles_by_tf,
            bid=bid,
            ask=ask,
            news_bias=news_bias,
        )

    return summaries

"""Prompt builders for News, Entry, Risk Officer, Trade Council, and Management Experts."""

from __future__ import annotations

import json
from typing import Any

from app.agents.profiles import (
    ENTRY_EXPERT_PROFILE,
    MANAGEMENT_EXPERT_PROFILE,
    NEWS_EXPERT_PROFILE,
    RISK_OFFICER_PROFILE,
    TRADE_COUNCIL_PROTOCOL,
)
from config.instruments import WATCHLIST, resolve_canonical_instrument

_MTF_TOP_DOWN_ORDER = ("1d", "4h", "1h", "30m", "15m", "5m", "1m")


def _truncate(text: str, max_len: int = 300) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 3] + "..."


def format_summary_for_context(summaries: dict[str, Any]) -> str:
    """Format all 24x7 (168) instrument x timeframe summaries in Top-Down MTF order.

    All indicator values are supplied strictly as neutral market measurements,
    never as strategy prescriptions.
    """
    lines: list[str] = []
    for instrument in WATCHLIST:
        inst_data = summaries.get(instrument)
        if not inst_data or not isinstance(inst_data, dict):
            continue

        bid = inst_data.get("bid", "?")
        ask = inst_data.get("ask", "?")
        spread = inst_data.get("spread", "?")
        lines.append(f"\n=== {instrument} === Bid: {bid} | Ask: {ask} | Spread: {spread}")

        timeframes = inst_data.get("timeframes", {})
        if not isinstance(timeframes, dict):
            continue

        for tf in _MTF_TOP_DOWN_ORDER:
            tf_data = timeframes.get(tf)
            if not tf_data or not isinstance(tf_data, dict):
                continue

            last_close = tf_data.get("last_close", "?")
            atr = tf_data.get("atr14", "?")
            candle_count = tf_data.get("candles", "?")
            trend = tf_data.get("trend", "?")
            ema20 = tf_data.get("ema20", "?")
            ema50 = tf_data.get("ema50", "?")
            ema200 = tf_data.get("ema200", "?")
            rsi = tf_data.get("rsi14", "?")

            line = (
                f"  [{tf}] Close: {last_close} | Structure: {trend} | "
                f"Range/ATR: {atr} | Ref(EMA20/50/200={ema20}/{ema50}/{ema200}, RSI={rsi}) | "
                f"ClosedCandles: {candle_count}"
            )
            supports = tf_data.get("support")
            resistances = tf_data.get("resistance")
            if supports:
                line += f" | Support: {supports}"
            if resistances:
                line += f" | Resistance: {resistances}"
            if tf_data.get("swing_high") is not None:
                line += f" | SwingH: {tf_data.get('swing_high')}"
            if tf_data.get("swing_low") is not None:
                line += f" | SwingL: {tf_data.get('swing_low')}"
            if tf_data.get("sma20") and tf == "1d":
                line += f" | DailySMA20: {tf_data.get('sma20')}"
            lines.append(line)

    return "\n".join(lines) if lines else "No instrument summaries available."


def _format_costs_for_context(costs: dict[str, Any]) -> str:
    if not costs:
        return "No broker cost data available."
    lines: list[str] = []
    for inst, cost_data in sorted(costs.items()):
        if not isinstance(cost_data, dict):
            continue
        lines.append(
            f"  {inst}: spread={cost_data.get('spread', '?')} "
            f"minSize={cost_data.get('min_deal_size', '?')} maxSize={cost_data.get('max_deal_size', '?')} "
            f"sizeIncr={cost_data.get('size_increment', '?')} minStop={cost_data.get('min_stop_distance', '?')} "
            f"minLimit={cost_data.get('min_limit_distance', '?')} "
            f"overnightLong={cost_data.get('overnight_long', '?')} overnightShort={cost_data.get('overnight_short', '?')}"
        )
    return "\n".join(lines) if lines else "No cost data."


def _format_news_biases(biases: dict[str, Any]) -> str:
    if not biases:
        return "No news biases available."
    lines: list[str] = []
    for inst in WATCHLIST:
        bias_data = biases.get(inst)
        if not isinstance(bias_data, dict):
            continue
        bias = bias_data.get("bias", "NEUTRAL")
        reason = _truncate(str(bias_data.get("reason") or ""), 140)
        lines.append(f"  {inst}: {bias} — {reason}")
    return "\n".join(lines) if lines else "No news biases."


def _format_hard_limits(hard_limits: dict[str, Any], usage: dict[str, Any]) -> str:
    max_trades = hard_limits.get("max_concurrent_trades", "?")
    max_risk = hard_limits.get("max_risk_percent", "?")
    open_count = usage.get("open_trade_count", usage.get("open_count", "?"))
    total_risk = usage.get("total_risk_percent", usage.get("total_risk_pct", "?"))
    remaining_slots = usage.get("remaining_slots", "?")
    remaining_risk = usage.get("remaining_risk_percent", usage.get("remaining_risk_pct", "?"))
    balance = usage.get("balance", usage.get("account_balance", "?"))
    equity = usage.get("equity", balance)
    currency = usage.get("currency", "USD")
    return (
        f"MAX_CONCURRENT_TRADES: {max_trades} (used: {open_count}, remaining: {remaining_slots})\n"
        f"MAX_RISK_PERCENT: {max_risk}% (used: {total_risk}%, remaining: {remaining_risk}%)\n"
        f"Account balance: {balance} {currency} | Equity: {equity} {currency}"
    )


def _format_pair_news_sources(pair_details: dict[str, Any]) -> str:
    """Compact per-instrument view of the same collected sources, titles only."""
    lines: list[str] = []
    for instrument in WATCHLIST:
        item = pair_details.get(instrument)
        if not isinstance(item, dict):
            continue
        calendar_titles = [
            str(e.get("title") or "")[:70]
            for e in (item.get("calendar_events") or [])[:3]
            if isinstance(e, dict)
        ]
        headline_titles = [
            str(h.get("title") or "")[:70]
            for h in (item.get("headlines") or [])[:3]
            if isinstance(h, dict)
        ]
        lines.append(
            f"  {instrument}: calendar={calendar_titles or 'none'} | headlines={headline_titles or 'none'}"
        )
    return "\n".join(lines) if lines else "No pair-specific sources matched."


def build_news_prompt(
    instruments: list[str],
    news_data: dict[str, Any],
    pair_details: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    calendar = news_data.get("calendar") or []
    yields_data = news_data.get("yields") or {}
    headlines = news_data.get("headlines") or []
    provider_status = news_data.get("provider_status") or {}

    calendar_text = json.dumps(calendar[:50], indent=None, default=str) if calendar else "No economic calendar data."
    yields_text = json.dumps(yields_data, indent=None, default=str) if yields_data else "No Treasury yields data."
    headlines_text = json.dumps(headlines[:30], indent=None, default=str) if headlines else "No headline data."
    status_text = json.dumps(provider_status, indent=None, default=str)
    pair_text = _format_pair_news_sources(pair_details or {})

    user_content = (
        f"Analyze the following macro/news data for these instruments: {', '.join(instruments)}\n\n"
        f"--- PROVIDER STATUS ---\n{status_text}\n\n"
        f"--- ECONOMIC CALENDAR (Forex Factory) ---\n{calendar_text}\n\n"
        f"--- US TREASURY YIELDS (FRED) ---\n{yields_text}\n\n"
        f"--- MARKET HEADLINES ---\n{headlines_text}\n\n"
        f"--- MATCHED SOURCES PER INSTRUMENT (title-only index of the same data) ---\n{pair_text}\n\n"
        f"Return a JSON object with EXACTLY this structure for each instrument (reason and details MUST be in simple Bangla):\n"
        f'{{"EURUSD": {{"bias": "NEUTRAL", "reason": "এক বাক্যে মূল কারণ।", '
        f'"details": "২-৩ বাক্যে কোন ক্যালেন্ডার ইভেন্ট/হেডলাইন প্রাসঙ্গিক এবং কেন—শুধু উপরের দেওয়া তথ্য থেকে।"}}, ...}}\n'
        f"Cover ALL instruments: {', '.join(instruments)}\n"
        f"Use NEUTRAL when evidence is thin, unavailable, or mixed. Distinguish scheduled events from published data. "
        f"When no matching source exists for an instrument, state plainly that no direct news was found; never invent catalysts."
    )
    return [
        {"role": "system", "content": NEWS_EXPERT_PROFILE},
        {"role": "user", "content": user_content},
    ]


def _candle_price(candle: dict[str, Any], field: str) -> Any:
    value = candle.get(field)
    if isinstance(value, dict):
        bid = value.get("bid")
        ask = value.get("ask")
        if bid is not None and ask is not None:
            try:
                return round((float(bid) + float(ask)) / 2.0, 6)
            except (TypeError, ValueError):
                return bid
        return bid if bid is not None else ask
    return value


def format_raw_candles_for_context(
    raw_candles: dict[str, dict[str, list[dict[str, Any]]]],
    count: int = 60,
) -> str:
    """Render the mandatory raw OHLC review data as compact, token-efficient lines."""
    blocks: list[str] = []
    for instrument, per_tf in raw_candles.items():
        lines = [f"=== {instrument} ==="]
        for timeframe in _MTF_TOP_DOWN_ORDER:
            series = (per_tf or {}).get(timeframe) or []
            series = series[-count:]
            if not series:
                lines.append(f"[{timeframe}] NO CLOSED CANDLES SUPPLIED")
                continue
            lines.append(f"[{timeframe}] {len(series)} closed candles, oldest to newest (time O H L C):")
            for candle in series:
                if not isinstance(candle, dict):
                    continue
                ts = str(candle.get("snapshotTimeUTC") or candle.get("snapshotTime") or "")[:16]
                lines.append(
                    f"{ts} {_candle_price(candle, 'openPrice')} {_candle_price(candle, 'highPrice')} "
                    f"{_candle_price(candle, 'lowPrice')} {_candle_price(candle, 'closePrice')}"
                )
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) if blocks else "No raw candles available for the selected instruments."


def _format_pair_news_details(news_details: dict[str, Any], instruments: list[str]) -> str:
    blocks: list[str] = []
    for instrument in instruments:
        details = news_details.get(instrument)
        if not isinstance(details, dict):
            blocks.append(f"{instrument}: কোনো pair-specific news details নেই; অনুমান করবে না।")
            continue
        blocks.append(f"{instrument}: {json.dumps(details, ensure_ascii=False, default=str)}")
    return "\n".join(blocks) if blocks else "No pair-specific news details available."


def build_entry_prompt(
    summaries: dict[str, Any],
    hard_limits: dict[str, Any],
    usage: dict[str, Any],
    costs: dict[str, Any],
    news_biases: dict[str, Any],
    proposal_mode: bool = False,
    news_details: dict[str, Any] | None = None,
    selected_instruments: list[str] | None = None,
    raw_candles: dict[str, dict[str, list[dict[str, Any]]]] | None = None,
) -> list[dict[str, Any]]:
    summary_text = format_summary_for_context(summaries)
    limits_text = _format_hard_limits(hard_limits, usage)
    costs_text = _format_costs_for_context(costs)
    biases_text = _format_news_biases(news_biases)
    eligible = [inst for inst in WATCHLIST if inst in summaries]
    details_text = _format_pair_news_details(news_details or {}, eligible)

    if selected_instruments is None:
        user_content = (
            f"=== ALL ELIGIBLE PAIR NEWS DETAILS ===\n{details_text}\n\n"
            f"=== NEWS BIAS ===\n{biases_text}\n\n"
            f"=== ALL ELIGIBLE PAIRS: PYTHON 7-TF SUMMARY ===\n{summary_text}\n\n"
            f"=== ELIGIBLE INSTRUMENTS ({len(eligible)}) ===\n{', '.join(eligible)}\n\n"
            f"Select which eligible pairs deserve deeper analysis by considering BOTH their complete Python summaries and pair-specific news details. "
            f"Choose a focused list that can be fully researched in this cycle instead of selecting every pair by default. "
            f"Do not make trade proposals or final trade decisions in this selection stage. "
            f"Call select_instruments exactly once with the selected canonical symbols and a Bangla reason. "
            f"You may select none. Do not invent news; a no-relevant-news status is explicit information."
        )
    else:
        raw_text = format_raw_candles_for_context(raw_candles or {}, count=60)
        user_content = (
            f"=== HARD LIMITS & CURRENT USAGE ===\n{limits_text}\n\n"
            f"=== BROKER COSTS ===\n{costs_text}\n\n"
            f"=== NEWS BIASES ===\n{biases_text}\n\n"
            f"=== SELECTED PAIR NEWS DETAILS ===\n{_format_pair_news_details(news_details or {}, selected_instruments)}\n\n"
            f"=== SELECTED PAIRS AND THEIR FULL RAW OHLC (60 closed candles for EACH of 7 timeframes) ===\n{raw_text}\n\n"
            f"You must inspect the supplied raw open/high/low/close candles across all seven timeframes for every selected pair; do not rely only on indicators. "
            f"For EACH selected pair, first call submit_entry_analysis with recommendation BUY, SELL, or WAIT and a detailed Bangla technical report grounded in these raw candles. "
            f"Only after that tool call may you submit a proposal for that same instrument. If no valid setup, call skip after submitting analysis. "
            f"Do not decide on instruments outside this selected list: {', '.join(selected_instruments)}. "
            f"For BUY/SELL proposals use {('propose_setup' if proposal_mode else 'open_position')} and clear Bangla reasons. "
            f"Neutral news alone is NEVER sufficient reason to skip."
        )
    return [
        {"role": "system", "content": ENTRY_EXPERT_PROFILE},
        {"role": "user", "content": user_content},
    ]


def build_risk_officer_prompt(
    proposals: list[dict[str, Any]],
    positions: list[dict[str, Any]],
    hard_limits: dict[str, Any],
    usage: dict[str, Any],
    costs: dict[str, Any],
    news_biases: dict[str, Any],
) -> list[dict[str, Any]]:
    limits_text = _format_hard_limits(hard_limits, usage)
    costs_text = _format_costs_for_context(costs)
    biases_text = _format_news_biases(news_biases)
    proposals_text = json.dumps(proposals, default=str) if proposals else "No trade setups proposed this cycle."
    positions_text = _format_positions_for_context(positions)

    user_content = (
        f"=== PROPOSED ENTRY SETUPS ({len(proposals)}) ===\n{proposals_text}\n\n"
        f"=== CURRENT OPEN POSITIONS ===\n{positions_text}\n\n"
        f"=== HARD LIMITS & CURRENT USAGE ===\n{limits_text}\n\n"
        f"=== BROKER COSTS ===\n{costs_text}\n\n"
        f"=== NEWS BIASES ===\n{biases_text}\n\n"
        f"Instructions:\n"
        f"- Use `get_portfolio_exposure` and `audit_setup_risk` to verify currency correlation overlap, spread/swap drag, and remaining capacity.\n"
        f"- For each proposed setup call `approve_setup` or `veto_setup` with a clear Bangla reason.\n"
        f"- If no setups were proposed, summarize overall portfolio risk readiness concisely in Bangla."
    )
    return [
        {"role": "system", "content": RISK_OFFICER_PROFILE},
        {"role": "user", "content": user_content},
    ]


def build_trade_council_prompt(
    proposals: list[dict[str, Any]],
    skipped_samples: list[dict[str, Any]],
    news_biases: dict[str, Any],
    risk_reviews: list[dict[str, Any]],
    hard_limits: dict[str, Any],
    usage: dict[str, Any],
    entry_analyses: list[dict[str, Any]] | None = None,
    news_details: dict[str, Any] | None = None,
    selected_instruments: list[str] | None = None,
) -> list[dict[str, Any]]:
    limits_text = _format_hard_limits(hard_limits, usage)
    biases_text = _format_news_biases(news_biases)
    proposals_text = json.dumps(proposals, default=str) if proposals else "[]"
    skipped_text = json.dumps(skipped_samples[:10], default=str) if skipped_samples else "[]"
    risk_text = json.dumps(risk_reviews, default=str) if risk_reviews else "[]"
    analyses_text = json.dumps(entry_analyses, ensure_ascii=False, default=str) if entry_analyses else "[]"

    selected = selected_instruments or [str(a.get("instrument") or "") for a in (entry_analyses or []) if a.get("instrument")]
    details_for_selected = {
        inst: (news_details or {}).get(inst, {})
        for inst in selected
    }
    selected_details_text = (
        json.dumps(details_for_selected, ensure_ascii=False, default=str)
        if details_for_selected
        else "No selected-pair news details supplied."
    )

    user_content = (
        f"=== HARD LIMITS & USAGE ===\n{limits_text}\n\n"
        f"=== NEWS EXPERT REPORT (all eligible pairs) ===\n{biases_text}\n\n"
        f"=== NEWS DETAILS FOR ENTRY-SELECTED PAIRS ===\n{selected_details_text}\n\n"
        f"=== ENTRY EXPERT RAW-CANDLE ANALYSIS REPORTS (selected pairs) ===\n{analyses_text}\n\n"
        f"=== ENTRY EXPERT PROPOSED SETUPS ===\n{proposals_text}\n\n"
        f"=== ENTRY EXPERT KEY SKIP REASONS ===\n{skipped_text}\n\n"
        f"=== RISK & PORTFOLIO OFFICER AUDIT ===\n{risk_text}\n\n"
        f"Convene the Trade Council meeting for this scan cycle.\n"
        f"For entry-selected pairs, weigh the News details and the Entry raw-candle analysis together; "
        f"do not treat a missing news item as positive evidence, and never veto solely because news is NEUTRAL.\n"
        f"Return strict JSON matching the Council Protocol:\n"
        f"{{\n"
        f'  "market_outlook": "<2-sentence Bangla summary of overall market conditions>",\n'
        f'  "debate_transcript": [\n'
        f'    {{"agent": "news_expert", "stance": "MACRO", "statement": "<1 concise Bangla line>"}},\n'
        f'    {{"agent": "entry_expert", "stance": "TECHNICAL", "statement": "<1 concise Bangla line>"}},\n'
        f'    {{"agent": "risk_officer", "stance": "RISK", "statement": "<1 concise Bangla line>"}},\n'
        f'    {{"agent": "trade_council", "stance": "VERDICT", "statement": "<1 concise Bangla synthesis line>"}}\n'
        f"  ],\n"
        f'  "verdicts": [\n'
        f'    {{"instrument": "EURUSD", "decision": "APPROVE", "reason": "<Bangla reason>", "votes": {{"news": "APPROVE", "entry": "APPROVE", "risk": "APPROVE"}}}}\n'
        f"  ]\n"
        f"}}"
    )
    return [
        {"role": "system", "content": TRADE_COUNCIL_PROTOCOL},
        {"role": "user", "content": user_content},
    ]


def _format_positions_for_context(positions: list[dict[str, Any]]) -> str:
    if not positions:
        return "No open positions."
    lines: list[str] = []
    for pos in positions:
        deal_id = pos.get("deal_id", "?")
        raw_symbol = pos.get("instrument") or pos.get("epic") or "?"
        epic = resolve_canonical_instrument(str(raw_symbol))
        direction = pos.get("direction", "?")
        size = pos.get("size", "?")
        entry_level = (
            pos["entry_price"]
            if pos.get("entry_price") is not None
            else (
                pos["entry_level"]
                if pos.get("entry_level") is not None
                else pos.get("level", "?")
            )
        )
        current_sl = (
            pos["stop_level"]
            if pos.get("stop_level") is not None
            else (pos["stopLevel"] if pos.get("stopLevel") is not None else pos.get("stop_loss", "?"))
        )
        current_tp = (
            pos["limit_level"]
            if pos.get("limit_level") is not None
            else (pos["limitLevel"] if pos.get("limitLevel") is not None else pos.get("take_profit", "?"))
        )
        if pos.get("pnl") is not None:
            pnl: Any = pos["pnl"]
        elif pos.get("profitLoss") is not None:
            pnl = pos["profitLoss"]
        elif pos.get("unrealized_pnl") is not None:
            pnl = pos["unrealized_pnl"]
        else:
            pnl = "?"
        timeframe = pos.get("timeframe", "?")

        lines.append(
            f"  Deal: {deal_id} | {epic} {direction} {size} @ {entry_level} | "
            f"SL: {current_sl} TP: {current_tp} | P&L: {pnl} | TF: {timeframe}"
        )
    return "\n".join(lines)


def _format_meeting_context(positions: list[dict[str, Any]]) -> str:
    """Render the opening decision record of each trade for the Management Expert."""
    if not positions:
        return "No open positions."
    blocks: list[str] = []
    for pos in positions:
        deal_id = str(pos.get("deal_id") or pos.get("dealId") or "?")
        raw_symbol = pos.get("instrument") or pos.get("epic") or "?"
        instrument = resolve_canonical_instrument(str(raw_symbol))
        context = pos.get("meeting_context")
        if isinstance(context, str):
            try:
                context = json.loads(context)
            except (json.JSONDecodeError, TypeError):
                context = {}
        context = context if isinstance(context, dict) else {}

        lines = [f"--- Deal {deal_id} | {instrument} ---"]
        if not context:
            reason = str(pos.get("reason") or "").strip()
            lines.append(
                "Opening meeting record: none "
                f"(reason in ledger: {_truncate(reason, 200) if reason else 'not recorded'})."
            )
            blocks.append("\n".join(lines))
            continue

        if context.get("type") == "scale_in":
            lines.append(
                f"Opened as scale-in of {context.get('scale_in_of', '?')}: "
                f"{_truncate(str(context.get('scale_in_reason') or ''), 200)}"
            )
            context = context.get("original_meeting") if isinstance(context.get("original_meeting"), dict) else {}
        elif context.get("type") == "reversal":
            lines.append(
                f"Opened as reversal of {context.get('reversed_from_deal_id', '?')}: "
                f"{_truncate(str(context.get('reversal_reason') or ''), 200)}"
            )
            context = context.get("original_meeting") if isinstance(context.get("original_meeting"), dict) else {}

        cycle_id = context.get("cycle_id") or pos.get("cycle_id") or "?"
        lines.append(f"Opening cycle: {cycle_id} | opened_by: {context.get('opened_by', '?')}")

        proposal = context.get("entry_proposal") if isinstance(context.get("entry_proposal"), dict) else {}
        if proposal:
            lines.append(
                f"Entry thesis: {proposal.get('direction', '?')} {proposal.get('timeframe', '?')} "
                f"@ {proposal.get('entry', '?')} | SL: {proposal.get('stop_loss', '?')} "
                f"| TP: {proposal.get('take_profit', '?')} | confidence: {proposal.get('confidence', '?')}"
            )
            reason = str(proposal.get("reason") or "").strip()
            if reason:
                lines.append(f"Entry reason: {_truncate(reason, 400)}")

        verdict = context.get("council_verdict") if isinstance(context.get("council_verdict"), dict) else {}
        if verdict:
            votes = verdict.get("votes") if isinstance(verdict.get("votes"), dict) else {}
            lines.append(
                f"Council decision: {verdict.get('decision', '?')} | votes: "
                f"news={votes.get('news', '?')}, entry={votes.get('entry', '?')}, risk={votes.get('risk', '?')}"
            )
            if verdict.get("reason"):
                lines.append(f"Council reason: {_truncate(str(verdict.get('reason')), 300)}")

        review = context.get("risk_review") if isinstance(context.get("risk_review"), dict) else {}
        if review:
            lines.append(
                f"Risk review: {review.get('decision', '?')} - "
                f"{_truncate(str(review.get('reason') or ''), 250)}"
            )

        bias = context.get("news_bias") if isinstance(context.get("news_bias"), dict) else {}
        if bias:
            lines.append(
                f"News bias at entry: {bias.get('bias', '?')} - "
                f"{_truncate(str(bias.get('reason') or ''), 200)}"
            )

        outlook = str(context.get("market_outlook") or "").strip()
        if outlook:
            lines.append(f"Market outlook at entry: {_truncate(outlook, 300)}")

        transcript = context.get("debate_transcript")
        if isinstance(transcript, list) and transcript:
            turns = []
            for item in transcript[:6]:
                if isinstance(item, dict):
                    turns.append(
                        f"{item.get('agent', '?')}: {_truncate(str(item.get('statement') or ''), 220)}"
                    )
            if turns:
                lines.append("Meeting transcript: " + " | ".join(turns))

        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def build_management_prompt(
    positions: list[dict[str, Any]],
    summaries: dict[str, Any],
    hard_limits: dict[str, Any],
    usage: dict[str, Any],
    costs: dict[str, Any],
    news_biases: dict[str, Any],
) -> list[dict[str, Any]]:
    positions_text = _format_positions_for_context(positions)
    limits_text = _format_hard_limits(hard_limits, usage)
    costs_text = _format_costs_for_context(costs)
    biases_text = _format_news_biases(news_biases)

    position_instruments: set[str] = set()
    for p in positions:
        raw = p.get("instrument") or p.get("epic")
        if raw:
            position_instruments.add(resolve_canonical_instrument(str(raw)))

    filtered_summaries = {k: v for k, v in summaries.items() if k in position_instruments}
    summary_text = format_summary_for_context(filtered_summaries) if filtered_summaries else "No summaries for open positions."

    meeting_text = _format_meeting_context(positions)

    user_content = (
        f"=== OPEN POSITIONS ({len(positions)}) ===\n{positions_text}\n\n"
        f"=== WHY EACH TRADE WAS OPENED (COUNCIL MEETING RECORD) ===\n{meeting_text}\n\n"
        f"=== HARD LIMITS & CURRENT USAGE ===\n{limits_text}\n\n"
        f"=== NEWS BIASES ===\n{biases_text}\n\n"
        f"=== BROKER COSTS ===\n{costs_text}\n\n"
        f"=== 7-TIMEFRAME SNAPSHOT (open position instruments) ===\n{summary_text}\n\n"
        f"Instructions:\n"
        f"- You hold full unrestricted management authority over these open trades.\n"
        f"- For EACH open position, first read its opening meeting record above and judge whether the original entry thesis is still valid with current price structure, news, risk, and costs.\n"
        f"- Keep or manage the trade when the thesis still holds. Close it when the thesis is invalidated or risk has materially worsened; you are not bound by the original council decision.\n"
        f"- For EACH open position above, call exactly ONE tool (`keep_position`, `modify_position`, `scale_in`, `scale_out`, `close_position`, `reverse_position`) with a specific Bangla reason.\n"
        f"- Call `get_candles_mtf` or `get_candles` whenever you want raw closed candles across timeframes.\n"
        f"- Neutral news alone cannot justify leaving a position unmanaged."
    )
    return [
        {"role": "system", "content": MANAGEMENT_EXPERT_PROFILE},
        {"role": "user", "content": user_content},
    ]

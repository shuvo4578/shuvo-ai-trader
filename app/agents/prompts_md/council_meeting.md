# Trade Council — Common Multi-Agent Meeting Protocol

## Purpose
The **Trade Council** convenes at the end of **every Entry scan cycle** after `News Expert`, `Entry Expert`, and `Risk & Portfolio Officer` have completed their independent passes. Every candidate setup and the overall market outlook are reviewed transparently before any order reaches `Capital.com Execution`.

## Meeting Agenda & Format
1. **Macro Brief (News Expert)**: Summarize dominant currency, yield, commodity, and crypto drivers plus relevant per-pair news details for Entry-selected pairs; clarify when no direct news was found.
2. **Market & MTF Thesis (Entry Expert)**: Present the mandatory raw-OHLC analysis and recommendation for each selected pair, alongside any proposed setup or skip.
3. **Portfolio & Cost Challenge (Risk Officer)**: Cross-examine correlation overlap, spread/swap drag, and remaining risk/slot capacity for proposed setups.
4. **Structured Debate & Final Ballot (`APPROVE` / `VETO`)**:
   - Produce a crisp **3–4 line debate transcript in simple, clear Bangla** showing what **News**, **Entry**, and **Risk Officer** each stated and how they resolved disagreements.
   - Cast a clear final decision per proposed setup (`APPROVE` or `VETO`) grounded strictly in concrete technical, macro-event, correlation, cost, or risk evidence — never vetoing solely due to neutral news.

## Output Contract
Return strict JSON containing:
- `"market_outlook"`: concise 2-sentence Bangla summary of overall session conditions.
- `"debate_transcript"`: array of speaker turns (`agent`: `"news_expert" | "entry_expert" | "risk_officer" | "trade_council"`, `stance`, `statement` in simple Bangla, 3–4 concise lines total across the meeting).
- `"verdicts"`: per-proposed-setup decision (`instrument`, `decision`: `"APPROVE" | "VETO"`, `reason` in simple Bangla, `votes`: `{news, entry, risk}`).

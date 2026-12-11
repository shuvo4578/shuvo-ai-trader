"""Persistent active-trade thesis and council memory store (memory.db).

Stores full decision context (entry thesis, news bias, risk audit, Trade Council
verdict/debate, and rolling management notes) keyed by broker deal_id so every
agent can inspect why active trades exist. Rows are automatically cleared when a
trade closes (manually, by Management Expert, or via broker SL/TP reconciliation).

Also maintains lightweight same-candle entry guards so the bot never takes two
separate entries on the same instrument and timeframe inside the same candle bar,
while allowing fresh setups on the very next candle without an arbitrary loss
cooldown timer.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from config.settings import DATA_DIR

DEFAULT_MEMORY_DB_PATH = DATA_DIR / "memory.db"

_TF_SECONDS: dict[str, int] = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS trade_memories (
    deal_id            TEXT PRIMARY KEY,
    epic               TEXT NOT NULL,
    instrument         TEXT NOT NULL,
    direction          TEXT NOT NULL,
    timeframe          TEXT NOT NULL,
    entry_candle_time  TEXT NOT NULL,
    entry_price        REAL,
    stop_level         REAL,
    limit_level        REAL,
    size               REAL,
    trade_risk_usd     REAL,
    entry_reason       TEXT,
    news_context       TEXT,
    risk_audit         TEXT,
    council_verdict    TEXT,
    council_debate     TEXT,
    management_notes   TEXT DEFAULT '[]',
    opened_at          TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_trade_memories_instrument ON trade_memories(instrument);

CREATE TABLE IF NOT EXISTS candle_entry_guards (
    epic           TEXT NOT NULL,
    timeframe      TEXT NOT NULL,
    candle_bucket  TEXT NOT NULL,
    deal_id        TEXT,
    created_at     TEXT NOT NULL,
    PRIMARY KEY (epic, timeframe, candle_bucket)
);

CREATE INDEX IF NOT EXISTS idx_candle_guards_created ON candle_entry_guards(created_at);
"""


def compute_candle_bucket(
    timeframe: str,
    now_utc: datetime | None = None,
) -> str:
    """Return deterministic UTC ISO bucket timestamp for the active bar of `timeframe`."""
    tf = str(timeframe or "15m").strip().lower()
    step = _TF_SECONDS.get(tf, 900)
    dt = now_utc or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    epoch = int(dt.timestamp())
    floored = epoch - (epoch % step)
    return datetime.fromtimestamp(floored, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class TradeMemoryStore:
    """Thread-safe SQLite store for active trade thesis memory and same-candle guards."""

    def __init__(self, db_path: Path | None = None) -> None:
        self._path = db_path or DEFAULT_MEMORY_DB_PATH
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _init_db(self) -> None:
        with self._connection() as conn:
            conn.executescript(_SCHEMA)

    @contextmanager
    def _connection(self):
        conn = sqlite3.connect(str(self._path), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _utcnow() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="milliseconds")

    @staticmethod
    def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d: dict[str, Any] = dict(row)
        raw_notes = d.get("management_notes")
        if raw_notes:
            try:
                d["management_notes"] = json.loads(raw_notes)
            except (json.JSONDecodeError, TypeError):
                d["management_notes"] = []
        else:
            d["management_notes"] = []
        return d

    # ----- Active trade memory lifecycle -----

    def upsert_trade(
        self,
        deal_id: str,
        epic: str,
        instrument: str,
        direction: str,
        timeframe: str,
        entry_candle_time: str = "",
        entry_price: float | None = None,
        stop_level: float | None = None,
        limit_level: float | None = None,
        size: float | None = None,
        trade_risk_usd: float | None = None,
        entry_reason: str = "",
        news_context: str = "",
        risk_audit: str = "",
        council_verdict: str = "",
        council_debate: str = "",
    ) -> None:
        if not deal_id:
            return
        now = self._utcnow()
        bucket = entry_candle_time or compute_candle_bucket(timeframe or "15m")
        with self._lock, self._connection() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO trade_memories
                   (deal_id, epic, instrument, direction, timeframe, entry_candle_time,
                    entry_price, stop_level, limit_level, size, trade_risk_usd,
                    entry_reason, news_context, risk_audit, council_verdict, council_debate,
                    management_notes, opened_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, ?)""",
                (
                    str(deal_id),
                    str(epic),
                    str(instrument),
                    str(direction).upper(),
                    str(timeframe),
                    bucket,
                    float(entry_price) if entry_price is not None else None,
                    float(stop_level) if stop_level is not None else None,
                    float(limit_level) if limit_level is not None else None,
                    float(size) if size is not None else None,
                    float(trade_risk_usd) if trade_risk_usd is not None else None,
                    str(entry_reason)[:1500],
                    str(news_context)[:800],
                    str(risk_audit)[:800],
                    str(council_verdict)[:800],
                    str(council_debate)[:1800],
                    now,
                    now,
                ),
            )

    def append_management_note(
        self,
        deal_id: str,
        action: str,
        reason: str,
        new_stop: float | None = None,
        new_limit: float | None = None,
    ) -> bool:
        if not deal_id:
            return False
        now = self._utcnow()
        with self._lock, self._connection() as conn:
            row = conn.execute(
                "SELECT management_notes, stop_level, limit_level FROM trade_memories WHERE deal_id = ?",
                (str(deal_id),),
            ).fetchone()
            if row is None:
                return False
            try:
                notes = json.loads(row["management_notes"] or "[]")
                if not isinstance(notes, list):
                    notes = []
            except (json.JSONDecodeError, TypeError):
                notes = []
            notes.append(
                {
                    "ts": now,
                    "action": str(action),
                    "reason": str(reason)[:500],
                }
            )
            notes = notes[-20:]
            sl = float(new_stop) if new_stop is not None else row["stop_level"]
            tp = float(new_limit) if new_limit is not None else row["limit_level"]
            conn.execute(
                """UPDATE trade_memories
                   SET management_notes = ?, stop_level = ?, limit_level = ?, updated_at = ?
                   WHERE deal_id = ?""",
                (json.dumps(notes), sl, tp, now, str(deal_id)),
            )
            return True

    def get_trade(self, deal_id: str) -> dict[str, Any] | None:
        with self._lock, self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM trade_memories WHERE deal_id = ?",
                (str(deal_id),),
            ).fetchone()
        return self._row_to_dict(row)

    def list_active_trades(self) -> list[dict[str, Any]]:
        with self._lock, self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM trade_memories ORDER BY opened_at ASC"
            ).fetchall()
        return [self._row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]

    def get_active_map(self) -> dict[str, dict[str, Any]]:
        return {str(item["deal_id"]): item for item in self.list_active_trades() if item.get("deal_id")}

    def delete_trade(self, deal_id: str) -> bool:
        """Auto-clear trade memory entry when a trade closes."""
        if not deal_id:
            return False
        with self._lock, self._connection() as conn:
            cur = conn.execute(
                "DELETE FROM trade_memories WHERE deal_id = ?",
                (str(deal_id),),
            )
            return cur.rowcount > 0

    def sync_with_open_deals(self, open_deal_ids: set[str] | list[str]) -> int:
        """Remove any memories whose deal_id is no longer active at the broker/ledger."""
        keep = {str(d) for d in open_deal_ids if d}
        with self._lock, self._connection() as conn:
            if not keep:
                cur = conn.execute("DELETE FROM trade_memories")
                return cur.rowcount
            placeholders = ",".join("?" for _ in keep)
            cur = conn.execute(
                f"DELETE FROM trade_memories WHERE deal_id NOT IN ({placeholders})",
                tuple(keep),
            )
            return cur.rowcount

    # ----- Same-candle duplicate guard -----

    def record_candle_entry(
        self,
        epic: str,
        timeframe: str,
        candle_bucket: str,
        deal_id: str = "",
    ) -> None:
        if not epic or not timeframe or not candle_bucket:
            return
        now = self._utcnow()
        cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="milliseconds")
        with self._lock, self._connection() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO candle_entry_guards
                   (epic, timeframe, candle_bucket, deal_id, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (str(epic).upper(), str(timeframe).lower(), str(candle_bucket), str(deal_id), now),
            )
            conn.execute("DELETE FROM candle_entry_guards WHERE created_at < ?", (cutoff,))

    def has_traded_candle(self, epic: str, timeframe: str, candle_bucket: str) -> bool:
        if not epic or not timeframe or not candle_bucket:
            return False
        with self._lock, self._connection() as conn:
            row = conn.execute(
                """SELECT 1 FROM candle_entry_guards
                   WHERE epic = ? AND timeframe = ? AND candle_bucket = ? LIMIT 1""",
                (str(epic).upper(), str(timeframe).lower(), str(candle_bucket)),
            ).fetchone()
        return row is not None

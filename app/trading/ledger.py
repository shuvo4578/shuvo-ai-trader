"""Persistent bot position ledger using SQLite."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config.settings import DATA_DIR

DEFAULT_DB_PATH = DATA_DIR / "ledger.db"


def _as_float(value: Any) -> float | None:
    """Convert a broker value to float, returning None when it is missing or invalid."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS positions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    deal_id         TEXT UNIQUE NOT NULL,
    deal_reference  TEXT NOT NULL,
    epic            TEXT NOT NULL,
    direction       TEXT NOT NULL,
    size            REAL NOT NULL,
    entry_price     REAL NOT NULL,
    stop_level      REAL,
    limit_level     REAL,
    timeframe       TEXT,
    parent_deal_id  TEXT,
    reason          TEXT,
    confidence      REAL,
    cycle_id        TEXT,
    meeting_context TEXT,
    status          TEXT NOT NULL DEFAULT 'OPEN',
    close_price     REAL,
    profit          REAL,
    close_reason    TEXT,
    opened_at       TEXT NOT NULL,
    closed_at       TEXT,
    modifications   TEXT DEFAULT '[]'
);

CREATE INDEX IF NOT EXISTS idx_positions_status ON positions(status);
CREATE INDEX IF NOT EXISTS idx_positions_epic ON positions(epic);
CREATE INDEX IF NOT EXISTS idx_positions_deal_id ON positions(deal_id);
"""


class BotLedger:
    """Thread-safe persistent bot position ledger."""

    def __init__(self, db_path: Path | None = None) -> None:
        self._path = db_path or DEFAULT_DB_PATH
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _init_db(self) -> None:
        with self._connection() as conn:
            conn.executescript(_SCHEMA)
            # Migrate older databases that predate newer entry-metadata columns.
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(positions)")}
            for column in ("parent_deal_id", "cycle_id", "meeting_context"):
                if column not in cols:
                    conn.execute(f"ALTER TABLE positions ADD COLUMN {column} TEXT")
            conn.commit()

    @contextmanager
    def _connection(self):
        """Yield a connection, commit successful work, and always close it."""
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._path), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @staticmethod
    def _utcnow() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="milliseconds")

    @staticmethod
    def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d: dict[str, Any] = dict(row)
        if d.get("modifications"):
            try:
                d["modifications"] = json.loads(d["modifications"])
            except (json.JSONDecodeError, TypeError):
                d["modifications"] = []
        if d.get("meeting_context"):
            try:
                d["meeting_context"] = json.loads(d["meeting_context"])
            except (json.JSONDecodeError, TypeError):
                d["meeting_context"] = {}
        return d

    # ----- Write operations -----

    def record_open(
        self,
        deal_id: str,
        deal_reference: str,
        epic: str,
        direction: str,
        size: float,
        entry_price: float,
        stop_level: float | None = None,
        limit_level: float | None = None,
        timeframe: str = "",
        reason: str = "",
        confidence: float | None = None,
        parent_deal_id: str | None = None,
        opened_at: str | None = None,
        cycle_id: str | None = None,
        meeting_context: dict[str, Any] | None = None,
    ) -> None:
        """Record a position, including the opening cycle's decision context."""
        with self._lock, self._connection() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO positions
                   (deal_id, deal_reference, epic, direction, size, entry_price,
                    stop_level, limit_level, timeframe, parent_deal_id, reason,
                    confidence, cycle_id, meeting_context, status, opened_at, modifications)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, '[]')""",
                (
                    str(deal_id),
                    str(deal_reference),
                    str(epic),
                    str(direction).upper(),
                    float(size),
                    float(entry_price),
                    float(stop_level) if stop_level is not None else None,
                    float(limit_level) if limit_level is not None else None,
                    str(timeframe),
                    str(parent_deal_id) if parent_deal_id else None,
                    str(reason)[:500],
                    float(confidence) if confidence is not None else None,
                    str(cycle_id) if cycle_id else None,
                    json.dumps(meeting_context, ensure_ascii=False, default=str) if meeting_context else None,
                    str(opened_at) if opened_at else self._utcnow(),
                ),
            )

    def record_close(
        self,
        deal_id: str,
        close_price: float | None = None,
        profit: float | None = None,
        close_reason: str = "",
    ) -> None:
        """Mark a position as closed."""
        with self._lock, self._connection() as conn:
            conn.execute(
                """UPDATE positions
                   SET status = 'CLOSED',
                       close_price = ?,
                       profit = ?,
                       close_reason = ?,
                       closed_at = ?
                   WHERE deal_id = ? AND status = 'OPEN'""",
                (
                    float(close_price) if close_price is not None else None,
                    float(profit) if profit is not None else None,
                    str(close_reason)[:500],
                    self._utcnow(),
                    str(deal_id),
                ),
            )

    def record_modify(
        self,
        deal_id: str,
        new_stop: float | None = None,
        new_limit: float | None = None,
        reason: str = "",
    ) -> None:
        """Append a modification record and update protection levels."""
        with self._lock, self._connection() as conn:
            row = conn.execute(
                "SELECT modifications, stop_level, limit_level FROM positions WHERE deal_id = ? AND status = 'OPEN'",
                (str(deal_id),),
            ).fetchone()
            if row is None:
                return

            mods: list[dict[str, Any]] = []
            try:
                mods = json.loads(row["modifications"] or "[]")
            except (json.JSONDecodeError, TypeError):
                mods = []
            mods.append(
                {
                    "ts": self._utcnow(),
                    "old_stop": row["stop_level"],
                    "old_limit": row["limit_level"],
                    "new_stop": new_stop,
                    "new_limit": new_limit,
                    "reason": str(reason)[:300],
                }
            )
            update_sl = float(new_stop) if new_stop is not None else row["stop_level"]
            update_tp = float(new_limit) if new_limit is not None else row["limit_level"]
            conn.execute(
                """UPDATE positions
                   SET stop_level = ?,
                       limit_level = ?,
                       modifications = ?
                   WHERE deal_id = ? AND status = 'OPEN'""",
                (update_sl, update_tp, json.dumps(mods), str(deal_id)),
            )

    # ----- Read operations -----

    def get_open_positions(self) -> list[dict[str, Any]]:
        """Return all currently open positions."""
        with self._lock, self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM positions WHERE status = 'OPEN' ORDER BY opened_at",
            ).fetchall()
        return [self._row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]

    def get_position(self, deal_id: str) -> dict[str, Any] | None:
        """Return a single ledger entry by deal_id."""
        with self._lock, self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM positions WHERE deal_id = ?",
                (str(deal_id),),
            ).fetchone()
        return self._row_to_dict(row)

    def is_bot_position(self, deal_id: str) -> bool:
        """Return True if the deal_id belongs to the bot ledger."""
        with self._lock, self._connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM positions WHERE deal_id = ?",
                (str(deal_id),),
            ).fetchone()
        return row is not None

    def has_open_position_on_epic(self, epic: str) -> bool:
        """Return True if the bot has an open position on this epic."""
        with self._lock, self._connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM positions WHERE epic = ? AND status = 'OPEN' LIMIT 1",
                (str(epic),),
            ).fetchone()
        return row is not None

    def reconcile(self, broker_positions: list[dict[str, Any]]) -> list[str]:
        """Sync the ledger with the broker's open positions.

        Positions open at the broker but missing from the ledger (for example trades
        opened manually) are imported. Ledger entries no longer open at the broker are
        marked CLOSED. Existing entries keep their metadata untouched.

        Capital.com nests the deal under ``position.dealId``; flat rows are also accepted.
        Returns list of deal_ids that were reconciled as closed.
        """
        broker_ids: set[str] = set()
        broker_rows: list[dict[str, Any]] = []
        for pos in broker_positions:
            if not isinstance(pos, dict):
                continue
            data = pos.get("position") if isinstance(pos.get("position"), dict) else pos
            market = pos.get("market") or pos.get("marketData") or {}
            market = market if isinstance(market, dict) else {}
            did = data.get("dealId") or data.get("deal_id") or ""
            if not did:
                continue
            broker_ids.add(str(did))
            broker_rows.append({"data": data, "market": market})

        open_entries = self.get_open_positions()
        known_ids = {str(e["deal_id"]) for e in open_entries}

        for row in broker_rows:
            data, market = row["data"], row["market"]
            deal_id = str(data.get("dealId") or data.get("deal_id") or "")
            if deal_id in known_ids or self.get_position(deal_id) is not None:
                continue
            epic = str(
                market.get("epic")
                or data.get("epic")
                or data.get("instrumentName")
                or ""
            )
            direction = str(data.get("direction") or "").upper()
            size = data.get("size") or data.get("dealSize")
            entry = data.get("level") or data.get("openLevel")
            try:
                size_f = float(size or 0.0)
                entry_f = float(entry or 0.0)
            except (TypeError, ValueError):
                continue
            if not epic or direction not in {"BUY", "SELL"} or size_f <= 0 or entry_f <= 0:
                continue
            opened_at = (
                data.get("openedDate")
                or data.get("openedDateUTC")
                or data.get("openDate")
                or data.get("createdDateUTC")
                or data.get("createdDateUtc")
                or data.get("updateTime")
            )
            self.record_open(
                deal_id=deal_id,
                deal_reference=str(data.get("dealReference") or deal_id),
                epic=epic,
                direction=direction,
                size=size_f,
                entry_price=entry_f,
                stop_level=_as_float(data.get("stopLevel")),
                limit_level=_as_float(data.get("profitLevel") or data.get("limitLevel")),
                reason="Imported from broker (auto-sync)",
                opened_at=str(opened_at) if opened_at else None,
            )
            known_ids.add(deal_id)

        reconciled: list[str] = []
        for entry in open_entries:
            deal_id = str(entry["deal_id"])
            if deal_id not in broker_ids:
                self.record_close(
                    deal_id=deal_id,
                    close_reason="Reconciled: position no longer open at broker",
                )
                reconciled.append(deal_id)
        return reconciled

    def realized_pnl_utc_day(self) -> float:
        """Sum confirmed closed-trade P&L for the current UTC day."""
        day_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with self._lock, self._connection() as conn:
            row = conn.execute(
                """SELECT COALESCE(SUM(profit), 0) AS total FROM positions
                   WHERE status = 'CLOSED' AND closed_at LIKE ?""",
                (f"{day_prefix}%",),
            ).fetchone()
        return round(float(row["total"] or 0.0), 2) if row else 0.0

    def update_closed_profit(
        self,
        deal_id: str,
        profit: float,
        close_price: float | None = None,
    ) -> bool:
        """Backfill realized profit on a CLOSED ledger entry when resolved from broker history."""
        with self._lock, self._connection() as conn:
            cur = conn.execute(
                """UPDATE positions
                   SET profit = ?,
                       close_price = COALESCE(?, close_price)
                   WHERE deal_id = ? AND status = 'CLOSED'""",
                (
                    float(profit),
                    float(close_price) if close_price is not None else None,
                    str(deal_id),
                ),
            )
            return cur.rowcount > 0

    def sync_closed_profits_from_transactions(self, transactions: list[dict[str, Any]]) -> int:
        """Populate missing realized profit on CLOSED positions from Capital.com transaction history."""
        if not transactions:
            return 0
        with self._lock, self._connection() as conn:
            rows = conn.execute(
                "SELECT deal_id, deal_reference FROM positions WHERE status = 'CLOSED' AND profit IS NULL"
            ).fetchall()
            if not rows:
                return 0
            by_deal = {str(r["deal_id"]): str(r["deal_id"]) for r in rows if r["deal_id"]}
            by_ref = {str(r["deal_reference"]): str(r["deal_id"]) for r in rows if r["deal_reference"]}

            updated = 0
            for tx in transactions:
                if not isinstance(tx, dict):
                    continue
                tx_type = str(tx.get("transactionType") or tx.get("type") or "").upper()
                if tx_type and tx_type not in {"TRADE", "TRADE_CLOSE", "CLOSE", "POSITION", "TRADE_PROFIT", "TRADE_LOSS", ""}:
                    # Still match explicit dealId if present; skip funding/deposit rows
                    if any(k in tx_type for k in ("DEPOSIT", "WITHDRAW", "FEE", "SWAP", "INTEREST")):
                        continue
                tx_deal = str(tx.get("dealId") or tx.get("deal_id") or "")
                tx_ref = str(tx.get("reference") or tx.get("dealReference") or "")
                target_deal = by_deal.get(tx_deal) or by_ref.get(tx_ref)
                if not target_deal:
                    continue
                raw_size = tx.get("size")
                try:
                    pnl_val = float(raw_size)
                except (TypeError, ValueError):
                    continue
                cur = conn.execute(
                    "UPDATE positions SET profit = ? WHERE deal_id = ? AND status = 'CLOSED' AND profit IS NULL",
                    (pnl_val, target_deal),
                )
                if cur.rowcount > 0:
                    updated += 1
                    by_deal.pop(target_deal, None)
            return updated

    def get_history(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return recent ledger entries ordered by most recent first."""
        with self._lock, self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM positions ORDER BY id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [self._row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]


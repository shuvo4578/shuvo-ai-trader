"""Chronological cycle audit and SQLite runtime storage."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config.settings import DATA_DIR, LOGS_DIR


class AuditStore:
    """Stores chronological cycle records, activity logs, error logs, and daily realized stats."""

    def __init__(self, db_path: Path | None = None, audit_jsonl_path: Path | None = None) -> None:
        self.db_path = db_path or (DATA_DIR / "ai_trader.db")
        self.audit_jsonl_path = audit_jsonl_path or (LOGS_DIR / "audit.jsonl")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.audit_jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    @contextmanager
    def _connection(self):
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
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connection() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS cycle_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cycle_id TEXT NOT NULL,
                    timestamp_utc TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS activity_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp_utc TEXT NOT NULL,
                    level TEXT NOT NULL,
                    category TEXT NOT NULL,
                    message TEXT NOT NULL
                )
                """
            )

    def record_cycle(self, cycle_id: str, mode: str, stage: str, summary: str, payload: dict[str, Any]) -> None:
        ts = datetime.now(timezone.utc).isoformat()
        serialized = json.dumps(payload, default=str)
        with self._lock:
            with self._connection() as conn:
                conn.execute(
                    "INSERT INTO cycle_audit (cycle_id, timestamp_utc, mode, stage, summary, payload_json) VALUES (?, ?, ?, ?, ?, ?)",
                    (cycle_id, ts, mode, stage, summary, serialized),
                )
            with self.audit_jsonl_path.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "cycle_id": cycle_id,
                            "timestamp_utc": ts,
                            "mode": mode,
                            "stage": stage,
                            "summary": summary,
                            "payload": payload,
                        },
                        default=str,
                    )
                    + "\n"
                )

    def log_activity(self, level: str, category: str, message: str) -> None:
        ts = datetime.now(timezone.utc).isoformat()
        with self._lock, self._connection() as conn:
            conn.execute(
                "INSERT INTO activity_log (timestamp_utc, level, category, message) VALUES (?, ?, ?, ?)",
                (ts, level.upper(), category, message[:1000]),
            )

    def recent_activity(self, limit: int = 80) -> list[dict[str, Any]]:
        with self._lock, self._connection() as conn:
            rows = conn.execute(
                "SELECT id, timestamp_utc, level, category, message FROM activity_log ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def recent_errors(self, limit: int = 40) -> list[dict[str, Any]]:
        with self._lock, self._connection() as conn:
            rows = conn.execute(
                "SELECT id, timestamp_utc, level, category, message FROM activity_log WHERE level IN ('ERROR', 'WARN') ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def recent_cycles(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock, self._connection() as conn:
            rows = conn.execute(
                "SELECT id, cycle_id, timestamp_utc, mode, stage, summary, payload_json FROM cycle_audit ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            result = []
            for r in rows:
                item = dict(r)
                try:
                    item["payload"] = json.loads(item.pop("payload_json"))
                except Exception:
                    item["payload"] = {}
                result.append(item)
            return result

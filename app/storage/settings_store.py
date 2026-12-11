"""Persistent local settings (interval, hard limits, UI preferences)."""

from __future__ import annotations

import json
import math
import threading
from pathlib import Path
from typing import Any

from config.settings import (
    DATA_DIR,
    DEFAULT_MAX_CONCURRENT_TRADES,
    DEFAULT_MAX_RISK_PERCENT,
    DEFAULT_SCAN_INTERVAL_MINUTES,
    DEFAULT_MANAGEMENT_INTERVAL_MINUTES,
)

SETTINGS_FILE = DATA_DIR / "settings.json"
_LOCK = threading.Lock()


def default_settings() -> dict[str, Any]:
    return {
        "scan_interval_minutes": DEFAULT_SCAN_INTERVAL_MINUTES,
        "management_interval_minutes": DEFAULT_MANAGEMENT_INTERVAL_MINUTES,
        "max_concurrent_trades": DEFAULT_MAX_CONCURRENT_TRADES,
        "max_risk_percent": DEFAULT_MAX_RISK_PERCENT,
        "view_3d": True,
        "reduced_motion": False,
    }


def load_runtime_settings(path: Path | None = None) -> dict[str, Any]:
    target = path or SETTINGS_FILE
    base = default_settings()
    with _LOCK:
        if target.exists():
            try:
                raw = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    base.update(raw)
            except Exception:
                pass
    # Clamp safe bounds
    base["scan_interval_minutes"] = max(1, min(1440, int(base.get("scan_interval_minutes", DEFAULT_SCAN_INTERVAL_MINUTES))))
    base["management_interval_minutes"] = max(1, min(1440, int(base.get("management_interval_minutes", DEFAULT_MANAGEMENT_INTERVAL_MINUTES))))
    base["max_concurrent_trades"] = max(1, min(50, int(base.get("max_concurrent_trades", DEFAULT_MAX_CONCURRENT_TRADES))))
    base["max_risk_percent"] = max(0.1, min(100.0, float(base.get("max_risk_percent", DEFAULT_MAX_RISK_PERCENT))))
    base["view_3d"] = bool(base.get("view_3d", True))
    base["reduced_motion"] = bool(base.get("reduced_motion", False))
    return base


def save_runtime_settings(updates: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    target = path or SETTINGS_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    current = load_runtime_settings(target)
    if "scan_interval_minutes" in updates:
        val = int(updates["scan_interval_minutes"])
        if val < 1 or val > 1440:
            raise ValueError("scan_interval_minutes must be between 1 and 1440")
        current["scan_interval_minutes"] = val
    if "management_interval_minutes" in updates:
        val = int(updates["management_interval_minutes"])
        if val < 1 or val > 1440:
            raise ValueError("management_interval_minutes must be between 1 and 1440")
        current["management_interval_minutes"] = val
    if "max_concurrent_trades" in updates:
        val = int(updates["max_concurrent_trades"])
        if val < 1 or val > 50:
            raise ValueError("max_concurrent_trades must be between 1 and 50")
        current["max_concurrent_trades"] = val
    if "max_risk_percent" in updates:
        val = float(updates["max_risk_percent"])
        if not math.isfinite(val) or val < 0.1 or val > 100:
            raise ValueError("max_risk_percent must be between 0.1 and 100")
        current["max_risk_percent"] = round(val, 2)
    if "view_3d" in updates:
        current["view_3d"] = bool(updates["view_3d"])
    if "reduced_motion" in updates:
        current["reduced_motion"] = bool(updates["reduced_motion"])
    with _LOCK:
        target.write_text(json.dumps(current, indent=2), encoding="utf-8")
    return current

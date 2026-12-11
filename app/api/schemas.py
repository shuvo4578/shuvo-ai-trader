"""API payload validation schemas."""

from __future__ import annotations

import math
from typing import Any

def _finite_number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None



def validate_settings_payload(data: dict[str, Any]) -> tuple[bool, str]:
    """Validate a settings update payload."""
    if not isinstance(data, dict):
        return False, "Payload must be a JSON object"

    if "scan_interval_minutes" in data:
        try:
            val = int(data["scan_interval_minutes"])
            if val < 1 or val > 1440:
                return False, "scan_interval_minutes must be 1-1440"
        except (ValueError, TypeError):
            return False, "scan_interval_minutes must be an integer"

    if "management_interval_minutes" in data:
        try:
            val = int(data["management_interval_minutes"])
            if val < 1 or val > 1440:
                return False, "management_interval_minutes must be 1-1440"
        except (ValueError, TypeError):
            return False, "management_interval_minutes must be an integer"

    if "max_concurrent_trades" in data:
        try:
            raw = data["max_concurrent_trades"]
            if isinstance(raw, bool) or int(raw) != float(raw):
                return False, "max_concurrent_trades must be an integer"
            val = int(raw)
            if val < 1 or val > 50:
                return False, "max_concurrent_trades must be 1-50"
        except (ValueError, TypeError, OverflowError):
            return False, "max_concurrent_trades must be an integer"

    if "max_risk_percent" in data:
        val = _finite_number(data["max_risk_percent"])
        if val is None:
            return False, "max_risk_percent must be a finite number"
        if val < 0.1 or val > 100:
            return False, "max_risk_percent must be 0.1-100"

    if "bot_mode" in data:
        if data["bot_mode"] not in {"observe", "demo", "live"}:
            return False, "bot_mode must be observe, demo, or live"

    return True, ""


def validate_scheduler_action(data: dict[str, Any]) -> tuple[bool, str]:
    """Validate a scheduler control payload."""
    action = data.get("action", "")
    if action not in {"start", "pause", "resume", "stop", "run_once"}:
        return False, f"Unknown scheduler action: {action}"
    return True, ""

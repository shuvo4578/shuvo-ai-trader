"""Single shared runtime configuration holder.

A mode switch must rebind every consumer (capital client, pipeline, account sync,
scanner) to the same environment atomically. Modules that need the current mode read
it from this holder instead of caching a stale AppConfig or CapitalClient.config.
"""

from __future__ import annotations

import threading
from typing import Any

_LOCK = threading.RLock()
_CURRENT: Any = None
_GENERATION = 0


def set_config(config: Any) -> None:
    global _CURRENT, _GENERATION
    with _LOCK:
        _CURRENT = config
        _GENERATION += 1


def get_config() -> Any:
    with _LOCK:
        return _CURRENT


def get_snapshot() -> tuple[Any, int]:
    """Return the current config and generation as one consistent snapshot."""
    with _LOCK:
        return _CURRENT, _GENERATION


def update_mode(bot_mode: str) -> Any:
    """Return a rebuilt config for the new mode and publish it."""
    import dataclasses

    global _CURRENT, _GENERATION
    with _LOCK:
        if _CURRENT is None:
            raise RuntimeError("Runtime config has not been initialised")
        _CURRENT = dataclasses.replace(_CURRENT, bot_mode=bot_mode)
        _GENERATION += 1
        return _CURRENT


def apply_lock() -> threading.RLock:
    """Shared lock guarding mode transitions against in-flight scans/account sync."""
    return _LOCK


def generation() -> int:
    """Return the generation of the published runtime configuration."""
    with _LOCK:
        return _GENERATION

"""Capital.com market discovery, epic verification, quote timestamps, and sentiment."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

from .client import CapitalClient
from .errors import CapitalAPIError

logger = logging.getLogger(__name__)

_MAX_EPICS_PER_SEARCH = 50

# GET /markets/{epic} returns `snapshot.updateTime` in the broker's local clock
# (UTC+6 on the demo account) and has NO updateTimeUTC. We measure that offset once
# and convert, so quote-freshness checks are never fooled by the timezone shift.
_OFFSET_CACHE: dict[str, tuple[float, float | None]] = {}
_OFFSET_TTL_SECONDS = 600


def search_markets(
    client: CapitalClient,
    search_term: str | None = None,
    epics: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Search markets via GET /api/v1/markets (up to 50 epics per request).

    Returns the `marketDetails` list (the API nests rows under that key) or `markets`.
    """
    client.ensure_session()
    params: dict[str, Any] = {}
    if search_term:
        params["searchTerm"] = search_term
    if epics:
        epic_list = list(epics)
        if len(epic_list) > _MAX_EPICS_PER_SEARCH:
            raise CapitalAPIError(
                f"Too many epics ({len(epic_list)}); maximum is {_MAX_EPICS_PER_SEARCH} per call",
                endpoint="GET /api/v1/markets",
            )
        params["epics"] = ",".join(epic_list)

    resp = client.get("/api/v1/markets", params=params or None)
    data = resp.json()
    for key in ("marketDetails", "markets"):
        rows = data.get(key)
        if isinstance(rows, list):
            return rows
    return []


def _parse_local(text: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def get_broker_utc_offset_hours(client: CapitalClient) -> float | None:
    """Return the broker's local-clock offset from UTC in hours (cached).

    Measured by comparing a recent market `updateTime` (broker local) with
    `GET /api/v1/time` (UTC). Returns None on stale/invalid measurements; never
    guesses UTC+0 when the offset cannot be measured.
    """
    cache_key = client.config.capital_base_url
    cached = _OFFSET_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0]) < _OFFSET_TTL_SECONDS:
        return cached[1]

    offset: float | None = None
    try:
        server_ms = float((client.server_time() or {}).get("serverTime") or 0)
        details = get_market_details(client, "EURUSD")
        local_raw = (details.get("snapshot") or {}).get("updateTime")
        local_dt = _parse_local(local_raw) if local_raw else None
        if server_ms > 0 and local_dt is not None:
            server_dt = datetime.fromtimestamp(server_ms / 1000.0, tz=timezone.utc).replace(tzinfo=None)
            raw_hours = (local_dt - server_dt).total_seconds() / 3600.0
            if abs(raw_hours) <= 14:
                offset = round(raw_hours * 4) / 4.0  # nearest 15 minutes
    except Exception as exc:
        logger.debug("Could not measure broker UTC offset: %s", exc)

    _OFFSET_CACHE[cache_key] = (time.monotonic(), offset)
    return offset


def quote_time_utc(client: CapitalClient, details: dict[str, Any]) -> str | None:
    """Return a market snapshot's quote timestamp as a true-UTC ISO string."""
    snapshot = details.get("snapshot") or {}
    explicit = snapshot.get("updateTimeUTC") or details.get("updateTimeUTC")
    if explicit:
        return str(explicit)

    local_raw = snapshot.get("updateTime")
    local_dt = _parse_local(local_raw) if local_raw else None
    if local_dt is None:
        return None

    offset = get_broker_utc_offset_hours(client)
    if offset is None:
        return None  # unknown offset: refuse to guess, caller marks quote unverifiable
    utc_dt = local_dt - timedelta(hours=offset)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S")


def get_market_details(client: CapitalClient, epic: str) -> dict[str, Any]:
    """Fetch instrument, dealingRules, and snapshot via GET /api/v1/markets/{epic}."""
    client.ensure_session()
    resp = client.get(f"/api/v1/markets/{epic}")
    return resp.json()  # type: ignore[no-any-return]


def is_market_tradeable(details: dict[str, Any]) -> bool:
    """Return True if market snapshot status is TRADEABLE."""
    snapshot = details.get("snapshot") or {}
    return str(snapshot.get("marketStatus", "")).upper() == "TRADEABLE"


def verify_epic(
    client: CapitalClient,
    canonical_name: str,
    epic: str,
) -> dict[str, Any] | None:
    """Verify an epic against the connected Capital.com account.

    Returns market details dict if the epic exists and is TRADEABLE, otherwise None.
    """
    try:
        details = get_market_details(client, epic)
    except CapitalAPIError as exc:
        logger.debug("Epic %s for %s unavailable: %s", epic, canonical_name, exc)
        return None

    if not is_market_tradeable(details):
        status = (details.get("snapshot") or {}).get("marketStatus", "UNKNOWN")
        logger.debug("Epic %s for %s not tradeable (status=%s)", epic, canonical_name, status)
        return None

    return details


def get_client_sentiment(client: CapitalClient, market_id: str) -> dict[str, Any]:
    """Fetch client positioning sentiment via GET /api/v1/clientsentiment/{marketId}."""
    client.ensure_session()
    resp = client.get(f"/api/v1/clientsentiment/{market_id}")
    return resp.json()  # type: ignore[no-any-return]

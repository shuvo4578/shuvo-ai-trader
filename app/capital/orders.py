"""Capital.com positions, working orders, and confirmation polling."""

from __future__ import annotations

import logging
import time
from typing import Any

from .client import CapitalClient
from .errors import CapitalAPIError

logger = logging.getLogger(__name__)

_TERMINAL_DEAL_STATUSES = frozenset({"ACCEPTED", "REJECTED", "OPENED", "CLOSED", "AMENDED", "DELETED"})


def _require_trading_enabled(client: CapitalClient, endpoint: str) -> None:
    """Guard all state-mutating broker operations against observe mode."""
    if not client.config.trading_enabled:
        raise CapitalAPIError("Trading disabled in observe mode", endpoint=endpoint)


def get_positions(client: CapitalClient) -> list[dict[str, Any]]:
    """Fetch all open positions via GET /api/v1/positions."""
    client.ensure_session()
    resp = client.get("/api/v1/positions")
    data = resp.json()
    if not isinstance(data, dict) or "positions" not in data or not isinstance(data["positions"], list):
        raise CapitalAPIError(
            "Broker returned an invalid positions response; refusing to assume the account is flat",
            endpoint="GET /api/v1/positions",
        )
    return data["positions"]


def get_position(client: CapitalClient, deal_id: str) -> dict[str, Any]:
    """Fetch a single open position via GET /api/v1/positions/{dealId}."""
    client.ensure_session()
    resp = client.get(f"/api/v1/positions/{deal_id}")
    return resp.json()  # type: ignore[no-any-return]


def open_position(
    client: CapitalClient,
    epic: str,
    direction: str,
    size: float,
    stop_level: float | None = None,
    profit_level: float | None = None,
    stop_distance: float | None = None,
    trailing_stop: bool = False,
) -> dict[str, Any]:
    """Submit a market position via POST /api/v1/positions.

    Returns dict containing dealReference. Raises if trading is disabled.
    """
    _require_trading_enabled(client, "POST /api/v1/positions")
    client.ensure_session()

    payload: dict[str, Any] = {
        "epic": epic,
        "direction": direction.upper(),
        "size": size,
    }
    if stop_level is not None:
        payload["stopLevel"] = stop_level
    # Capital.com documents profitLevel for POST /positions (not limitLevel).
    if profit_level is not None:
        payload["profitLevel"] = profit_level
    if stop_distance is not None:
        payload["stopDistance"] = stop_distance
    if trailing_stop:
        payload["trailingStop"] = True

    resp = client.post("/api/v1/positions", json_body=payload)
    return resp.json()  # type: ignore[no-any-return]


def modify_position(
    client: CapitalClient,
    deal_id: str,
    stop_level: float | None = None,
    profit_level: float | None = None,
    trailing_stop: bool | None = None,
    stop_distance: float | None = None,
) -> dict[str, Any]:
    """Modify an open position via PUT /api/v1/positions/{dealId}."""
    endpoint = f"PUT /api/v1/positions/{deal_id}"
    _require_trading_enabled(client, endpoint)
    client.ensure_session()

    payload: dict[str, Any] = {}
    if stop_level is not None:
        payload["stopLevel"] = stop_level
    if profit_level is not None:
        payload["profitLevel"] = profit_level
    if trailing_stop is not None:
        payload["trailingStop"] = trailing_stop
    if stop_distance is not None:
        payload["stopDistance"] = stop_distance

    resp = client.put(f"/api/v1/positions/{deal_id}", json_body=payload)
    return resp.json()  # type: ignore[no-any-return]


def close_position(client: CapitalClient, deal_id: str) -> dict[str, Any]:
    """Close an open position via DELETE /api/v1/positions/{dealId}."""
    endpoint = f"DELETE /api/v1/positions/{deal_id}"
    _require_trading_enabled(client, endpoint)
    client.ensure_session()
    resp = client.delete(f"/api/v1/positions/{deal_id}")
    return resp.json()  # type: ignore[no-any-return]


def get_working_orders(client: CapitalClient) -> list[dict[str, Any]]:
    """Fetch all pending working orders via GET /api/v1/workingorders."""
    client.ensure_session()
    resp = client.get("/api/v1/workingorders")
    data = resp.json()
    if not isinstance(data, dict) or "workingOrders" not in data or not isinstance(data["workingOrders"], list):
        raise CapitalAPIError(
            "Broker returned an invalid working-orders response; refusing to assume there are no pending orders",
            endpoint="GET /api/v1/workingorders",
        )
    return data["workingOrders"]


def get_confirmation(client: CapitalClient, deal_reference: str) -> dict[str, Any]:
    """Fetch order confirmation via GET /api/v1/confirms/{dealReference}."""
    client.ensure_session()
    resp = client.get(f"/api/v1/confirms/{deal_reference}")
    return resp.json()  # type: ignore[no-any-return]


def wait_for_confirmation(
    client: CapitalClient,
    deal_reference: str,
    timeout: float = 5.0,
    interval: float = 0.4,
) -> dict[str, Any]:
    """Poll GET /api/v1/confirms/{dealReference} until terminal status or timeout."""
    deadline = time.monotonic() + max(0.1, timeout)
    last_error: CapitalAPIError | None = None
    last_payload: dict[str, Any] = {}

    while True:
        try:
            payload = get_confirmation(client, deal_reference)
            last_payload = payload
            deal_status = str(payload.get("dealStatus", "")).upper()
            status = str(payload.get("status", "")).upper()
            if deal_status in _TERMINAL_DEAL_STATUSES or status in _TERMINAL_DEAL_STATUSES:
                return payload
        except CapitalAPIError as exc:
            last_error = exc
            # 404 can occur briefly before confirmation is indexed; retry until timeout
            if exc.status_code not in (404, None):
                raise

        if time.monotonic() >= deadline:
            if last_payload:
                return last_payload
            if last_error is not None:
                raise last_error
            raise CapitalAPIError(
                f"Confirmation timed out for dealReference={deal_reference}",
                endpoint=f"GET /api/v1/confirms/{deal_reference}",
            )

        time.sleep(max(0.05, interval))

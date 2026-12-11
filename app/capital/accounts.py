"""Capital.com account management and environment verification."""

from __future__ import annotations

import logging
from typing import Any

from config.settings import CAPITAL_DEMO_BASE_URL, CAPITAL_LIVE_BASE_URL, AppConfig

from .client import CapitalClient
from .errors import CapitalAPIError

logger = logging.getLogger(__name__)


def get_accounts(client: CapitalClient) -> list[dict[str, Any]]:
    """Fetch all accounts available on the active session via GET /api/v1/accounts."""
    client.ensure_session()
    resp = client.get("/api/v1/accounts")
    data = resp.json()
    accounts = data.get("accounts", [])
    if not isinstance(accounts, list):
        return []
    return accounts


def get_account_preferences(client: CapitalClient) -> dict[str, Any]:
    """Fetch account preferences (hedgingMode, leverages) via GET /api/v1/accounts/preferences."""
    client.ensure_session()
    resp = client.get("/api/v1/accounts/preferences")
    data = resp.json()
    return {
        "hedgingMode": bool(data.get("hedgingMode", False)),
        "leverages": data.get("leverages", {}),
    }


def switch_account(client: CapitalClient, account_id: str) -> dict[str, Any]:
    """Switch active account on the current session via PUT /api/v1/session."""
    if not account_id:
        raise CapitalAPIError("account_id is required to switch account", endpoint="PUT /api/v1/session")
    client.ensure_session()
    resp = client.put("/api/v1/session", json_body={"accountId": account_id})
    return resp.json()  # type: ignore[no-any-return]


def verify_account_environment(client: CapitalClient, config: AppConfig) -> dict[str, Any]:
    """Verify that the connected Capital.com host and account match the expected mode.

    Returns the verified active account dictionary (augmented with environment and hedgingMode),
    or raises CapitalAPIError on mismatch or missing account.
    """
    expected_env = config.expected_environment
    base_url = config.capital_base_url

    if expected_env == "live" and base_url != CAPITAL_LIVE_BASE_URL:
        raise CapitalAPIError(
            "Environment mismatch: live mode requires live Capital.com host",
            endpoint="verify_account_environment",
        )
    if expected_env == "demo" and base_url != CAPITAL_DEMO_BASE_URL:
        raise CapitalAPIError(
            "Environment mismatch: demo mode requires demo Capital.com host",
            endpoint="verify_account_environment",
        )

    accounts = get_accounts(client)
    if not accounts:
        raise CapitalAPIError(
            f"No Capital.com accounts returned for {expected_env} environment",
            endpoint="GET /api/v1/accounts",
        )

    # Once bound, keep using that exact account. Never silently follow a changed
    # preferred flag or a reordered account list.
    bound_account_id = getattr(client, "bound_account_id", None)
    if bound_account_id:
        active = next(
            (
                acc
                for acc in accounts
                if str(acc.get("accountId") or acc.get("account_id") or "") == str(bound_account_id)
            ),
            None,
        )
        if active is None:
            raise CapitalAPIError(
                "The previously verified Capital.com account is no longer available",
                endpoint="GET /api/v1/accounts",
            )
    else:
        # Prefer the account marked preferred=True, otherwise fall back to first enabled account
        active = next((acc for acc in accounts if acc.get("preferred")), accounts[0])

    status = str(active.get("status", "")).upper()
    if status and status != "ENABLED":
        raise CapitalAPIError(
            f"Selected account {active.get('accountId', '?')} is not ENABLED (status={status})",
            endpoint="GET /api/v1/accounts",
        )

    account_id = str(active.get("accountId") or active.get("account_id") or "").strip()
    if not account_id:
        raise CapitalAPIError(
            "Capital.com returned an account without an account ID",
            endpoint="GET /api/v1/accounts",
        )
    bound_environment = getattr(client, "bound_environment", None)
    bound_account_id = getattr(client, "bound_account_id", None)
    if bound_environment is not None or bound_account_id is not None:
        if bound_environment != expected_env or bound_account_id != account_id:
            raise CapitalAPIError(
                "Connected Capital.com account changed; restart is required before trading",
                endpoint="account_binding",
            )

    prefs = get_account_preferences(client)

    verified = dict(active)
    verified["accountId"] = account_id
    verified["environment"] = expected_env
    if hasattr(client, "bind_verified_account"):
        client.bind_verified_account(expected_env, account_id)
    verified["hedgingMode"] = prefs.get("hedgingMode", False)
    verified["leverages"] = prefs.get("leverages", {})
    logger.info(
        "Verified Capital.com %s account %s (currency=%s, hedgingMode=%s)",
        expected_env,
        verified.get("accountId", "?"),
        verified.get("currency", "?"),
        verified["hedgingMode"],
    )
    return verified


def get_transactions_history(
    client: CapitalClient,
    from_iso: str | None = None,
    to_iso: str | None = None,
) -> list[dict[str, Any]]:
    """Fetch recent account transactions via GET /api/v1/history/transactions."""
    client.ensure_session()
    params: dict[str, Any] = {}
    if from_iso:
        params["from"] = from_iso
    if to_iso:
        params["to"] = to_iso
    resp = client.get("/api/v1/history/transactions", params=params or None)
    data = resp.json()
    txs = data.get("transactions", []) if isinstance(data, dict) else []
    return txs if isinstance(txs, list) else []


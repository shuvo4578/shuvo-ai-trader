#!/usr/bin/env python3
"""Exercise every documented Capital.com public API action, one at a time.

The script runs all REST endpoints of Capital.com Public API v1 and all five
WebSocket destinations in dependency order, prints one line per action and a
final table, then writes a JSON report. Every action is attempted; an action is
only reported as SKIP when the API refused its parent action or the CLI flags
explicitly disabled writes.

Safety rules:
  * The base URL follows BOT_MODE in .env (demo by default). A live host is
    used only when BOT_MODE=live or OBSERVE_HOST=live, or --live is passed.
  * Account-changing calls run only on a demo host. On a live host they are
    refused unless ``--allow-live-writes`` is passed.
  * ``--read-only`` skips all account-changing calls.
  * The demo top-up is tested as +amount followed by -amount, so the demo
    balance is left where it started.

Usage:
    python scripts/test_capital_api.py
    python scripts/test_capital_api.py --read-only
    python scripts/test_capital_api.py --env-file ~/.capital_com.env
    python scripts/test_capital_api.py --live              # live, read-only
    python scripts/test_capital_api.py --topup-amount 0    # skip the top-up pair
    python scripts/test_capital_api.py --topup-amount 1    # default +1 then -1
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

try:
    import requests
except ImportError:
    sys.exit("Missing dependency: pip install requests")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.capital.errors import sanitize_error_message  # noqa: E402

DEMO_URL = "https://demo-api-capital.backend-capital.com"
LIVE_URL = "https://api-capital.backend-capital.com"
STREAM_URL = "wss://api-streaming-capital.backend-capital.com/"
ACTION_PLAN = (
    ("1", "Server time", "GET", "/api/v1/time"),
    ("2", "Ping", "GET", "/api/v1/ping"),
    ("3", "Encryption key", "GET", "/api/v1/session/encryptionKey"),
    ("4", "Create session", "POST", "/api/v1/session"),
    ("5", "Session details", "GET", "/api/v1/session"),
    ("6", "All accounts", "GET", "/api/v1/accounts"),
    ("7", "Account preferences", "GET", "/api/v1/accounts/preferences"),
    ("8", "Account activity history", "GET", "/api/v1/history/activity"),
    ("9", "Account transactions history", "GET", "/api/v1/history/transactions"),
    ("10", "Market navigation", "GET", "/api/v1/marketnavigation"),
    ("11", "Navigation sub-nodes", "GET", "/api/v1/marketnavigation/{nodeId}"),
    ("12", "Markets by searchTerm", "GET", "/api/v1/markets"),
    ("13", "Markets by epics", "GET", "/api/v1/markets"),
    ("14", "All markets", "GET", "/api/v1/markets"),
    ("15", "Single market details", "GET", "/api/v1/markets/{epic}"),
    ("16", "Historical prices (default)", "GET", "/api/v1/prices/{epic}"),
    ("17", "Historical prices (HOUR)", "GET", "/api/v1/prices/{epic}"),
    ("18", "Client sentiment (batch)", "GET", "/api/v1/clientsentiment"),
    ("19", "Client sentiment (single)", "GET", "/api/v1/clientsentiment/{marketId}"),
    ("20", "All watchlists", "GET", "/api/v1/watchlists"),
    ("21", "Create watchlist", "POST", "/api/v1/watchlists"),
    ("22", "Single watchlist", "GET", "/api/v1/watchlists/{watchlistId}"),
    ("23", "Add market to watchlist", "PUT", "/api/v1/watchlists/{watchlistId}"),
    ("24", "Remove market from watchlist", "DELETE", "/api/v1/watchlists/{watchlistId}/{epic}"),
    ("25", "Delete watchlist", "DELETE", "/api/v1/watchlists/{watchlistId}"),
    ("26", "WS ping", "WS", "ping"),
    ("27", "WS subscribe market data", "WS", "marketData.subscribe"),
    ("28", "WS subscribe OHLC", "WS", "OHLCMarketData.subscribe"),
    ("29", "WS unsubscribe OHLC", "WS", "OHLCMarketData.unsubscribe"),
    ("30", "WS unsubscribe market data", "WS", "marketData.unsubscribe"),
    ("31", "All positions", "GET", "/api/v1/positions"),
    ("32", "Create position", "POST", "/api/v1/positions"),
    ("33", "Position confirmation", "GET", "/api/v1/confirms/{dealReference}"),
    ("34", "Single position", "GET", "/api/v1/positions/{dealId}"),
    ("35", "Update position", "PUT", "/api/v1/positions/{dealId}"),
    ("36", "Close position", "DELETE", "/api/v1/positions/{dealId}"),
    ("37", "All working orders", "GET", "/api/v1/workingorders"),
    ("38", "Create working order", "POST", "/api/v1/workingorders"),
    ("39", "Working order confirmation", "GET", "/api/v1/confirms/{dealReference}"),
    ("40", "Update working order", "PUT", "/api/v1/workingorders/{dealId}"),
    ("41", "Delete working order", "DELETE", "/api/v1/workingorders/{dealId}"),
    ("42", "Update account preferences", "PUT", "/api/v1/accounts/preferences"),
    ("43", "Demo balance top-up", "POST", "/api/v1/accounts/topUp"),
    ("44", "Switch active account", "PUT", "/api/v1/session"),
    ("45", "Log out session", "DELETE", "/api/v1/session"),
)

ENV_KEYS = (
    "CAPITAL_API_KEY",
    "CAPITAL_IDENTIFIER",
    "CAPITAL_EMAIL",
    "CAPITAL_API_PASSWORD",
    "BOT_MODE",
    "OBSERVE_HOST",
)


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

def load_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, raw = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        raw = raw.strip()
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
            raw = raw[1:-1]
        if key:
            values[key] = raw
    return values


def resolve_config(args: argparse.Namespace) -> dict[str, str]:
    env_path = Path(args.env_file).expanduser() if args.env_file else PROJECT_ROOT / ".env"
    env = load_env_file(env_path)
    for key in ENV_KEYS:
        if os.environ.get(key):
            env[key] = os.environ[key]

    identifier = env.get("CAPITAL_IDENTIFIER") or env.get("CAPITAL_EMAIL", "")
    mode = env.get("BOT_MODE", "demo").strip().lower()
    if mode not in {"observe", "demo", "live"}:
        sys.exit("BOT_MODE must be observe, demo or live.")
    if args.live:
        mode = "live"
    observe_host = env.get("OBSERVE_HOST", "demo").strip().lower()
    if observe_host not in {"demo", "live"}:
        sys.exit("OBSERVE_HOST must be demo or live.")

    if args.base_url:
        base_url = args.base_url
    elif mode == "live" or (mode == "observe" and observe_host == "live"):
        base_url = LIVE_URL
    else:
        base_url = DEMO_URL
    if not base_url.startswith(("https://", "http://")):
        sys.exit("--base-url must be an http or https URL.")

    if not env.get("CAPITAL_API_KEY") or not identifier or not env.get("CAPITAL_API_PASSWORD"):
        sys.exit(
            f"Missing Capital.com credentials in {env_path}.\n"
            "Set CAPITAL_API_KEY, CAPITAL_IDENTIFIER and CAPITAL_API_PASSWORD."
        )

    env["CAPITAL_IDENTIFIER"] = identifier
    env["_BASE_URL"] = base_url.rstrip("/")
    env["_ENV_FILE"] = str(env_path)
    env["_BOT_MODE"] = mode
    return env


# --------------------------------------------------------------------------- #
# Result records
# --------------------------------------------------------------------------- #

@dataclass
class Check:
    cid: str
    name: str
    method: str
    path: str
    result: str = "PASS"
    http: int | None = None
    detail: str = ""
    seconds: float = 0.0


@dataclass
class HttpResult:
    status: int
    data: Any = None
    error: str = ""


class Runner:
    def __init__(self, total: int | None = None) -> None:
        self.checks: list[Check] = []
        self.total = total

    def emit(self, check: Check) -> None:
        self.checks.append(check)
        marker = {"PASS": "ok  ", "FAIL": "FAIL", "REJECT": "warn", "SKIP": "--  ", "SAFETY": "stop"}.get(
            check.result, check.result
        )
        idx = f"[{len(self.checks):02d}]"
        http = f"{check.http}" if check.http is not None else "-"
        line = f"{idx} {marker} {check.method:<6} {check.path[:58]:<58} {http:>3} {check.seconds:5.2f}s"
        if check.detail:
            line += f"  {check.detail[:90]}"
        print(line, flush=True)

    def classify(self, http: int, expect: tuple[int, ...], error: str = "") -> str:
        if http in expect:
            return "PASS"
        if http in (401, 403, 429):
            return "FAIL"
        if 500 <= http < 600:
            return "FAIL"
        if http == 0:
            return "FAIL"
        return "REJECT"

    def run(
        self,
        cid: str,
        name: str,
        method: str,
        path: str,
        fn: Callable[[], HttpResult],
        expect: tuple[int, ...] = (200,),
        skip_reason: str | None = None,
    ) -> HttpResult:
        if skip_reason:
            self.emit(Check(cid, name, method, path, "SKIP", None, skip_reason, 0.0))
            return HttpResult(0, None, skip_reason)
        started = time.monotonic()
        try:
            res = fn()
        except Exception as exc:  # noqa: BLE001 - report anything the API layer raises
            detail = summarise(f"{type(exc).__name__}: {exc}")
            self.emit(Check(cid, name, method, path, "FAIL", None, detail, time.monotonic() - started))
            return HttpResult(0, None, detail)
        elapsed = time.monotonic() - started
        result = self.classify(res.status, expect, res.error)
        detail = summarise(res.error or res.data)
        self.emit(Check(cid, name, method, path, result, res.status, detail, elapsed))
        return res


def summarise(data: Any, limit: int = 110) -> str:
    sensitive_key = re.compile(
        r"(?i)(?:token|password|secret|api.?key|identifier|email|account.?id|client.?id|deal.?id|"
        r"deal.?reference|encryption.?key|security.?token|cst|balance|deposit|profit.?loss|available)"
    )

    def redact(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                key: "[REDACTED]" if sensitive_key.search(str(key)) else redact(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [redact(item) for item in value]
        return value

    if data is None:
        return ""
    if isinstance(data, str):
        text = " ".join(data.split())
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            text = json.dumps(redact(parsed), ensure_ascii=False, separators=(",", ":"))
    else:
        try:
            text = json.dumps(redact(data), ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            text = str(data)
    text = sanitize_error_message(text)
    text = re.sub(r"(?i)(cst|x-security-token|x-cap-api-key)(\s*[:=]\s*)\S+", r"\1\2[REDACTED]", text)
    return text if len(text) <= limit else text[: limit - 1] + "+"


# --------------------------------------------------------------------------- #
# HTTP client
# --------------------------------------------------------------------------- #

class CapitalClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        identifier: str,
        password: str,
        *,
        min_interval: float = 0.12,
        timeout: float = 30.0,
        read_only: bool = False,
        allow_live_writes: bool = False,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.identifier = identifier
        self.password = password
        self.timeout = timeout
        self.min_interval = min_interval
        self.read_only = read_only
        self.allow_live_writes = allow_live_writes

        self.http = requests.Session()
        self.http.headers["User-Agent"] = "capital-api-selftest/1.0"
        self.cst: str | None = None
        self.security_token: str | None = None
        self.stream_endpoint: str | None = None
        self.account_id: str | None = None
        self.login_at = 0.0
        self.last_request_at = 0.0
        self.request_count = 0

    @property
    def is_demo(self) -> bool:
        return "demo" in self.base_url

    def writes_allowed(self) -> tuple[bool, str]:
        if self.read_only:
            return False, "--read-only was requested"
        if not self.is_demo and not self.allow_live_writes:
            return False, "live account: writes need --allow-live-writes"
        return True, ""

    def _pace(self, order: bool = False) -> None:
        gap = 0.15 if order else self.min_interval
        wait = self.last_request_at + gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self.last_request_at = time.monotonic()

    def _headers(self, auth: bool) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.api_key:
            headers["X-CAP-API-KEY"] = self.api_key
        if auth and self.cst and self.security_token:
            headers["CST"] = self.cst
            headers["X-SECURITY-TOKEN"] = self.security_token
        return headers

    def _absorb_tokens(self, headers: Any) -> None:
        self.cst = headers.get("CST") or self.cst
        self.security_token = headers.get("X-SECURITY-TOKEN") or self.security_token

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        auth: bool = True,
        order: bool = False,
        retry_auth: bool = True,
    ) -> HttpResult:
        self._pace(order)
        try:
            response = self.http.request(
                method,
                self.base_url + path,
                params=params,
                json=body,
                headers=self._headers(auth),
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            return HttpResult(0, None, f"network error: {exc}")
        self.request_count += 1
        self._absorb_tokens(response.headers)

        data: Any = None
        if response.content:
            try:
                data = response.json()
            except ValueError:
                data = response.text

        if response.status_code == 401 and auth and retry_auth:
            status, _, _ = self.login()
            if status == 200:
                return self.request(
                    method, path, params=params, body=body, auth=auth, order=order, retry_auth=False
                )
        if response.status_code == 429 and retry_auth:
            time.sleep(1.5)
            return self.request(
                method, path, params=params, body=body, auth=auth, order=order, retry_auth=False
            )
        return HttpResult(response.status_code, data)

    def login(self) -> tuple[int, Any, str]:
        self._pace()
        body = {
            "identifier": self.identifier,
            "password": self.password,
            "encryptedPassword": False,
        }
        try:
            response = self.http.post(
                self.base_url + "/api/v1/session",
                json=body,
                headers={"X-CAP-API-KEY": self.api_key},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            return 0, None, f"network error: {exc}"
        self._absorb_tokens(response.headers)
        try:
            data = response.json() if response.content else None
        except ValueError:
            data = response.text
        if response.status_code == 200 and isinstance(data, dict):
            self.account_id = (
                data.get("currentAccountId") or data.get("accountId") or self.account_id
            )
            self.stream_endpoint = data.get("streamEndpoint") or self.stream_endpoint
            self.login_at = time.monotonic()
        return response.status_code, data, ""

    def ensure_session(self) -> str:
        if not self.cst or time.monotonic() - self.login_at > 480:
            status, _, error = self.login()
            if status != 200:
                return error or f"login failed with HTTP {status}"
        return ""

    def confirm(self, reference: str, tries: int = 4) -> HttpResult:
        last = HttpResult(0, None, "no attempt")
        for attempt in range(tries):
            last = self.request("GET", f"/api/v1/confirms/{reference}")
            if last.status == 200:
                return last
            time.sleep(0.4 * (attempt + 1))
        return last


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def price_decimals(market: dict[str, Any]) -> int:
    tick = market.get("tickSize")
    if isinstance(tick, (int, float)) and tick > 0:
        return max(0, min(8, int(round(-math.log10(tick)))))
    snapshot = market.get("snapshot") or {}
    dpf = snapshot.get("decimalPlacesFactor")
    if isinstance(dpf, int) and 0 <= dpf <= 8:
        return dpf
    return 2


def market_price(market: dict[str, Any]) -> tuple[float | None, float | None]:
    snapshot = market.get("snapshot") or market
    bid = snapshot.get("bid")
    offer = snapshot.get("offer", snapshot.get("ask"))
    return (
        float(bid) if isinstance(bid, (int, float)) else None,
        float(offer) if isinstance(offer, (int, float)) else None,
    )


def deal_size_rules(market: dict[str, Any]) -> tuple[float, float]:
    rules = market.get("dealingRules") or {}
    minimum = (rules.get("minDealSize") or {}).get("value")
    step = (rules.get("minSizeIncrement") or {}).get("value")
    minimum = float(minimum) if isinstance(minimum, (int, float)) and minimum > 0 else 1.0
    step = float(step) if isinstance(step, (int, float)) and step > 0 else 0.0
    size = max(minimum, step) if step else minimum
    return size, step


def pick_market(client: CapitalClient) -> dict[str, Any] | None:
    """Return the first TRADEABLE instrument found, preferring 24/7 crypto."""
    terms = ["bitcoin", "ethereum", "solana", "gold", "silver", "us500", "eurusd"]
    for term in terms:
        res = client.request("GET", "/api/v1/markets", params={"searchTerm": term})
        if res.status == 200 and isinstance(res.data, dict):
            for market in res.data.get("markets", []):
                if str(market.get("marketStatus", "")).upper() == "TRADEABLE":
                    return market
    res = client.request("GET", "/api/v1/markets")
    if res.status == 200 and isinstance(res.data, dict):
        for market in res.data.get("markets", []):
            if str(market.get("marketStatus", "")).upper() == "TRADEABLE":
                return market
    return None


def market_details(client: CapitalClient, epic: str) -> dict[str, Any]:
    res = client.request("GET", f"/api/v1/markets/{epic}")
    return res.data if res.status == 200 and isinstance(res.data, dict) else {}


def opened_position_id(confirmation: dict[str, Any]) -> str | None:
    """Return the *position* deal id from a create-position confirmation.

    The top-level ``dealId`` of a position confirmation is the temporary order
    id (``o_`` prefix); the opened position ids are listed in ``affectedDeals``.
    Using the wrong one would make later PUT/DELETE calls target an order.
    """
    affected = confirmation.get("affectedDeals") or []
    if not isinstance(affected, list):
        return None
    for deal in affected:
        if not isinstance(deal, dict):
            continue
        if str(deal.get("status", "")).upper() == "OPENED":
            deal_id = str(deal.get("dealId") or "")
            if deal_id:
                return deal_id
    return None


# --------------------------------------------------------------------------- #
# WebSocket suite
# --------------------------------------------------------------------------- #

WS_PLAN = [
    ("26", "WS ping", "ping", None),
    ("27", "WS subscribe market data", "marketData.subscribe", {"epics": ["__EPIC__"]}),
    (
        "28",
        "WS subscribe OHLC",
        "OHLCMarketData.subscribe",
        {"epics": ["__EPIC__"], "resolutions": ["MINUTE_5"], "type": "classic"},
    ),
    (
        "29",
        "WS unsubscribe OHLC",
        "OHLCMarketData.unsubscribe",
        {"epics": ["__EPIC__"], "resolutions": ["MINUTE_5"], "types": ["classic"]},
    ),
    ("30", "WS unsubscribe market data", "marketData.unsubscribe", {"epics": ["__EPIC__"]}),
]


async def wait_for_destination(ws: Any, destination: str, timeout: float) -> tuple[dict[str, Any] | None, str]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] | None = None
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return None, f"timeout waiting for {destination}" + (f" (last={summarise(last, 60)})" if last else "")
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=left)
        except asyncio.TimeoutError:
            return None, f"timeout waiting for {destination}"
        except Exception as exc:  # noqa: BLE001 - connection closed by server
            return None, f"connection error: {exc}"
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        last = message
        if message.get("destination") == destination:
            return message, ""


async def run_ws_suite(client: CapitalClient, epic: str, runner: Runner) -> None:
    stream = (client.stream_endpoint or STREAM_URL).rstrip("/")
    if not stream.endswith("/connect"):
        stream += "/connect"
    try:
        from websockets.asyncio.client import connect  # noqa: PLC0415 - optional dependency
    except Exception as exc:  # noqa: BLE001
        for cid, name, _, _ in WS_PLAN:
            runner.emit(Check(cid, name, "WS", stream, "SKIP", None, f"websockets unavailable: {exc}", 0.0))
        return

    auth = {"cst": client.cst, "securityToken": client.security_token}
    remaining = list(WS_PLAN)
    try:
        async with connect(stream, open_timeout=20, close_timeout=5, max_size=2**23) as ws:
            for cid, name, destination, payload in WS_PLAN:
                remaining.remove((cid, name, destination, payload))
                started = time.monotonic()
                message = {"destination": destination, "correlationId": cid}
                message.update(auth)
                if payload:
                    message["payload"] = json.loads(json.dumps(payload).replace("__EPIC__", epic))
                await ws.send(json.dumps(message))
                reply, error = await wait_for_destination(ws, destination, 20.0)
                elapsed = time.monotonic() - started
                if error:
                    runner.emit(Check(cid, name, "WS", destination, "FAIL", None, error, elapsed))
                    continue
                status = str((reply or {}).get("status", "")).upper()
                error_code = (reply or {}).get("errorCode")
                if status == "OK" and not error_code:
                    runner.emit(Check(cid, name, "WS", destination, "PASS", 101, summarise(reply), elapsed))
                else:
                    runner.emit(
                        Check(cid, name, "WS", destination, "FAIL", 101, f"{status} {error_code or ''}", elapsed)
                    )
    except Exception as exc:  # noqa: BLE001
        for cid, name, destination, _ in remaining:
            runner.emit(Check(cid, name, "WS", destination, "FAIL", None, f"connect failed: {exc}", 0.0))


# --------------------------------------------------------------------------- #
# Main test flow
# --------------------------------------------------------------------------- #

def main() -> int:
    parser = argparse.ArgumentParser(description="Test every Capital.com public API action.")
    parser.add_argument("--env-file", help="env file with CAPITAL_* keys (default: project .env)")
    parser.add_argument("--base-url", help="override REST base URL")
    parser.add_argument("--live", action="store_true", help="use the live base URL")
    parser.add_argument("--read-only", action="store_true", help="skip all account-changing calls")
    parser.add_argument("--allow-live-writes", action="store_true", help="allow writes on a live account")
    parser.add_argument(
        "--topup-amount", type=float, default=1.0,
        help="demo-only amount to add and then remove (default: 0, skips top-up test)",
    )
    parser.add_argument("--report", help="JSON report path (default: logs/capital_api_test_<ts>.json)")
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args()

    env = resolve_config(args)
    base_url = env["_BASE_URL"]
    api_key = env.get("CAPITAL_API_KEY", "")
    identifier = env.get("CAPITAL_IDENTIFIER", "")
    password = env.get("CAPITAL_API_PASSWORD", "")
    if not (api_key and identifier and password):
        sys.exit("CAPITAL_API_KEY, CAPITAL_IDENTIFIER and CAPITAL_API_PASSWORD must all be set.")

    client = CapitalClient(
        base_url,
        api_key,
        identifier,
        password,
        timeout=args.timeout,
        read_only=args.read_only,
        allow_live_writes=args.allow_live_writes,
    )
    runner = Runner()

    print("Capital.com API self-test")
    print(f"  env file : {env['_ENV_FILE']}")
    print(f"  base url : {base_url} {'(demo)' if client.is_demo else '(LIVE)'}")
    print("  api key  : configured (hidden)")
    print("  login    : configured (hidden)")
    print(f"  mode     : {env['_BOT_MODE']} ({'read-only' if args.read_only or (not client.is_demo and not args.allow_live_writes) else 'writes enabled'})")
    print()

    epic = ""
    size = 1.0
    decimals = 2
    bid: float | None = None
    offer: float | None = None
    position_id: str | None = None
    position_ref: str | None = None
    order_id: str | None = None
    order_ref: str | None = None
    watchlist_id: str | None = None
    watchlist_test_name = ""
    watchlist_market_added = False
    original_prefs: dict[str, Any] | None = None
    orders_before: set[str] = set()
    accounts: list[dict[str, Any]] = []
    topup_applied = False
    original_account = client.account_id
    account_switched = False
    logged_out = False

    def req(method: str, path: str, **kwargs: Any) -> Callable[[], HttpResult]:
        return lambda: client.request(method, path, **kwargs)

    def writes_guard(what: str) -> str | None:
        allowed, reason = client.writes_allowed()
        if not allowed:
            return f"{what} blocked: {reason}"
        return None

    # --- 1. General ------------------------------------------------------- #
    runner.run("1", "Server time", "GET", "/api/v1/time", req("GET", "/api/v1/time", auth=False))

    # --- 2. Session ------------------------------------------------------- #
    runner.run(
        "3",
        "Encryption key",
        "GET",
        "/api/v1/session/encryptionKey",
        req("GET", "/api/v1/session/encryptionKey", auth=False),
    )

    def do_login() -> HttpResult:
        status, data, error = client.login()
        return HttpResult(status, data, error)

    login = runner.run("4", "Create session", "POST", "/api/v1/session", do_login)
    original_account = client.account_id
    if login.status != 200:
        print("\nLogin failed; the remaining authenticated checks cannot run.")
        print(f"Response: {summarise(login.data, 300) or login.error}")
        ensure_action_plan(runner, "login failed")
        print()
        print_table(runner.checks)
        print_summary(runner.checks, client)
        write_report(runner, args, env)
        return 2

    runner.run("2", "Ping", "GET", "/api/v1/ping", req("GET", "/api/v1/ping"))
    runner.run("5", "Session details", "GET", "/api/v1/session", req("GET", "/api/v1/session"))

    # --- 3. Accounts ------------------------------------------------------ #
    acc = runner.run("6", "All accounts", "GET", "/api/v1/accounts", req("GET", "/api/v1/accounts"))
    if acc.status == 200 and isinstance(acc.data, dict):
        accounts = acc.data.get("accounts") or []

    prefs = runner.run(
        "7", "Account preferences", "GET", "/api/v1/accounts/preferences", req("GET", "/api/v1/accounts/preferences")
    )
    if prefs.status == 200 and isinstance(prefs.data, dict):
        original_prefs = prefs.data

    history_from = iso(now_utc() - timedelta(hours=23))
    history_to = iso(now_utc())
    runner.run(
        "8",
        "Account activity history",
        "GET",
        "/api/v1/history/activity",
        req("GET", "/api/v1/history/activity", params={"from": history_from, "to": history_to}),
    )
    runner.run(
        "9",
        "Account transactions history",
        "GET",
        "/api/v1/history/transactions",
        req("GET", "/api/v1/history/transactions", params={"from": history_from, "to": history_to}),
    )

    # --- 4. Markets ------------------------------------------------------- #
    nav = runner.run(
        "10", "Market navigation", "GET", "/api/v1/marketnavigation", req("GET", "/api/v1/marketnavigation")
    )
    node_id = ""
    if nav.status == 200 and isinstance(nav.data, dict):
        nodes = nav.data.get("nodes") or []
        if nodes and isinstance(nodes[0], dict):
            node_id = str(nodes[0].get("id", ""))
    runner.run(
        "11",
        "Navigation sub-nodes",
        "GET",
        "/api/v1/marketnavigation/{nodeId}",
        req("GET", f"/api/v1/marketnavigation/{node_id}"),
        skip_reason=None if node_id else "no nodeId returned by market navigation",
    )

    runner.run(
        "12",
        "Markets by searchTerm",
        "GET",
        "/api/v1/markets?searchTerm=gold",
        req("GET", "/api/v1/markets", params={"searchTerm": "gold"}),
    )

    picked = pick_market(client)
    epic = str((picked or {}).get("epic", ""))
    runner.run(
        "13",
        "Markets by epics",
        "GET",
        "/api/v1/markets?epics=...",
        req("GET", "/api/v1/markets", params={"epics": ",".join(filter(None, [epic, "SILVER", "EURUSD"]))}),
    )

    def all_markets() -> HttpResult:
        result = client.request("GET", "/api/v1/markets")
        if result.status == 200 and isinstance(result.data, dict):
            markets = result.data.get("markets") or []
            return HttpResult(200, {"count": len(markets)})
        return result

    runner.run("14", "All markets", "GET", "/api/v1/markets", all_markets)

    details: dict[str, Any] = {}
    if epic:
        details = market_details(client, epic)
    runner.run(
        "15",
        "Single market details",
        "GET",
        f"/api/v1/markets/{epic or 'SILVER'}",
        req("GET", f"/api/v1/markets/{epic or 'SILVER'}"),
    )

    if details:
        size, _ = deal_size_rules(details)
        decimals = price_decimals(details)
        bid, _ = market_price(details)

    # --- 5. Prices -------------------------------------------------------- #
    runner.run(
        "16",
        "Historical prices (default)",
        "GET",
        "/api/v1/prices/{epic}",
        req("GET", f"/api/v1/prices/{epic or 'SILVER'}"),
    )
    runner.run(
        "17",
        "Historical prices (HOUR, max/from/to)",
        "GET",
        "/api/v1/prices/{epic}?resolution=HOUR",
        req(
            "GET",
            f"/api/v1/prices/{epic or 'SILVER'}",
            params={
                "resolution": "HOUR",
                "max": 24,
                "from": iso(now_utc() - timedelta(hours=23)),
                "to": iso(now_utc()),
            },
        ),
    )

    # --- 6. Client sentiment --------------------------------------------- #
    runner.run(
        "18",
        "Client sentiment (batch)",
        "GET",
        "/api/v1/clientsentiment",
        req("GET", "/api/v1/clientsentiment", params={"marketIds": ",".join(filter(None, [epic, "SILVER"]))}),
    )
    runner.run(
        "19",
        "Client sentiment (single)",
        "GET",
        "/api/v1/clientsentiment/{marketId}",
        req("GET", f"/api/v1/clientsentiment/{epic or 'SILVER'}"),
    )

    # --- 7. Watchlists ---------------------------------------------------- #
    runner.run("20", "All watchlists", "GET", "/api/v1/watchlists", req("GET", "/api/v1/watchlists"))

    guard = writes_guard("create watchlist")

    def create_watchlist() -> HttpResult:
        nonlocal watchlist_id, watchlist_test_name
        watchlist_test_name = f"apitest-{now_utc().strftime('%H%M%S%f')}"
        result = client.request("POST", "/api/v1/watchlists", body={"name": watchlist_test_name})
        if result.status == 200 and isinstance(result.data, dict):
            watchlist_id = str(result.data.get("watchlistId") or "")
        return result

    runner.run(
        "21",
        "Create watchlist",
        "POST",
        "/api/v1/watchlists",
        create_watchlist,
        skip_reason=guard,
    )
    if not watchlist_id and watchlist_test_name and not guard:
        # Recover only the unique ID generated in this run; never touch an
        # existing user's watchlist if the create response omitted its ID.
        listing = client.request("GET", "/api/v1/watchlists")
        if listing.status == 200 and isinstance(listing.data, dict):
            for item in listing.data.get("watchlists") or []:
                if isinstance(item, dict) and item.get("name") == watchlist_test_name:
                    watchlist_id = str(item.get("id") or item.get("watchlistId") or "") or None
                    break

    runner.run(
        "22",
        "Single watchlist",
        "GET",
        "/api/v1/watchlists/{watchlistId}",
        req("GET", f"/api/v1/watchlists/{watchlist_id}"),
        skip_reason=None if watchlist_id else "no watchlistId (watchlist was not created)",
    )

    def add_to_watchlist() -> HttpResult:
        nonlocal watchlist_market_added
        result = client.request(
            "PUT", f"/api/v1/watchlists/{watchlist_id}", body={"epic": epic or "SILVER"}
        )
        watchlist_market_added = result.status == 200
        return result

    runner.run(
        "23",
        "Add market to watchlist",
        "PUT",
        "/api/v1/watchlists/{watchlistId}",
        add_to_watchlist,
        skip_reason=guard or (None if watchlist_id else "no watchlistId available"),
    )

    runner.run(
        "24",
        "Remove market from watchlist",
        "DELETE",
        "/api/v1/watchlists/{watchlistId}/{epic}",
        req("DELETE", f"/api/v1/watchlists/{watchlist_id}/{epic or 'SILVER'}"),
        skip_reason=guard or (None if watchlist_id and watchlist_market_added else "market was not added to this run's watchlist"),
    )

    def delete_watchlist() -> HttpResult:
        nonlocal watchlist_id
        result = client.request("DELETE", f"/api/v1/watchlists/{watchlist_id}")
        if result.status == 200:
            watchlist_id = None
        return result

    runner.run(
        "25",
        "Delete watchlist",
        "DELETE",
        "/api/v1/watchlists/{watchlistId}",
        delete_watchlist,
        expect=(200, 404),
        skip_reason=guard or (None if watchlist_id else "no watchlistId available"),
    )

    # --- 8. WebSocket ----------------------------------------------------- #
    if client.ensure_session():
        print("  (session refresh before WebSocket failed)")

    async def ws_block() -> None:
        await run_ws_suite(client, epic or "SILVER", runner)

    asyncio.run(ws_block())

    # --- 9. Positions ----------------------------------------------------- #
    runner.run("31", "All positions", "GET", "/api/v1/positions", req("GET", "/api/v1/positions"))

    guard = writes_guard("open position")

    def open_position() -> HttpResult:
        nonlocal position_id, position_ref
        body: dict[str, Any] = {"epic": epic or "SILVER", "direction": "BUY", "size": size}
        if bid is not None and bid > 0:
            stop = round(bid * 0.90, decimals)
            body.update({"stopLevel": stop, "profitLevel": round(bid * 1.10, decimals)})
        result = client.request("POST", "/api/v1/positions", body=body, order=True)
        if result.status == 200 and isinstance(result.data, dict):
            position_ref = str(result.data.get("dealReference") or "")
        return result

    runner.run("32", "Create position", "POST", "/api/v1/positions", open_position, skip_reason=guard)

    if position_ref:
        conf = client.confirm(position_ref)
        runner.emit(
            Check(
                "33",
                "Position confirmation",
                "GET",
                "/api/v1/confirms/{dealReference}",
                runner.classify(conf.status, (200,)),
                conf.status,
                summarise(conf.data),
                0.0,
            )
        )
        if conf.status == 200 and isinstance(conf.data, dict):
            position_id = opened_position_id(conf.data)
        if position_id:
            # Only mutate a deal that this run actually opened. Never fall back
            # to an unrelated existing position of the account.
            listing = client.request("GET", "/api/v1/positions")
            if listing.status == 200 and isinstance(listing.data, dict):
                known = {
                    str((item.get("position") or {}).get("dealId"))
                    for item in listing.data.get("positions", [])
                    if isinstance(item, dict)
                }
                if position_id not in known:
                    print(f"  warning: confirmed position {position_id} is not in the open positions list")
                    position_id = None
    elif guard:
        runner.emit(Check("33", "Position confirmation", "GET", "/api/v1/confirms/{dealReference}", "SKIP", None, guard, 0.0))
    else:
        runner.emit(
            Check("33", "Position confirmation", "GET", "/api/v1/confirms/{dealReference}", "SKIP", None,
                  "no dealReference returned by position create", 0.0)
        )

    runner.run(
        "34",
        "Single position",
        "GET",
        "/api/v1/positions/{dealId}",
        req("GET", f"/api/v1/positions/{position_id or '00000000-0000-0000-0000-000000000000'}"),
        skip_reason=None if position_id else "no dealId (position was not created)",
    )

    def update_position() -> HttpResult:
        body: dict[str, Any] = {}
        if bid is not None and bid > 0:
            body = {"stopLevel": round(bid * 0.88, decimals), "profitLevel": round(bid * 1.12, decimals)}
        else:
            body = {"stopAmount": 1, "profitAmount": 2}
        return client.request("PUT", f"/api/v1/positions/{position_id}", body=body, order=True)

    runner.run(
        "35",
        "Update position (stop/take profit)",
        "PUT",
        "/api/v1/positions/{dealId}",
        update_position,
        skip_reason=guard or (None if position_id else "no dealId (position was not created)"),
    )

    def close_position() -> HttpResult:
        nonlocal position_id
        result = client.request("DELETE", f"/api/v1/positions/{position_id}", order=True)
        if result.status == 200:
            listing = client.request("GET", "/api/v1/positions")
            still_open = False
            if listing.status == 200 and isinstance(listing.data, dict):
                still_open = any(
                    str((item.get("position") or {}).get("dealId")) == position_id
                    for item in listing.data.get("positions", [])
                    if isinstance(item, dict)
                )
            if not still_open:
                position_id = None
            else:
                print(f"  warning: position {position_id} is still open after DELETE; cleanup will retry")
        return result

    runner.run(
        "36",
        "Close position",
        "DELETE",
        "/api/v1/positions/{dealId}",
        close_position,
        skip_reason=guard or (None if position_id else "no dealId (position was not created)"),
    )

    # --- 10. Working orders ---------------------------------------------- #
    orders = runner.run("37", "All working orders", "GET", "/api/v1/workingorders", req("GET", "/api/v1/workingorders"))
    if orders.status == 200 and isinstance(orders.data, dict):
        for item in orders.data.get("workingOrders") or []:
            data = (item or {}).get("workingOrderData") or {}
            deal_id = str(data.get("dealId") or "")
            if deal_id:
                orders_before.add(deal_id)

    guard = writes_guard("create working order")
    order_level = round((bid or 100.0) * 0.90, decimals) if bid else None

    def create_order() -> HttpResult:
        nonlocal order_ref
        body: dict[str, Any] = {
            "epic": epic or "SILVER",
            "direction": "BUY",
            "size": size,
            "level": order_level,
            "type": "LIMIT",
        }
        result = client.request("POST", "/api/v1/workingorders", body=body, order=True)
        if result.status == 200 and isinstance(result.data, dict):
            order_ref = str(result.data.get("dealReference") or "")
        return result

    runner.run(
        "38",
        "Create working order (LIMIT)",
        "POST",
        "/api/v1/workingorders",
        create_order,
        skip_reason=guard or (None if order_level else "no bid price for a limit level"),
    )

    if order_ref:
        conf = client.confirm(order_ref)
        runner.emit(
            Check(
                "39",
                "Working order confirmation",
                "GET",
                "/api/v1/confirms/{dealReference}",
                runner.classify(conf.status, (200,)),
                conf.status,
                summarise(conf.data),
                0.0,
            )
        )
        if conf.status == 200 and isinstance(conf.data, dict):
            order_id = str(conf.data.get("dealId") or "") or None
    else:
        runner.emit(
            Check("39", "Working order confirmation", "GET", "/api/v1/confirms/{dealReference}", "SKIP", None,
                  "no dealReference (order was not created)", 0.0)
        )

    if not order_id and order_ref and order_ref.startswith("o_"):
        # Confirmation did not give a usable id. Only accept a single order
        # that appeared after the snapshot, so an existing user order can
        # never be modified or deleted by mistake.
        listing = client.request("GET", "/api/v1/workingorders")
        fresh = []
        if listing.status == 200 and isinstance(listing.data, dict):
            for item in listing.data.get("workingOrders") or []:
                data = (item or {}).get("workingOrderData") or {}
                deal_id = str(data.get("dealId") or "")
                if deal_id and deal_id not in orders_before and data.get("epic") == epic:
                    fresh.append(deal_id)
        if len(fresh) == 1:
            order_id = fresh[0]
            print(f"  recovered this run's working order id: {order_id}")
        elif len(fresh) > 1:
            print(f"  warning: {len(fresh)} new orders found; not guessing which one to change")

    def update_order() -> HttpResult:
        new_level = round((order_level or 100.0) * 0.98, decimals)
        return client.request(
            "PUT", f"/api/v1/workingorders/{order_id}", body={"level": new_level}, order=True
        )

    runner.run(
        "40",
        "Update working order",
        "PUT",
        "/api/v1/workingorders/{dealId}",
        update_order,
        skip_reason=guard or (None if order_id else "no dealId (order was not created)"),
    )

    def delete_order() -> HttpResult:
        nonlocal order_id
        result = client.request("DELETE", f"/api/v1/workingorders/{order_id}", order=True)
        if result.status == 200:
            order_id = None
        return result

    runner.run(
        "41",
        "Delete working order",
        "DELETE",
        "/api/v1/workingorders/{dealId}",
        delete_order,
        skip_reason=guard or (None if order_id else "no dealId (order was not created)"),
    )

    # --- 11. Account settings and demo top-up ---------------------------- #
    def update_preferences() -> HttpResult:
        body: dict[str, Any] = {}
        if original_prefs:
            leverages = original_prefs.get("leverages")
            if isinstance(leverages, dict):
                current = {
                    key: value["current"]
                    for key, value in leverages.items()
                    if isinstance(value, dict) and isinstance(value.get("current"), (int, float))
                }
                if current:
                    body["leverages"] = current
            if "hedgingMode" in original_prefs:
                body["hedgingMode"] = bool(original_prefs["hedgingMode"])
        if not body:
            return HttpResult(0, None, "original preferences unavailable; refusing to change unknown account settings")
        return client.request("PUT", "/api/v1/accounts/preferences", body=body)

    runner.run(
        "42",
        "Update account preferences",
        "PUT",
        "/api/v1/accounts/preferences",
        update_preferences,
        skip_reason=writes_guard("update preferences"),
    )

    topup_amount = abs(float(args.topup_amount))
    if topup_amount > 400000:
        sys.exit("--topup-amount must be between 0 and 400000.")
    topup_guard = writes_guard("demo top-up") or (None if client.is_demo else "topUp is demo-only")

    def topup_roundtrip() -> HttpResult:
        nonlocal topup_applied
        credit = client.request("POST", "/api/v1/accounts/topUp", body={"amount": topup_amount})
        if credit.status != 200:
            return credit
        topup_applied = True
        debit = client.request("POST", "/api/v1/accounts/topUp", body={"amount": -topup_amount})
        if debit.status != 200:
            detail = f"credit worked but restoring -{topup_amount:g} failed: {summarise(debit.data)}"
            return HttpResult(debit.status, {"credit": credit.data, "debit": debit.data}, detail)
        topup_applied = False
        return HttpResult(200, {"credit": credit.data, "debit": debit.data})

    runner.run(
        "43",
        "Demo balance top-up (+ then -)",
        "POST",
        "/api/v1/accounts/topUp",
        topup_roundtrip,
        skip_reason=topup_guard or (None if topup_amount else "top-up disabled (--topup-amount 0)"),
    )

    # Cleanup while still on the original account, before any switch.
    cleanup(client, {"position_id": position_id, "order_id": order_id, "watchlist_id": watchlist_id})

    # --- 12. Account switch ---------------------------------------------- #
    other_accounts = [a for a in accounts if str(a.get("accountId")) != str(client.account_id)]
    switch_guard = writes_guard("switch active account")
    if not client.is_demo:
        switch_guard = switch_guard or "live host: account switch is not tested"

    def switch_account() -> HttpResult:
        nonlocal account_switched
        result = client.request("PUT", "/api/v1/session", body={"accountId": other_accounts[0].get("accountId")})
        if result.status == 200:
            account_switched = True
            client.account_id = str(other_accounts[0].get("accountId") or "") or client.account_id
        return result

    runner.run(
        "44",
        "Switch active account",
        "PUT",
        "/api/v1/session",
        switch_account,
        skip_reason=switch_guard
        or (None if other_accounts else "only one financial account is available")
        or (None if client.account_id else "current accountId is unknown (unsafe to restore)"),
    )

    if account_switched and original_account:
        restore = client.request("PUT", "/api/v1/session", body={"accountId": original_account})
        if restore.status == 200:
            client.account_id = original_account
            session_info = client.request("GET", "/api/v1/session")
            if session_info.status == 200 and isinstance(session_info.data, dict):
                active = str(session_info.data.get("accountId") or "")
                if active:
                    client.account_id = active
            account_switched = str(client.account_id) != str(original_account)
            if account_switched:
                print("  warning: restore accepted but session still reports another account")
        else:
            print(f"  warning: could not switch back to account {original_account}: {summarise(restore.data)}")
            print("  warning: session may still be on another account; no further account writes were made")
    elif account_switched:
        print("  warning: original account is unknown; cannot safely restore after account switch")

    # --- 13. Cleanup after a restored session ---------------------------- #
    if not account_switched:
        cleanup(client, {"position_id": position_id, "order_id": order_id, "watchlist_id": watchlist_id})
        if topup_applied:
            restore_topup = client.request(
                "POST", "/api/v1/accounts/topUp", body={"amount": -topup_amount}
            )
            print(f"  cleanup: restored demo top-up -> HTTP {restore_topup.status}")
            topup_applied = restore_topup.status != 200

    # --- 14. Session logout ---------------------------------------------- #
    def logout() -> HttpResult:
        nonlocal logged_out
        result = client.request("DELETE", "/api/v1/session")
        logged_out = result.status == 200
        return result

    runner.run("45", "Log out session", "DELETE", "/api/v1/session", logout)

    # --------------------------------------------------------------------- #
    ensure_action_plan(runner)
    print()
    print_table(runner.checks)
    print_summary(runner.checks, client)
    write_report(runner, args, env)

    failures = [c for c in runner.checks if c.result == "FAIL"]
    return 1 if failures else 0


def ensure_action_plan(runner: Runner, reason: str = "not executed by this run") -> None:
    """Emit a SKIP row for any documented action the run did not reach."""
    covered = {check.cid for check in runner.checks}
    for cid, name, method, path in ACTION_PLAN:
        if cid not in covered:
            runner.emit(Check(cid, name, method, path, "SKIP", None, reason, 0.0))


def cleanup(client: CapitalClient, resources: dict[str, str | None]) -> None:
    """Best-effort cleanup so a test run leaves no demo position/order/watchlist behind."""
    allowed, _ = client.writes_allowed()
    if not allowed or not client.cst:
        return
    if resources.get("position_id"):
        result = client.request("DELETE", f"/api/v1/positions/{resources['position_id']}", order=True)
        print(f"  cleanup: closed leftover position -> HTTP {result.status}")
    if resources.get("order_id"):
        result = client.request("DELETE", f"/api/v1/workingorders/{resources['order_id']}", order=True)
        print(f"  cleanup: deleted leftover working order -> HTTP {result.status}")
    if resources.get("watchlist_id"):
        result = client.request("DELETE", f"/api/v1/watchlists/{resources['watchlist_id']}")
        print(f"  cleanup: deleted leftover watchlist -> HTTP {result.status}")


def print_table(checks: list[Check]) -> None:
    print("=" * 118)
    print(f"{'#':>3}  {'RESULT':<7}{'METHOD':<7}{'PATH':<44}{'HTTP':>5}  {'CHECK':<34}DETAIL")
    print("-" * 118)
    for index, check in enumerate(sorted(checks, key=lambda item: int(item.cid)), 1):
        detail = check.detail.replace("\n", " ")[:52]
        print(
            f"{index:>3}  {check.result:<7}{check.method:<7}{check.path[:43]:<44}"
            f"{(check.http if check.http is not None else '-'):>5}  {check.name[:33]:<34}{detail}"
        )
    print("=" * 118)


def print_summary(checks: list[Check], client: CapitalClient) -> None:
    counts: dict[str, int] = {}
    for check in checks:
        counts[check.result] = counts.get(check.result, 0) + 1
    total = len(checks)
    parts = ", ".join(f"{key}={value}" for key, value in sorted(counts.items()))
    print(f"Total actions: {total} | {parts} | HTTP requests: {client.request_count}")
    rejected = [c for c in checks if c.result == "REJECT"]
    if rejected:
        print("Rejected by the API (endpoint exists, request was not accepted):")
        for check in rejected:
            print(f"  - {check.method} {check.path}: {check.detail[:120]}")


def write_report(runner: Runner, args: argparse.Namespace, env: dict[str, str]) -> None:
    stamp = now_utc().strftime("%Y%m%d_%H%M%S")
    path = Path(args.report) if args.report else Path("logs") / f"capital_api_test_{stamp}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": now_utc().isoformat() + "Z",
        "base_url": env["_BASE_URL"],
        "env_file": env["_ENV_FILE"],
        "read_only": bool(args.read_only),
        "checks": [check.__dict__ for check in sorted(runner.checks, key=lambda item: int(item.cid))],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Report: {path}")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nInterrupted.")
        raise SystemExit(130)

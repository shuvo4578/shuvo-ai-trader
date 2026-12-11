"""Low-level Capital.com REST API client with session, throttle, and retry."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

import requests

from config.settings import AppConfig

from .errors import (
    CapitalAPIError,
    RateLimitError,
    SessionExpiredError,
    sanitize_error_message,
)

logger = logging.getLogger(__name__)

# Session tokens expire after 10 min inactivity; ping at 8 min to stay alive
_SESSION_PING_INTERVAL = 8 * 60  # seconds
_MIN_REQUEST_GAP = 0.1  # 10 req/sec → 100 ms between requests
_MAX_RETRIES = 3
_RETRY_BACKOFF_BASE = 1.0  # seconds; doubles each retry
_DEFAULT_TIMEOUT = 15  # HTTP timeout in seconds


class CapitalClient:
    """Manages Capital.com REST API sessions with auto-ping and throttle."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self._session = requests.Session()
        self._cst: str = ""
        self._security_token: str = ""
        self._logged_in = False
        self._transitioning = False
        self._transition_owner: int | None = None
        self._active_requests = 0
        self._transition_condition = threading.Condition(threading.RLock())
        self._bound_environment: str | None = None
        self._bound_account_id: str | None = None
        self._account_binding_verified = False
        self._last_request_time = 0.0
        self._last_login_time = 0.0
        self._lock = threading.Lock()
        self._auth_lock = threading.RLock()

    @property
    def bound_environment(self) -> str | None:
        with self._transition_condition:
            return self._bound_environment

    @property
    def bound_account_id(self) -> str | None:
        with self._transition_condition:
            return self._bound_account_id

    def bind_verified_account(self, environment: str, account_id: str) -> None:
        """Bind this process to one verified account/environment until a transition."""
        env = str(environment or "").strip().lower()
        account = str(account_id or "").strip()
        if not env or not account:
            raise CapitalAPIError("Verified account binding requires environment and account ID", endpoint="account_binding")
        with self._transition_condition:
            if self._bound_environment is not None and (
                self._bound_environment != env or self._bound_account_id != account
            ):
                raise CapitalAPIError(
                    "Connected Capital.com account differs from the process binding; restart is required",
                    endpoint="account_binding",
                )
            self._bound_environment = env
            self._bound_account_id = account
            self._account_binding_verified = True

    def clear_account_binding(self) -> None:
        with self._transition_condition:
            self._bound_environment = None
            self._bound_account_id = None
            self._account_binding_verified = False

    def _enter_request(self) -> None:
        with self._transition_condition:
            owner = threading.get_ident()
            if self._transitioning and self._transition_owner != owner:
                raise CapitalAPIError("Mode transition in progress; broker request blocked", endpoint="broker_request")
            self._active_requests += 1

    def _leave_request(self) -> None:
        with self._transition_condition:
            self._active_requests = max(0, self._active_requests - 1)
            self._transition_condition.notify_all()

    def _transition_request_allowed(self) -> bool:
        with self._transition_condition:
            return not self._transitioning or self._transition_owner == threading.get_ident()

    def claim_transition(self) -> None:
        """Assign the transition broker-request permission to the rebind thread."""
        with self._transition_condition:
            if not self._transitioning:
                raise CapitalAPIError("No mode transition is active", endpoint="mode_transition")
            owner = self._transition_owner
            current = threading.get_ident()
            if owner is not None and owner != current:
                raise CapitalAPIError("Mode transition is owned by another thread", endpoint="mode_transition")
            self._transition_owner = current

    # ------------------------------------------------------------------
    # Header helpers
    # ------------------------------------------------------------------

    def _headers(self, auth: bool = True) -> dict[str, str]:
        """Build Capital.com request headers.

        Always includes X-CAP-API-KEY.
        auth=True adds CST and X-SECURITY-TOKEN for authenticated calls.
        """
        hdrs: dict[str, str] = {
            "X-CAP-API-KEY": self.config.capital_api_key,
            "Content-Type": "application/json",
        }
        if auth and self._cst and self._security_token:
            hdrs["CST"] = self._cst
            hdrs["X-SECURITY-TOKEN"] = self._security_token
        return hdrs

    # ------------------------------------------------------------------
    # Rate limiting
    # ------------------------------------------------------------------

    def _throttle(self) -> None:
        """Enforce minimum gap between consecutive requests (client-side)."""
        with self._lock:
            now = time.monotonic()
            elapsed = now - self._last_request_time
            if elapsed < _MIN_REQUEST_GAP:
                time.sleep(_MIN_REQUEST_GAP - elapsed)
            self._last_request_time = time.monotonic()

    # ------------------------------------------------------------------
    # Core request with retry / re-login
    # ------------------------------------------------------------------

    @staticmethod
    def _is_non_idempotent(method: str, path: str) -> bool:
        """Order-creating calls must never be retried blindly after an ambiguous failure."""
        upper = method.upper()
        return (
            (upper == "POST" and path.rstrip("/").endswith(("/positions", "/workingorders")))
            or (upper == "DELETE" and "/positions/" in path)
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        auth: bool = True,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float = _DEFAULT_TIMEOUT,
    ) -> requests.Response:
        """Run one broker request under the transition barrier."""
        self._enter_request()
        try:
            return self._request_impl(
                method,
                path,
                auth=auth,
                params=params,
                json_body=json_body,
                timeout=timeout,
            )
        finally:
            self._leave_request()

    def _request_impl(
        self,
        method: str,
        path: str,
        *,
        auth: bool = True,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float = _DEFAULT_TIMEOUT,
    ) -> requests.Response:
        """Send an HTTP request after the transition barrier has admitted it."""
        if self._transitioning and self._transition_owner != threading.get_ident():
            raise CapitalAPIError("Mode transition in progress; broker request blocked", endpoint=f"{method} {path}")

        """Send an HTTP request to the Capital.com API.

        Handles:
        - 401 → automatic re-login then retry once
        - 429 → exponential backoff up to _MAX_RETRIES
        - Non-idempotent order calls: no blind retry on ambiguous failure
        - Never logs tokens, passwords, or API keys.
        """
        url = f"{self.config.capital_base_url}{path}"
        retry_safe = not self._is_non_idempotent(method, path)

        for attempt in range(1, _MAX_RETRIES + 1):
            self._throttle()

            try:
                resp = self._session.request(
                    method,
                    url,
                    headers=self._headers(auth=auth),
                    params=params,
                    json=json_body,
                    timeout=timeout,
                )
            except requests.RequestException as exc:
                logger.error("Network error on %s %s (attempt %d): %s", method, path, attempt, exc)
                if attempt == _MAX_RETRIES or not retry_safe:
                    raise CapitalAPIError(
                        f"Network error after {attempt} attempt(s); outcome uncertain",
                        endpoint=f"{method} {path}",
                    ) from exc
                time.sleep(_RETRY_BACKOFF_BASE * (2 ** (attempt - 1)))
                continue

            # --- Session expired (401) ---
            if resp.status_code == 401 and auth:
                logger.info("Session expired on %s %s — re-authenticating", method, path)
                self._cst = ""
                self._security_token = ""
                self._logged_in = False
                try:
                    self.login()
                except CapitalAPIError:
                    raise SessionExpiredError(
                        "Re-login failed after session expiry",
                        status_code=401,
                        endpoint=f"{method} {path}",
                    )
                # Retry the original request once after re-login
                self._throttle()
                resp = self._session.request(
                    method,
                    url,
                    headers=self._headers(auth=True),
                    params=params,
                    json=json_body,
                    timeout=timeout,
                )
                if resp.status_code == 401:
                    raise SessionExpiredError(
                        "Session still expired after re-login",
                        status_code=401,
                        endpoint=f"{method} {path}",
                    )

            # --- Rate limited (429) ---
            if resp.status_code == 429:
                retry_after = float(resp.headers.get("Retry-After", _RETRY_BACKOFF_BASE * (2 ** attempt)))
                logger.warning("Rate limited on %s %s, retry in %.1fs", method, path, retry_after)
                if attempt == _MAX_RETRIES:
                    raise RateLimitError(
                        "Rate limit exceeded after retries",
                        status_code=429,
                        endpoint=f"{method} {path}",
                    )
                time.sleep(retry_after)
                continue

            # --- Server errors (5xx) ---
            if resp.status_code >= 500:
                logger.warning("Server error %d on %s %s (attempt %d)", resp.status_code, method, path, attempt)
                if attempt == _MAX_RETRIES or not retry_safe:
                    body = sanitize_error_message(resp.text[:300] if resp.text else "(empty body)")
                    raise CapitalAPIError(
                        f"Server error (outcome may be unknown for order calls): {body}",
                        status_code=resp.status_code,
                        endpoint=f"{method} {path}",
                    )
                time.sleep(_RETRY_BACKOFF_BASE * (2 ** (attempt - 1)))
                continue

            # --- Client errors (4xx, non-401/429) ---
            if resp.status_code >= 400:
                body = sanitize_error_message(resp.text[:500] if resp.text else "(empty body)")
                error_code = None
                try:
                    err_data = resp.json()
                    error_code = err_data.get("errorCode")
                except Exception:
                    pass
                raise CapitalAPIError(
                    body,
                    status_code=resp.status_code,
                    endpoint=f"{method} {path}",
                    error_code=error_code,
                )

            return resp

        # Should not reach here, but safeguard
        raise CapitalAPIError("Request failed after all retries", endpoint=f"{method} {path}")

    # ------------------------------------------------------------------
    # Session lifecycle
    # ------------------------------------------------------------------

    def login(self) -> dict[str, Any]:
        """Authenticate while participating in the mode-transition barrier."""
        with self._auth_lock:
            self._enter_request()
            try:
                return self._login_impl()
            finally:
                self._leave_request()

    def _login_impl(self) -> dict[str, Any]:
        """Authenticate via POST /api/v1/session.

        Stores CST and X-SECURITY-TOKEN from response headers.
        Returns the response JSON (account info).
        """
        if not self._transition_request_allowed():
            raise CapitalAPIError("Mode transition in progress; login blocked", endpoint="POST /api/v1/session")
        logger.info("Logging in to Capital.com (%s)", self.config.capital_base_url)

        # Rate limit: max 1 login request per second
        now = time.monotonic()
        since_last = now - self._last_login_time
        if since_last < 1.0:
            time.sleep(1.0 - since_last)

        url = f"{self.config.capital_base_url}/api/v1/session"
        self._throttle()

        resp = self._session.post(
            url,
            headers={
                "X-CAP-API-KEY": self.config.capital_api_key,
                "Content-Type": "application/json",
            },
            json={
                "identifier": self.config.capital_identifier,
                "password": self.config.capital_api_password,
                "encryptedPassword": False,
            },
            timeout=_DEFAULT_TIMEOUT,
        )

        self._last_login_time = time.monotonic()

        if resp.status_code != 200:
            body = sanitize_error_message(resp.text[:300] if resp.text else "(empty body)")
            error_code = None
            try:
                error_code = resp.json().get("errorCode")
            except Exception:
                pass
            raise CapitalAPIError(
                f"Login failed: {body}",
                status_code=resp.status_code,
                endpoint="POST /api/v1/session",
                error_code=error_code,
            )

        self._cst = resp.headers.get("CST", "")
        self._security_token = resp.headers.get("X-SECURITY-TOKEN", "")

        if not self._cst or not self._security_token:
            raise CapitalAPIError(
                "Login succeeded but missing CST or X-SECURITY-TOKEN in response headers",
                status_code=resp.status_code,
                endpoint="POST /api/v1/session",
            )

        self._logged_in = True
        self._last_request_time = time.monotonic()
        # Account identity is bound only after verify_account_environment reads the
        # account list and preferences; login alone is not sufficient.
        logger.info("Successfully authenticated with Capital.com")

        return resp.json()  # type: ignore[no-any-return]

    def begin_mode_transition(self, wait_timeout: float = 20.0) -> None:
        """Block new broker calls and wait for admitted calls to finish."""
        deadline = time.monotonic() + max(0.0, float(wait_timeout))
        with self._transition_condition:
            self._transitioning = True
            self._transition_owner = None
            while self._active_requests > 0 and time.monotonic() < deadline:
                self._transition_condition.wait(timeout=max(0.01, deadline - time.monotonic()))
            if self._active_requests > 0:
                self._transitioning = False
                raise CapitalAPIError("Cannot switch mode while a broker request is still in flight", endpoint="mode_transition")

    def finish_mode_transition(self) -> None:
        with self._transition_condition:
            self._transitioning = False
            self._transition_owner = None
            self._transition_condition.notify_all()

    def transition_active(self) -> bool:
        with self._transition_condition:
            return self._transitioning

    def clear_session(self) -> None:
        """Clear local session state without making a broker request during transition."""
        with self._transition_condition:
            self._cst = ""
            self._security_token = ""
            self._logged_in = False
            self._last_request_time = 0.0
            self._last_login_time = 0.0
            self._bound_environment = None
            self._bound_account_id = None
            self._account_binding_verified = False

    def logout(self) -> None:
        """Delete the current session, or clear it locally during a transition."""
        if self.transition_active():
            self.clear_session()
            return
        if not self._logged_in:
            return
        try:
            self._request("DELETE", "/api/v1/session")
        except CapitalAPIError:
            logger.warning("Logout request failed — session may already be closed")
        finally:
            self.clear_session()
            logger.info("Logged out from Capital.com")

    def ping(self) -> None:
        """Keep the session alive via GET /api/v1/ping."""
        self._request("GET", "/api/v1/ping")
        logger.debug("Session ping successful")

    def server_time(self) -> dict[str, Any]:
        """Fetch server time via GET /api/v1/time (no auth required)."""
        resp = self._request("GET", "/api/v1/time", auth=False)
        return resp.json()  # type: ignore[no-any-return]

    def ensure_session(self) -> None:
        """Guarantee an active session. Login if needed; ping if near expiry.

        Serialized with _auth_lock so concurrent loops never trigger duplicate
        POST /api/v1/session 429 storms.
        """
        if not self._transition_request_allowed():
            raise CapitalAPIError("Mode transition in progress; session access blocked", endpoint="ensure_session")
        if self.transition_active() and self._transition_owner != threading.get_ident():
            raise CapitalAPIError("Mode transition in progress; session access blocked", endpoint="ensure_session")

        with self._auth_lock:
            if not self._transition_request_allowed():
                raise CapitalAPIError("Mode transition in progress; session access blocked", endpoint="ensure_session")
            if not self._logged_in or not self._cst or not self._security_token:
                self.login()
                return

            # Ping if the session has been idle approaching the expiry window
            idle = time.monotonic() - self._last_request_time
            if idle >= _SESSION_PING_INTERVAL:
                try:
                    self.ping()
                except CapitalAPIError:
                    logger.info("Ping failed — attempting re-login")
                    self._logged_in = False
                    self.login()

    # ------------------------------------------------------------------
    # Convenience wrappers used by higher-level modules
    # ------------------------------------------------------------------

    def get(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        auth: bool = True,
    ) -> requests.Response:
        """Send an authenticated GET request."""
        return self._request("GET", path, auth=auth, params=params)

    def post(
        self,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        auth: bool = True,
    ) -> requests.Response:
        """Send an authenticated POST request."""
        return self._request("POST", path, auth=auth, json_body=json_body)

    def put(
        self,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        auth: bool = True,
    ) -> requests.Response:
        """Send an authenticated PUT request."""
        return self._request("PUT", path, auth=auth, json_body=json_body)

    def delete(
        self,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        auth: bool = True,
    ) -> requests.Response:
        """Send an authenticated DELETE request."""
        return self._request("DELETE", path, auth=auth, json_body=json_body)

    # ------------------------------------------------------------------
    # Properties for introspection (never expose raw token values)
    # ------------------------------------------------------------------

    @property
    def is_logged_in(self) -> bool:
        return self._logged_in

    @property
    def has_session_tokens(self) -> bool:
        return bool(self._cst and self._security_token)

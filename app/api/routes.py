"""HTTP API routes and static dashboard server (127.0.0.1:8765)."""

from __future__ import annotations

import gzip
import json
import logging
import math
import mimetypes
import secrets
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from app.api.schemas import validate_scheduler_action, validate_settings_payload
from app.api.security import check_host, check_origin, cors_headers
from app.capital.errors import sanitize_error_message
from app.runtime_config import update_mode
from app.storage.settings_store import load_runtime_settings, save_runtime_settings
from config.instruments import WATCHLIST
from config.settings import BASE_DIR


def _json_safe(value: Any) -> Any:
    """Replace NaN/Infinity with null: browsers reject them in JSON.parse."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value

log = logging.getLogger("ai_trader.api")
DASHBOARD_DIR = Path(__file__).resolve().parent.parent / "dashboard"
_CONTROL_COOKIE = "ai_trader_control"


def _persist_mode(mode: str) -> None:
    """Persist only BOT_MODE; never rewrite or expose credential values."""
    env_file = BASE_DIR / ".env"
    if not env_file.exists():
        return
    lines = env_file.read_text(encoding="utf-8").splitlines()
    replaced = False
    output: list[str] = []
    for line in lines:
        if line.startswith("BOT_MODE="):
            output.append(f"BOT_MODE={mode}")
            replaced = True
        else:
            output.append(line)
    if not replaced:
        output.append(f"BOT_MODE={mode}")
    env_file.write_text("\n".join(output) + "\n", encoding="utf-8")


def _safe_error(exc: Exception) -> str:
    return sanitize_error_message(f"{type(exc).__name__}: {exc}")[:250]


def _control_token_matches(handler: BaseHTTPRequestHandler, expected: str) -> bool:
    if not expected:
        return True
    supplied = handler.headers.get("X-AI-Trader-Control-Token", "")
    if not supplied:
        for part in (handler.headers.get("Cookie", "") or "").split(";"):
            key, sep, value = part.strip().partition("=")
            if sep and key == _CONTROL_COOKIE:
                supplied = value
                break
    return bool(supplied and secrets.compare_digest(supplied, expected))


class AppContext:
    """Shared application state passed to HTTP request handler."""

    def __init__(
        self,
        config: Any,
        capital_client: Any,
        scheduler: Any,
        ledger: Any,
        audit: Any,
        telegram: Any,
        account_cache: dict[str, Any],
        ai_client: Any = None,
        control_token: str = "",
    ) -> None:
        self.config = config
        self.capital = capital_client
        self.scheduler = scheduler
        self.ledger = ledger
        self.audit = audit
        self.telegram = telegram
        self.account_cache = account_cache
        self.ai = ai_client
        self.control_token = control_token or secrets.token_urlsafe(32)


def make_handler(ctx: AppContext) -> type[BaseHTTPRequestHandler]:
    """Create a request handler bound to application context."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(_json_safe(payload), default=str, separators=(",", ":")).encode("utf-8")
            compress = len(body) > 2048 and "gzip" in (self.headers.get("Accept-Encoding", "") or "").lower()
            if compress:
                body = gzip.compress(body, compresslevel=3)
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            if compress:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            for key, value in cors_headers(self).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def _control_allowed(self) -> bool:
            if _control_token_matches(self, ctx.control_token):
                return True
            self._send_json(403, {"error": "Control authorization required"})
            return False

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0 or length > 1_000_000:
                return {}
            parsed = json.loads(self.rfile.read(length).decode("utf-8"))
            return parsed if isinstance(parsed, dict) else {}

        def _serve_static(self, rel_path: str) -> None:
            clean = rel_path.lstrip("/") or "index.html"
            target = (DASHBOARD_DIR / clean).resolve()
            root = DASHBOARD_DIR.resolve()
            if (root not in target.parents and target != root) or not target.is_file():
                self._send_json(404, {"error": "Not found"})
                return
            mime, _ = mimetypes.guess_type(str(target))
            data = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            # Always revalidate so dashboard updates are picked up without a hard refresh.
            self.send_header("Cache-Control", "no-cache")
            if ctx.control_token:
                self.send_header("Set-Cookie", f"{_CONTROL_COOKIE}={ctx.control_token}; Path=/; SameSite=Strict")
            self.end_headers()
            self.wfile.write(data)

        def _local_request(self) -> bool:
            return check_host(self) and check_origin(self)

        def do_OPTIONS(self) -> None:
            if not self._local_request():
                self._send_json(403, {"error": "Forbidden origin"})
                return
            self.send_response(204)
            for key, value in cors_headers(self).items():
                self.send_header(key, value)
            self.end_headers()

        def do_GET(self) -> None:
            if not self._local_request():
                self._send_json(403, {"error": "Local requests only"})
                return
            path = urlparse(self.path).path
            if path == "/api/health":
                self._send_json(200, {"ok": True, "app": "AI Trader", "mode": ctx.config.bot_mode})
                return
            if path == "/api/debug":
                import os
                from config.settings import LOGS_DIR
                logs = {}
                for name in ("ai_trader.log", "debug.log", "audit.jsonl"):
                    file_path = LOGS_DIR / name
                    logs[name] = {"exists": file_path.exists(), "size_bytes": file_path.stat().st_size if file_path.exists() else 0}
                self._send_json(200, {
                    "ai": {
                        "base_url": ctx.config.openai_base_url,
                        "model": ctx.config.openai_model,
                        "api_key_configured": bool(ctx.config.openai_api_key),
                        "tool_calling_supported": getattr(ctx.ai, "supports_tool_calling", None) if ctx.ai else None,
                        "configured": bool(getattr(ctx.ai, "configured", False)),
                    },
                    "mode": ctx.config.bot_mode,
                    "environment": ctx.config.expected_environment,
                    "telegram_configured": ctx.config.telegram_configured,
                    "debug_enabled": os.getenv("DEBUG", "true").lower() in {"1", "true", "yes", "on"},
                    "scheduler": ctx.scheduler.status(),
                    "logs": logs,
                    "data_dir": str(ctx.config.data_dir),
                })
                return
            if path == "/api/logs":
                errors = ctx.audit.recent_errors(40) if hasattr(ctx.audit, "recent_errors") else []
                self._send_json(200, {
                    "errors": errors,
                    "activity": ctx.audit.recent_activity(80),
                    "cycles": ctx.audit.recent_cycles(15),
                })
                return
            query = parse_qs(urlparse(self.path).query)
            if path == "/api/candles":
                _, all_candles = ctx.scheduler.dashboard_state() if hasattr(ctx.scheduler, "dashboard_state") else ({}, {})
                instrument = str((query.get("instrument") or [""])[0]).upper()
                self._send_json(200, {"instrument": instrument, "candles": all_candles.get(instrument) or {}})
                return
            if path == "/api/state":
                dash_state, dash_candles = ctx.scheduler.dashboard_state() if hasattr(ctx.scheduler, "dashboard_state") else ({}, {})
                if query.get("lite"):
                    # Candles are large; the dashboard fetches them per instrument via /api/candles.
                    dash_candles = {}
                positions = (
                    ctx.account_cache["bot_positions"]
                    if "bot_positions" in ctx.account_cache
                    else ctx.ledger.get_open_positions()
                )
                errors = ctx.audit.recent_errors(25) if hasattr(ctx.audit, "recent_errors") else []
                self._send_json(200, {
                    "app": "AI Trader",
                    "mode": ctx.config.bot_mode,
                    "environment": ctx.config.expected_environment,
                    "trading_enabled": ctx.config.trading_enabled,
                    "scheduler": ctx.scheduler.status(),
                    "settings": load_runtime_settings(),
                    "account": ctx.account_cache,
                    "watchlist_order": list(WATCHLIST),
                    "last_cycle": {
                        key: value
                        for key, value in (ctx.scheduler.last_result or {}).items()
                        if not (query.get("lite") and key == "candles")
                    },
                    "summaries": dash_state.get("summaries", {}),
                    "watchlist": dash_state.get("watchlist", {}),
                    "costs": dash_state.get("costs", {}),
                    "news_biases": dash_state.get("news_biases", {}),
                    "entry_decisions": dash_state.get("entry_decisions", []),
                    "risk_reviews": dash_state.get("risk_reviews", []),
                    "council_meeting": dash_state.get("council_meeting", {}),
                    "management_actions": dash_state.get("management_actions", []),
                    "skipped_instruments": dash_state.get("skipped_instruments", []),
                    "candles": dash_candles,
                    "positions": positions,
                    "errors": errors,
                    "activity": ctx.audit.recent_activity(60),
                    "cycles": ctx.audit.recent_cycles(15),
                })
                return
            if path == "/api/settings":
                self._send_json(200, load_runtime_settings())
                return
            if path in {"/", "/index.html"}:
                self._serve_static("index.html")
                return
            if path.startswith("/assets/"):
                self._serve_static(path)
                return
            self._send_json(404, {"error": "Not found"})

        def do_POST(self) -> None:
            if not self._local_request():
                self._send_json(403, {"error": "Cross-origin or non-local control request blocked"})
                return
            try:
                body = self._read_json()
            except Exception:
                self._send_json(400, {"error": "Invalid JSON body"})
                return
            path = urlparse(self.path).path
            if path in {"/api/mode", "/api/scheduler", "/api/settings"} and not self._control_allowed():
                return
            if path == "/api/mode":
                self._mode(body)
                return
            if path == "/api/scheduler":
                self._scheduler(body)
                return
            if path == "/api/settings":
                self._settings(body)
                return
            self._send_json(404, {"error": "Not found"})

        def _mode(self, body: dict[str, Any]) -> None:
            new_mode = str(body.get("bot_mode", "")).strip().lower()
            if new_mode not in {"observe", "demo", "live"}:
                self._send_json(400, {"error": "bot_mode must be observe, demo, or live"})
                return
            if new_mode == "live" and ctx.capital is not None:
                confirm = str(body.get("confirm", "")).strip().upper()
                if confirm not in {"LIVE", "I UNDERSTAND THE RISK"}:
                    self._send_json(400, {"error": "Switching to LIVE requires confirm: 'LIVE'"})
                    return
            if new_mode == "demo" and ctx.config.bot_mode == "demo":
                pass
            if new_mode == ctx.config.bot_mode:
                self._send_json(200, {"ok": True, "mode": new_mode, "message": "Already in requested mode."})
                return
            old_mode = ctx.config.bot_mode
            scheduler_was_running = ctx.scheduler.state == "running"
            scheduler_claimed = False
            capital_claimed = False
            try:
                ctx.scheduler.begin_mode_transition()
                scheduler_claimed = True
                if ctx.capital is not None and hasattr(ctx.capital, "begin_mode_transition"):
                    ctx.capital.begin_mode_transition()
                    capital_claimed = True
                new_config = update_mode(new_mode)
                ctx.config = new_config
                if ctx.capital is not None:
                    ctx.capital.config = new_config
            except Exception as exc:
                if capital_claimed and ctx.capital is not None and hasattr(ctx.capital, "finish_mode_transition"):
                    ctx.capital.finish_mode_transition()
                if scheduler_claimed and hasattr(ctx.scheduler, "abort_mode_transition"):
                    ctx.scheduler.abort_mode_transition()
                self._send_json(409, {"error": _safe_error(exc)})
                return

            ctx.account_cache.update({"connected": False, "environment": new_config.expected_environment, "error": "Verifying account..."})

            def rebind() -> None:
                try:
                    if hasattr(ctx.capital, "clear_session"):
                        ctx.capital.clear_session()
                    else:
                        ctx.capital.logout()
                    if hasattr(ctx.capital, "claim_transition"):
                        ctx.capital.claim_transition()
                    from app.capital.accounts import verify_account_environment
                    ctx.capital.ensure_session()
                    info = verify_account_environment(ctx.capital, new_config)
                    balance = info.get("balance", {}) if isinstance(info.get("balance"), dict) else {}
                    ctx.account_cache.update({
                        "connected": True,
                        "account_id": info.get("accountId"),
                        "accountId": info.get("accountId"),
                        "accountType": info.get("accountType"),
                        "currency": info.get("currency", "USD"),
                        "balance": balance.get("balance"),
                        "equity": (balance.get("balance") or 0) + (balance.get("profitLoss") or 0),
                        "available": balance.get("available"),
                        "environment": new_config.expected_environment,
                        "error": None,
                    })
                except Exception as exc:
                    ctx.account_cache.update({"connected": False, "environment": new_config.expected_environment, "error": _safe_error(exc)})
                finally:
                    if ctx.capital is not None and hasattr(ctx.capital, "finish_mode_transition"):
                        ctx.capital.finish_mode_transition()
                    ctx.scheduler.finish_mode_transition(resume=scheduler_was_running)

            threading.Thread(target=rebind, daemon=True, name="mode-rebind").start()
            try:
                _persist_mode(new_mode)
            except Exception:
                log.warning("Could not persist BOT_MODE change")
            ctx.audit.log_activity("INFO", "mode", f"Mode switched from {old_mode} to {new_mode}")
            self._send_json(202, {
                "ok": True,
                "mode": new_mode,
                "old_mode": old_mode,
                "environment": new_config.expected_environment,
                "message": f"Switching to {new_mode.upper()} and verifying account.",
            })

        def _scheduler(self, body: dict[str, Any]) -> None:
            ok, error = validate_scheduler_action(body)
            if not ok:
                self._send_json(400, {"error": error})
                return
            action = body["action"]
            result = {
                "start": ctx.scheduler.start,
                "pause": ctx.scheduler.pause,
                "resume": ctx.scheduler.resume,
                "stop": ctx.scheduler.stop,
                "run_once": ctx.scheduler.trigger_scan_async,
            }[action]()
            self._send_json(200, {"ok": True, "result": result, "scheduler": ctx.scheduler.status()})

        def _settings(self, body: dict[str, Any]) -> None:
            ok, error = validate_settings_payload(body)
            if not ok:
                self._send_json(400, {"error": error})
                return
            updated = save_runtime_settings(body)
            ctx.audit.log_activity("INFO", "settings", f"Updated settings: {updated}")
            self._send_json(200, {"ok": True, "settings": updated})

        def do_PUT(self) -> None:
            if not self._local_request():
                self._send_json(403, {"error": "Cross-origin or non-local control request blocked"})
                return
            if not self._control_allowed():
                return
            try:
                body = self._read_json()
            except Exception:
                self._send_json(400, {"error": "Invalid JSON body"})
                return
            if urlparse(self.path).path != "/api/settings":
                self._send_json(404, {"error": "Not found"})
                return
            self._settings(body)

    return Handler

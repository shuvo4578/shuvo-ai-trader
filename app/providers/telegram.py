"""Telegram Bot API client for /start authorization and confirmed trade alerts."""

from __future__ import annotations

import html
import logging
import threading
from typing import Any

import requests

logger = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org"


class TelegramClient:
    """Non-blocking Telegram alert sender; never logs or exposes the bot token."""

    def __init__(self, bot_token: str, chat_id: str, session: requests.Session | None = None) -> None:
        self._bot_token = (bot_token or "").strip()
        self.chat_id = str(chat_id or "").strip()
        self._session = session or requests.Session()
        self.last_error: str = ""
        self._poll_stop = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self._poll_lock = threading.Lock()

    @property
    def configured(self) -> bool:
        return bool(self._bot_token and self.chat_id)

    def _endpoint(self, method: str) -> str:
        return f"{TELEGRAM_API_BASE}/bot{self._bot_token}/{method}"

    def send_message(self, text: str, parse_mode: str = "HTML", block: bool = False) -> bool:
        """Send a message to the configured chat. Runs in a background thread by default."""
        if not self.configured:
            return False

        if block:
            return self._send_sync(text, parse_mode=parse_mode)

        thread = threading.Thread(
            target=self._send_sync,
            args=(text, parse_mode),
            daemon=True,
            name="telegram-send",
        )
        thread.start()
        return True

    def _send_sync(self, text: str, parse_mode: str = "HTML") -> bool:
        payload = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        }
        try:
            resp = self._session.post(self._endpoint("sendMessage"), json=payload, timeout=10)
            if resp.status_code == 200:
                self.last_error = ""
                return True

            desc = self._safe_description(resp)
            if "chat not found" in desc.lower():
                self.last_error = (
                    "Telegram returned 'chat not found': open the bot in Telegram and tap Start, "
                    "or verify TELEGRAM_CHAT_ID."
                )
            else:
                self.last_error = f"Telegram HTTP {resp.status_code}: {desc}"
            logger.warning("%s", self.last_error)
            return False
        except requests.RequestException as exc:
            self.last_error = f"Telegram network error: {type(exc).__name__}"
            logger.warning("%s", self.last_error)
            return False

    @staticmethod
    def _safe_description(resp: requests.Response) -> str:
        try:
            body = resp.json()
            if isinstance(body, dict):
                return str(body.get("description") or "")[:200]
        except ValueError:
            pass
        return (resp.text or "")[:200]

    @staticmethod
    def format_trade_alert(fill_details: dict[str, Any], mode: str) -> str:
        """Format the confirmed entry fill layout required by Section 7."""
        epic = html.escape(str(fill_details.get("instrument") or fill_details.get("epic") or "UNKNOWN"))
        direction = html.escape(str(fill_details.get("direction") or "").upper())
        fill_price = html.escape(str(fill_details.get("fill_price") or fill_details.get("entry_price") or fill_details.get("level") or ""))
        sl = html.escape(str(fill_details.get("stop_level") or fill_details.get("sl") or ""))
        tp = html.escape(str(fill_details.get("profit_level") or fill_details.get("limit_level") or fill_details.get("tp") or ""))
        size = html.escape(str(fill_details.get("size") or ""))
        deal_id = html.escape(str(fill_details.get("deal_id") or ""))
        mode_label = "LIVE" if str(mode).lower() == "live" else "DEMO"

        lines = [
            "✅ TRADE EXECUTED SUCCESSFULLY",
            "━━━━━━━━━━━━━━━━━━",
            f"🚨 AI Trade Setup: {epic} {direction} @ {fill_price}",
            f"🛑 SL: {sl}",
            f"🎯 TP: {tp}",
        ]

        confidence = fill_details.get("confidence")
        if confidence is not None and str(confidence).strip() != "":
            try:
                conf_int = int(round(float(confidence)))
                lines.append(f"🧠 Confidence: {conf_int}% (AI estimate)")
            except (TypeError, ValueError):
                pass

        lines.append(f"📋 {mode_label} · {size} · Deal {deal_id}")
        lines.append("")
        lines.append("💡 Logic:")

        tech_reason = html.escape(str(fill_details.get("technical_reason") or "Autonomous multi-timeframe setup"))
        lines.append(f"• {tech_reason}")

        news_reason = str(fill_details.get("news_context") or "").strip()
        if news_reason:
            lines.append(f"• {html.escape(news_reason)}")

        risk_reason = html.escape(str(fill_details.get("risk_reason") or "Validated within max trades and max risk limits"))
        lines.append(f"• {risk_reason}")
        lines.append("━━━━━━━━━━━━━━━━━━")
        return "\n".join(lines)

    @staticmethod
    def format_close_alert(close_details: dict[str, Any], mode: str) -> str:
        """Format a confirmed position close or partial close alert."""
        epic = html.escape(str(close_details.get("instrument") or close_details.get("epic") or "UNKNOWN"))
        direction = html.escape(str(close_details.get("direction") or "").upper())
        close_price = html.escape(str(close_details.get("close_price") or close_details.get("level") or ""))
        size = html.escape(str(close_details.get("size") or ""))
        deal_id = html.escape(str(close_details.get("deal_id") or ""))
        pnl = close_details.get("pnl") if close_details.get("pnl") is not None else close_details.get("profit")
        reason = html.escape(str(close_details.get("reason") or "Position closed"))
        mode_label = "LIVE" if str(mode).lower() == "live" else "DEMO"
        action_label = str(close_details.get("action") or "POSITION CLOSED").upper()

        lines = [
            f"📌 {action_label}",
            "━━━━━━━━━━━━━━━━━━",
            f"🏷️ {epic} {direction} @ {close_price}",
            f"📋 {mode_label} · {size} · Deal {deal_id}",
        ]
        if pnl is not None:
            lines.append(f"💰 Realized P&L: {html.escape(str(pnl))}")
        lines.append(f"💡 Reason: {reason}")
        lines.append("━━━━━━━━━━━━━━━━━━")
        return "\n".join(lines)

    def send_trade_alert(self, fill_details: dict[str, Any], mode: str) -> bool:
        """Send confirmed entry alert. Never sends in observe mode."""
        normalized_mode = str(mode or "").strip().lower()
        if normalized_mode == "observe":
            return False
        if not self.configured:
            return False
        text = self.format_trade_alert(fill_details, mode=normalized_mode)
        return self.send_message(text, parse_mode="HTML", block=False)

    def send_close_alert(self, close_details: dict[str, Any], mode: str) -> bool:
        """Send confirmed close alert. Never sends in observe mode."""
        normalized_mode = str(mode or "").strip().lower()
        if normalized_mode == "observe":
            return False
        if not self.configured:
            return False
        text = self.format_close_alert(close_details, mode=normalized_mode)
        return self.send_message(text, parse_mode="HTML", block=False)

    def handle_start_command(self, update: dict[str, Any]) -> str:
        """Authorize /start only for the configured chat ID and return the welcome text."""
        if not self.configured:
            return ""
        message = update.get("message") if isinstance(update, dict) else None
        if not isinstance(message, dict):
            return ""
        text = str(message.get("text") or "").strip()
        chat = message.get("chat") or {}
        incoming_chat_id = str(chat.get("id") or "").strip()

        if incoming_chat_id != self.chat_id:
            return ""
        command = text.split(maxsplit=1)[0]
        if command != "/start" and not command.startswith("/start@"):
            return ""

        reply = "✅ Bot started successfully\nAI Trader will send confirmed trade fills here."
        self.send_message(reply, parse_mode="HTML", block=False)
        return reply

    def poll_updates_once(self) -> int:
        """Long-poll Telegram once and handle authorized /start commands.

        Uses getUpdates with a short timeout so the caller can run it on a background
        thread without blocking the scanner. Returns the number of handled updates.
        """
        if not self.configured:
            return 0
        try:
            resp = self._session.get(
                f"{TELEGRAM_API_BASE}/bot{self._bot_token}/getUpdates",
                params={"timeout": 5, "offset": getattr(self, "_update_offset", 0) + 1},
                timeout=20,
            )
            if resp.status_code != 200:
                self.last_error = f"Telegram update poll HTTP {resp.status_code}"
                return 0
            payload = resp.json() or {}
            updates = payload.get("result") or []
            handled = 0
            for update in updates:
                self._update_offset = max(int(update.get("update_id") or 0), getattr(self, "_update_offset", 0))
                if self.handle_start_command(update):
                    handled += 1
            return handled
        except requests.RequestException as exc:
            self.last_error = f"Telegram update poll network error: {type(exc).__name__}"
            return 0
        except (TypeError, ValueError) as exc:
            self.last_error = f"Telegram update poll response error: {type(exc).__name__}"
            return 0

    def start_polling(self) -> bool:
        """Start one authorized long-poll worker; return False if already running."""
        if not self.configured:
            return False
        with self._poll_lock:
            if self._poll_thread and self._poll_thread.is_alive():
                return False
            self._poll_stop.clear()

            def _loop() -> None:
                while not self._poll_stop.is_set():
                    self.poll_updates_once()

            self._poll_thread = threading.Thread(
                target=_loop,
                name="telegram-updates",
                daemon=True,
            )
            self._poll_thread.start()
            return True

    def stop_polling(self, timeout: float = 10.0) -> None:
        """Stop update polling and wait for the long-poll request to return."""
        self._poll_stop.set()
        thread = self._poll_thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, float(timeout)))
        self._poll_thread = None

    @property
    def polling(self) -> bool:
        thread = self._poll_thread
        return bool(thread and thread.is_alive())

    def close(self) -> None:
        """Stop polling and close the underlying HTTP session."""
        self.stop_polling()
        try:
            self._session.close()
        except Exception:
            pass

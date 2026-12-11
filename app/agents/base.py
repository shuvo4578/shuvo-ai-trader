"""Base classes and shared result structure for AI Trader AI agents."""

from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from app.providers.openai_compatible import AIClient, AIClientError

log = logging.getLogger(__name__)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class AgentResult:
    status: str  # "ok", "skip", "error", "veto"
    agent_name: str
    instrument: str = ""
    summary: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    confidence: float | None = None
    timestamp: str = field(default_factory=utc_now_iso)
    latency_ms: int = 0


class BaseAgent(ABC):
    """Abstract base class for all autonomous expert agents."""

    name: str = "base_agent"
    role: str = "Base Agent"

    @abstractmethod
    def run(self, context: dict[str, Any]) -> AgentResult:
        """Execute this agent's cycle task and return a structured AgentResult."""

    def _call_ai(
        self,
        ai_client: AIClient,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        response_format: dict[str, Any] | None = None,
        temperature: float = 0.2,
    ) -> dict[str, Any]:
        """Call AIClient with consistent error wrapping and latency measurement."""
        started = time.monotonic()
        try:
            response = ai_client.chat_completion(
                messages=messages,
                response_format=response_format,
                tools=tools,
                tool_choice=tool_choice,
                temperature=temperature,
            )
            elapsed_ms = int((time.monotonic() - started) * 1000)
            return {
                "ok": True,
                "response": response,
                "message": AIClient.extract_message(response),
                "latency_ms": elapsed_ms,
                "error": "",
            }
        except AIClientError as exc:
            log.warning("AI endpoint request failed: %s", type(exc).__name__)
            elapsed_ms = int((time.monotonic() - started) * 1000)
            return {
                "ok": False,
                "response": {},
                "message": {},
                "latency_ms": elapsed_ms,
                "error": "AI endpoint request failed; see server logs for the sanitized error type.",
            }
        except Exception as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            return {
                "ok": False,
                "response": {},
                "message": {},
                "latency_ms": elapsed_ms,
                "error": f"{type(exc).__name__}: AI provider request failed",
            }

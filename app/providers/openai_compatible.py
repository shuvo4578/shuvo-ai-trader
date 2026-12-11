"""OpenAI-compatible chat completions client with JSON and tool-calling support."""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import requests

from config.settings import AppConfig, normalize_openai_base_url

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


class AIClientError(RuntimeError):
    """Raised when the AI endpoint fails or returns an unusable response."""

    def __init__(self, message: str) -> None:
        super().__init__(AIClient._redact_error(message))

    def __str__(self) -> str:
        return AIClient._redact_error(super().__str__())


class AIClient:
    """Thin HTTP client for OpenAI-compatible /chat/completions endpoints."""

    def __init__(self, config: AppConfig, session: requests.Session | None = None) -> None:
        self.base_url: str = normalize_openai_base_url(config.openai_base_url)
        self.model: str = config.openai_model
        self._api_key: str = config.openai_api_key
        self._session: requests.Session = session or requests.Session()
        self._supports_tool_calling: bool | None = None
        self._supports_json_object: bool | None = None

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.model and self._api_key)

    @property
    def supports_tool_calling(self) -> bool:
        if self._supports_tool_calling is None:
            return True
        return self._supports_tool_calling

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

    def chat_completion(
        self,
        messages: list[dict[str, Any]],
        response_format: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        temperature: float = 0.3,
        timeout: int = 60,
    ) -> dict[str, Any]:
        """Send a chat completion request with retries and JSON fallback."""
        if not self.configured:
            raise AIClientError("OpenAI-compatible endpoint is not configured (check OPENAI_BASE_URL, OPENAI_MODEL, OPENAI_API_KEY).")

        url = f"{self.base_url}/chat/completions"
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "stream": False,
        }
        started_at = time.time()
        logger.debug(
            "AI request -> model=%s tools=%d messages=%d",
            self.model,
            len(tools or []),
            len(messages),
        )

        use_response_format = response_format is not None and self._supports_json_object is not False
        if use_response_format:
            payload["response_format"] = response_format

        if tools:
            payload["tools"] = tools
            if tool_choice is not None:
                payload["tool_choice"] = tool_choice

        try:
            data = self._post_with_retries(url, payload, timeout=timeout)
        except AIClientError as exc:
            # If response_format was rejected (typically HTTP 400/422), retry once without it.
            if use_response_format and "response_format" in payload and self._looks_like_unsupported_option(str(exc)):
                logger.info("Endpoint rejected response_format; retrying once without it.")
                self._supports_json_object = False
                fallback_payload = dict(payload)
                fallback_payload.pop("response_format", None)
                data = self._post_with_retries(url, fallback_payload, timeout=timeout)
            else:
                if tools and self._looks_like_unsupported_tools(str(exc)):
                    self._supports_tool_calling = False
                raise

        if tools:
            self._update_tool_support_from_response(data)

        message = self.extract_message(data)
        tool_calls = message.get("tool_calls") or []
        logger.debug(
            "AI response <- model=%s elapsed=%.2fs tool_calls=%s content=%s",
            self.model,
            time.time() - started_at,
            [tc.get("function", {}).get("name") for tc in tool_calls],
            (str(message.get("content") or "")[:400]).replace("\n", " "),
        )
        return data

    def _post_with_retries(
        self,
        url: str,
        payload: dict[str, Any],
        timeout: int,
        max_retries: int = 3,
    ) -> dict[str, Any]:
        last_error: Exception | None = None
        for attempt in range(max_retries + 1):
            try:
                resp = self._session.post(
                    url,
                    headers=self._headers(),
                    json=payload,
                    timeout=timeout,
                )
            except requests.RequestException as exc:
                last_error = exc
                if attempt < max_retries:
                    time.sleep(min(2.0 ** attempt, 8.0))
                    continue
                raise AIClientError(f"AI endpoint network error: {type(exc).__name__}") from exc

            if resp.status_code in _RETRYABLE_STATUS_CODES:
                last_error = AIClientError(f"HTTP {resp.status_code} from AI endpoint")
                if attempt < max_retries:
                    retry_after = resp.headers.get("Retry-After")
                    delay = float(retry_after) if retry_after and retry_after.isdigit() else min(2.0 ** attempt, 8.0)
                    time.sleep(min(delay, 15.0))
                    continue
                raise AIClientError(f"AI endpoint returned HTTP {resp.status_code} after {max_retries + 1} attempts")

            if resp.status_code >= 400:
                snippet = self._safe_error_snippet(resp)
                raise AIClientError(f"AI endpoint HTTP {resp.status_code}: {snippet}")

            try:
                body = resp.json()
            except ValueError as exc:
                content_type = (resp.headers.get("Content-Type") or "").lower()
                if "text/event-stream" in content_type or resp.text.lstrip().startswith("data:"):
                    body = self._parse_sse_response(resp.text)
                    if body is not None:
                        return body
                raise AIClientError("AI endpoint returned non-JSON response") from exc

            if not isinstance(body, dict) or not body.get("choices"):
                raise AIClientError("AI endpoint response missing choices")
            return body

        raise AIClientError(f"AI endpoint request failed: {last_error}")

    def _update_tool_support_from_response(self, data: dict[str, Any]) -> None:
        choices = data.get("choices") or []
        if not choices:
            return
        message = choices[0].get("message") or {}
        if "tool_calls" in message and isinstance(message.get("tool_calls"), list):
            self._supports_tool_calling = True
        elif self._supports_tool_calling is None:
            # Endpoint accepted `tools` without error and returned a valid message.
            self._supports_tool_calling = True

    @staticmethod
    def _looks_like_unsupported_option(err_text: str) -> bool:
        lower = err_text.lower()
        return (
            "response_format" in lower
            or "json_object" in lower
            or "http 400" in lower
            or "http 422" in lower
        )

    @staticmethod
    def _looks_like_unsupported_tools(err_text: str) -> bool:
        lower = err_text.lower()
        return any(token in lower for token in ("tools", "tool_choice", "function calling", "not supported"))

    @staticmethod
    def _safe_error_snippet(resp: requests.Response) -> str:
        try:
            data = resp.json()
            if isinstance(data, dict):
                err = data.get("error")
                if isinstance(err, dict):
                    msg = str(err.get("message") or err.get("type") or "")
                    return AIClient._redact_error(msg)[:240]
                if isinstance(err, str):
                    return AIClient._redact_error(err)[:240]
        except ValueError:
            pass
        return AIClient._redact_error(resp.text or "")[:240]

    @staticmethod
    def _redact_error(message: str) -> str:
        """Keep provider diagnostics while removing bearer/key-like values."""
        text = str(message or "")
        text = re.sub(r"(?i)(authorization|api[-_ ]?key|token|password|secret)\s*[:=]\s*[^,;\s]+", r"\1=[REDACTED]", text)
        text = re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [REDACTED]", text)
        text = re.sub(r"(?i)(sk-[A-Za-z0-9_-]{8,}|xox[baprs]-[A-Za-z0-9-]{8,})", "[REDACTED]", text)
        text = re.sub(r"(?i)(https?://)([^\s/@]+):([^\s/@]+)@", r"\1[REDACTED]@", text)
        return text

    @staticmethod
    def _parse_json_safe(text: str) -> dict[str, Any] | None:
        """Extract a JSON object from raw model text defensively."""
        if not text or not isinstance(text, str):
            return None

        cleaned = text.strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r"\s*```$", "", cleaned)
            cleaned = cleaned.strip()

        try:
            parsed = json.loads(cleaned)
            return parsed if isinstance(parsed, dict) else None
        except ValueError:
            pass

        # Fallback: find outermost JSON object braces
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            candidate = cleaned[start : end + 1]
            try:
                parsed = json.loads(candidate)
                return parsed if isinstance(parsed, dict) else None
            except ValueError:
                return None
        return None

    @staticmethod
    def _parse_sse_response(raw_text: str) -> dict[str, Any] | None:
        """Assemble standard OpenAI chat completion dict from SSE chunks if proxy streams."""
        content_parts: list[str] = []
        tool_calls_by_idx: dict[int, dict[str, Any]] = {}
        finish_reason: str | None = None
        role = "assistant"

        for line in raw_text.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload_str = line[5:].strip()
            if not payload_str or payload_str == "[DONE]":
                continue
            try:
                chunk = json.loads(payload_str)
            except ValueError:
                continue
            choices = chunk.get("choices") or []
            if not choices:
                continue
            choice = choices[0]
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]
            delta = choice.get("delta") or {}
            if delta.get("role"):
                role = delta["role"]
            if delta.get("content"):
                content_parts.append(str(delta["content"]))
            for tc in delta.get("tool_calls") or []:
                idx = int(tc.get("index", 0))
                entry = tool_calls_by_idx.setdefault(
                    idx,
                    {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                )
                if tc.get("id"):
                    entry["id"] = tc["id"]
                if tc.get("type"):
                    entry["type"] = tc["type"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    entry["function"]["name"] += fn["name"]
                if fn.get("arguments"):
                    entry["function"]["arguments"] += fn["arguments"]

        if not content_parts and not tool_calls_by_idx:
            return None

        message: dict[str, Any] = {
            "role": role,
            "content": "".join(content_parts) if content_parts else None,
        }
        if tool_calls_by_idx:
            message["tool_calls"] = [tool_calls_by_idx[i] for i in sorted(tool_calls_by_idx)]

        return {
            "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}]
        }

    @staticmethod
    def extract_message(response: dict[str, Any]) -> dict[str, Any]:
        """Return first choice's message dict safely."""
        choices = response.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            return {}
        msg = choices[0].get("message")
        return msg if isinstance(msg, dict) else {}

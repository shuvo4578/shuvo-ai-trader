"""Custom exceptions for Capital.com REST API interactions."""

from __future__ import annotations

import re

# Patterns to scrub accidental secret leakage from error messages
_SECRET_PATTERNS = (
    re.compile(r"(CST|X-SECURITY-TOKEN|X-CAP-API-KEY)\s*[:=]\s*\S+", re.IGNORECASE),
)


def sanitize_error_message(message: str) -> str:
    """Remove any potential token/key fragments from error strings."""
    cleaned = str(message or "")
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub(r"\1=[REDACTED]", cleaned)
    return cleaned


class CapitalAPIError(Exception):
    """Base exception for Capital.com API errors. Never exposes credentials."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        endpoint: str | None = None,
        error_code: str | None = None,
    ) -> None:
        self.message = sanitize_error_message(message)
        self.status_code = status_code
        self.endpoint = endpoint
        self.error_code = error_code
        super().__init__(self.__str__())

    def __str__(self) -> str:
        parts: list[str] = []
        if self.status_code is not None:
            parts.append(f"HTTP {self.status_code}")
        if self.endpoint:
            parts.append(self.endpoint)
        if self.error_code:
            parts.append(f"[{self.error_code}]")
        prefix = " ".join(parts)
        if prefix:
            return f"{prefix}: {self.message}"
        return self.message


class SessionExpiredError(CapitalAPIError):
    """Raised when Capital.com CST / X-SECURITY-TOKEN session has expired."""


class RateLimitError(CapitalAPIError):
    """Raised when Capital.com rate limit (HTTP 429) persists after retries."""


class MarketClosedError(CapitalAPIError):
    """Raised when an operation targets a closed or non-tradeable market."""

"""Local-only endpoint security: strict origin/host validation."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse

ALLOWED_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})


def _parse_origin(origin: str) -> tuple[str, str, int | None] | None:
    """Return (scheme, hostname, port) for a valid http(s) origin, else None."""
    try:
        parsed = urlparse(origin)
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    hostname = (parsed.hostname or "").lower()
    if scheme not in {"http", "https"} or not hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    return scheme, hostname, port


def _server_port(handler: BaseHTTPRequestHandler) -> int | None:
    """Return the actual bound HTTP port, including when config used port 0."""
    try:
        port = int(handler.server.server_address[1])
    except (AttributeError, IndexError, TypeError, ValueError):
        return None
    return port if 1 <= port <= 65535 else None


def _expected_origin(handler: BaseHTTPRequestHandler) -> str:
    """Build default loopback origin matching request host when valid."""
    port = _server_port(handler)
    parsed_host = _parse_host_header(handler.headers.get("Host", ""))
    hostname = parsed_host[0] if parsed_host and parsed_host[0] in ALLOWED_HOSTNAMES else "127.0.0.1"
    if hostname == "::1":
        hostname = "[::1]"
    return f"http://{hostname}:{port}" if port is not None else f"http://{hostname}"


def _is_local_origin(origin: str, expected_origin: str | None = None) -> bool:
    """Require local scheme, one of ALLOWED_HOSTNAMES, and exact bound port."""
    parts = _parse_origin(origin)
    if parts is None:
        return False
    expected = _parse_origin(expected_origin) if expected_origin else None
    if expected is None:
        return False
    scheme, hostname, port = parts
    expected_scheme, _expected_hostname, expected_port = expected
    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    expected_effective_port = expected_port if expected_port is not None else (
        443 if expected_scheme == "https" else 80
    )
    return (
        scheme == expected_scheme
        and hostname in ALLOWED_HOSTNAMES
        and effective_port == expected_effective_port
    )


def check_origin(handler: BaseHTTPRequestHandler) -> bool:
    """Verify the request comes from a loopback HTTP origin on this server's port."""
    origin = handler.headers.get("Origin", "")
    if not origin:
        return True
    return _is_local_origin(origin, _expected_origin(handler))


def _parse_host_header(host_header: str) -> tuple[str, int | None] | None:
    """Parse an HTTP Host value without accepting malformed authority text."""
    raw = host_header.strip()
    if not raw:
        return None
    if raw.startswith("["):
        closing = raw.find("]")
        if closing < 0:
            return None
        hostname = raw[1:closing].lower()
        suffix = raw[closing + 1 :]
        if not suffix:
            return hostname, None
        if not suffix.startswith(":"):
            return None
        try:
            return hostname, int(suffix[1:])
        except ValueError:
            return None
    if raw.count(":") == 1:
        hostname, port_text = raw.rsplit(":", 1)
        try:
            return hostname.lower(), int(port_text)
        except ValueError:
            return None
    return raw.lower(), None


def check_host(handler: BaseHTTPRequestHandler) -> bool:
    """Reject DNS-rebinding and wrong-port requests."""
    host_header = (handler.headers.get("Host") or "").strip()
    if not host_header:
        return False
    parsed = _parse_host_header(host_header)
    if parsed is None:
        return False
    hostname, port = parsed
    expected_port = _server_port(handler)
    if hostname not in ALLOWED_HOSTNAMES:
        return False
    if port is None or expected_port is None:
        return False
    return port == expected_port


def cors_headers(handler: BaseHTTPRequestHandler) -> dict[str, str]:
    """Return CORS headers echoing only this server's verified local origin."""
    origin = handler.headers.get("Origin", "")
    expected = _expected_origin(handler)
    allow = origin if origin and _is_local_origin(origin, expected) else expected
    return {
        "Access-Control-Allow-Origin": allow,
        "Vary": "Origin",
        "Access-Control-Allow-Methods": "GET, POST, PUT, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
        "Access-Control-Max-Age": "3600",
    }

"""CORS for browser-based local MCP clients on the protocol paths (#1256).

A browser MCP client running on the user's own machine (MCP Inspector at
``http://localhost:6274``, a local dev UI) calls the OAuth and MCP endpoints
with ``fetch``. Our app-wide ``CORSMiddleware`` allows exactly three
first-party origins (with credentials), so the preflight of ``POST /register``
or ``/token`` from a loopback origin was refused with 400 and the browser
showed "Failed to fetch", although the #898 redirect allowlist deliberately
lets loopback clients through OAuth.

``LoopbackProtocolCORSMiddleware`` sits directly OUTSIDE that
``CORSMiddleware`` in ``server.main()``. It acts only when BOTH hold:

* the path is a protocol path: ``/mcp``, ``/register``, ``/token``,
  ``/revoke``, or ``/.well-known/oauth-authorization-server`` /
  ``/.well-known/oauth-protected-resource`` (exactly, or followed by ``/``);
* the single ``Origin`` header is a loopback origin: ``http`` or ``https``,
  host exactly ``localhost``, ``127.0.0.1`` or ``[::1]``, optional port
  1-65535, nothing else (a full-string match, so ``localhost.evil.test`` or
  ``127.0.0.1.evil.test`` never qualify).

Then a preflight (``OPTIONS`` + ``Access-Control-Request-Method``) is answered
here, before the rate limiter, as every preflight is answered by
``CORSMiddleware`` today; an actual request goes down the stack unchanged and
on the way out every ``Access-Control-*`` header any inner layer set is
replaced by ours. **Never ``Access-Control-Allow-Credentials``:** these
endpoints are bearer-only, so a browser must never send our session cookie
along with a loopback page's request. Everything else (other origins, other
paths, ``/authorize``, which is a top-level navigation) is passed on
untouched, so the three first-party origins behave byte for byte as before.

This module imports nothing from oncofiles.
"""

from __future__ import annotations

import re

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

PROTOCOL_PATHS = frozenset({"/mcp", "/register", "/token", "/revoke"})
PROTOCOL_PREFIXES = (
    "/.well-known/oauth-authorization-server",
    "/.well-known/oauth-protected-resource",
)

_LOOPBACK_ORIGIN_RE = re.compile(
    r"https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::(?P<port>[0-9]{1,5}))?",
    re.ASCII,
)

ALLOW_METHODS = "GET, POST, DELETE, OPTIONS"
ALLOW_HEADERS = "authorization, content-type, mcp-protocol-version, mcp-session-id, last-event-id"
EXPOSE_HEADERS = "WWW-Authenticate, Mcp-Session-Id"
MAX_AGE = "600"


def is_protocol_path(path: str) -> bool:
    if path in PROTOCOL_PATHS:
        return True
    return any(path == p or path.startswith(p + "/") for p in PROTOCOL_PREFIXES)


def is_loopback_origin(origin: str | None) -> bool:
    """A browser-serialised loopback origin, compared as the whole string."""
    if not origin:
        return False
    m = _LOOPBACK_ORIGIN_RE.fullmatch(origin)
    if m is None:
        return False
    port = m.group("port")
    return port is None or 1 <= int(port) <= 65535


def _loopback_origin(scope: Scope) -> str | None:
    """The request's loopback Origin, or None (absent, repeated, other)."""
    origins = Headers(scope=scope).getlist("origin")
    if len(origins) != 1:
        return None
    return origins[0] if is_loopback_origin(origins[0]) else None


def _vary_origin(headers: MutableHeaders) -> None:
    values = [v.strip() for v in ", ".join(headers.getlist("vary")).split(",") if v.strip()]
    if not any(v.lower() == "origin" for v in values):
        values.append("Origin")
    del headers["vary"]
    headers["Vary"] = ", ".join(values)


def _apply(headers: MutableHeaders, origin: str) -> None:
    for key in {k.lower() for k in headers}:
        if key.startswith("access-control-"):
            del headers[key]
    headers["Access-Control-Allow-Origin"] = origin
    headers["Access-Control-Expose-Headers"] = EXPOSE_HEADERS
    _vary_origin(headers)


class LoopbackProtocolCORSMiddleware:
    """See the module docstring."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not is_protocol_path(scope.get("path", "")):
            await self.app(scope, receive, send)
            return
        origin = _loopback_origin(scope)
        if origin is None:
            await self.app(scope, receive, send)
            return

        request_headers = Headers(scope=scope)
        if scope["method"] == "OPTIONS" and "access-control-request-method" in request_headers:
            headers = MutableHeaders()
            headers["Access-Control-Allow-Origin"] = origin
            headers["Access-Control-Allow-Methods"] = ALLOW_METHODS
            headers["Access-Control-Allow-Headers"] = ALLOW_HEADERS
            headers["Access-Control-Max-Age"] = MAX_AGE
            headers["Vary"] = "Origin"
            headers["Content-Length"] = "0"
            await send({"type": "http.response.start", "status": 204, "headers": headers.raw})
            await send({"type": "http.response.body", "body": b""})
            return

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                message.setdefault("headers", [])
                _apply(MutableHeaders(scope=message), origin)
            await send(message)

        await self.app(scope, receive, send_wrapper)

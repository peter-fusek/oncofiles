"""The operator token is taken only from the server itself.

``MCP_BEARER_TOKEN`` has administrator scope and no expiry. The operator
tools reach the app on loopback (``/ops/mcp``, ``python -m oncofiles.ops``),
so nothing needs it from outside. A request that carries it from any other
direct TCP peer (the proxy's network included) is handed on with a token no
credential check knows: it is answered exactly like any wrong token, on every
route, and the answer never shows that the real one was recognised.

``X-Forwarded-For`` and its relatives are never consulted. Rollback: runtime
env ``OPERATOR_TOKEN_PUBLIC=true`` (listed in ``security_switches``).
"""

from __future__ import annotations

import hmac
import logging
import os
import time
from collections.abc import Callable
from contextvars import ContextVar

from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger(__name__)

PUBLIC_ENV = "OPERATOR_TOKEN_PUBLIC"
LOOPBACK_CLIENTS: frozenset[str] = frozenset({"127.0.0.1", "::1"})
_REFUSED = b"Bearer refused-operator-token"
_LOG_EVERY_S = 60.0

# True while the request in progress presented the operator token from
# outside: the credential checks read it as a second line (``refused()``).
_refused: ContextVar[bool] = ContextVar("operator_token_refused", default=False)
_counters = {"refused_outside": 0}
_last_log = 0.0


def public_allowed() -> bool:
    return os.environ.get(PUBLIC_ENV, "").strip().lower() == "true"


def refused() -> bool:
    """The current request carried the operator token from outside the server."""
    return _refused.get()


def counters() -> dict[str, int]:
    return dict(_counters)


def _operator_token() -> str:
    from oncofiles import config

    return config.MCP_BEARER_TOKEN or ""


def _is_loopback(scope: Scope) -> bool:
    client = scope.get("client")
    return bool(client) and str(client[0]) in LOOPBACK_CLIENTS


def _presents(scope: Scope, expected: str) -> bool:
    """Any Authorization header of the request holds the operator token."""
    found = False
    for key, value in scope.get("headers") or []:
        if key.lower() != b"authorization":
            continue
        raw = value.decode("latin-1").strip()
        token = raw[7:].strip() if raw[:7].lower() == "bearer " else raw
        if hmac.compare_digest(token.encode("utf-8", "replace"), expected.encode()):
            found = True
    return found


def _note_refusal() -> None:
    global _last_log
    _counters["refused_outside"] += 1
    now = time.monotonic()
    if now - _last_log >= _LOG_EVERY_S:
        _last_log = now
        logger.warning(
            "operator token presented from outside the server: refused (count=%d)",
            _counters["refused_outside"],
        )


class OperatorTokenGate:
    def __init__(self, app: ASGIApp, token_getter: Callable[[], str] = _operator_token):
        self.app = app
        self._token_getter = token_getter

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket") or public_allowed() or _is_loopback(scope):
            await self.app(scope, receive, send)
            return
        expected = self._token_getter() or ""
        if not expected or not _presents(scope, expected):
            await self.app(scope, receive, send)
            return
        _note_refusal()
        headers = [
            (k, _REFUSED if k.lower() == b"authorization" else v)
            for k, v in scope.get("headers") or []
        ]
        token = _refused.set(True)
        try:
            await self.app({**scope, "headers": headers}, receive, send)
        finally:
            _refused.reset(token)

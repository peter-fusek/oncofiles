"""Default ``Cache-Control`` for the dashboard and its JSON API (#1218).

Dashboard routes return patient data (documents, page text, context, the
event log). Without a ``Cache-Control`` header a browser or a shared cache
may keep such a response. ``NoStoreDefaultMiddleware`` adds
``Cache-Control: no-store, private`` to every response of a covered path
that did not set any ``Cache-Control`` itself.

Rules:

* covered paths: everything under ``/api/``, the page ``/dashboard`` and
  everything under ``/dashboard/`` (config, verify). The static
  ``/dashboard.css`` / ``/dashboard.js`` and every other path (landing,
  ``/demo`` assets, ``/s``, ``/q``, ``/health``, static files) are untouched;
* a route's own ``Cache-Control`` always wins, whatever it says (e.g. the
  public ``/api/public-config`` keeps its short public max-age);
* only the ``http.response.start`` message's headers are touched, so
  streaming bodies (NDJSON chat, ZIP export) pass through unchanged.

Like the other security headers this is per path, never global (#534).
Imports nothing from oncofiles.
"""

from __future__ import annotations

NO_STORE_VALUE = b"no-store, private"
_CACHE_CONTROL = b"cache-control"


def covers(path: str) -> bool:
    """True for the paths that get the default: ``/api/…``, ``/dashboard``
    and ``/dashboard/…``."""
    return path.startswith("/api/") or path == "/dashboard" or path.startswith("/dashboard/")


class NoStoreDefaultMiddleware:
    """Add ``Cache-Control: no-store, private`` to covered responses that
    carry no ``Cache-Control`` of their own. Never overrides."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not covers(scope.get("path", "") or ""):
            await self.app(scope, receive, send)
            return

        async def send_with_default(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                if not any(name.lower() == _CACHE_CONTROL for name, _ in headers):
                    headers.append((_CACHE_CONTROL, NO_STORE_VALUE))
                    message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_default)

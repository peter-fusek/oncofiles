"""#1218: dashboard JSON routes default to ``Cache-Control: no-store, private``.

``NoStoreDefaultMiddleware`` (``oncofiles/api_cache.py``) adds the header to
responses of ``/api/…``, ``/dashboard`` and ``/dashboard/…`` when the route
set no ``Cache-Control`` of its own. It never overrides a route's header,
never touches other paths, and works on the response-start headers only, so
streaming bodies keep streaming.
"""

from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from oncofiles.api_cache import NO_STORE_VALUE, NoStoreDefaultMiddleware, covers
from tests.test_redirect_location import asgi_client, main_wiring, production_http_app

EXPECTED = NO_STORE_VALUE.decode()


# ── the production stack ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "path",
    [
        "/api/documents?patient_id=synthetic-patient",
        "/api/doc-detail?patient_id=synthetic-patient&doc_id=1",
        "/api/patient-context?patient_id=synthetic-patient",
        "/api/activity?patient_id=synthetic-patient",
        "/api/patients",
        "/dashboard",
        "/dashboard/admin",
        "/dashboard/config",
    ],
)
async def test_dashboard_routes_get_no_store(monkeypatch, path):
    app = production_http_app(monkeypatch)
    async with asgi_client(app) as client:
        r = await client.get(path)
    assert r.headers.get("cache-control") == EXPECTED, (path, r.status_code)
    assert len(r.headers.get_list("cache-control")) == 1


async def test_route_with_its_own_cache_control_keeps_it(monkeypatch):
    """/api/public-config sets a short public max-age: never overridden."""
    app = production_http_app(monkeypatch)
    async with asgi_client(app) as client:
        r = await client.get("/api/public-config")
    assert r.status_code == 200
    values = r.headers.get_list("cache-control")
    assert len(values) == 1
    assert values[0].startswith("public, max-age=")


# Not /health here: in a test process its #1012 memory failsafe may send
# SIGTERM (RSS over the default ceiling); covers() checks it below.
@pytest.mark.parametrize("path", ["/dashboard.js", "/dashboard.css", "/privacy"])
async def test_other_paths_are_untouched(monkeypatch, path):
    app = production_http_app(monkeypatch)
    async with asgi_client(app) as client:
        r = await client.get(path)
    assert r.status_code == 200, path
    assert r.headers.get("cache-control") != EXPECTED, path


def test_main_registers_the_middleware_once_outside_rate_limit_and_cors(monkeypatch):
    from starlette.middleware.cors import CORSMiddleware

    from oncofiles.ratelimit import RateLimitMiddleware

    classes = [m.cls for m in main_wiring(monkeypatch)["middleware"]]
    assert classes.count(NoStoreDefaultMiddleware) == 1
    i = classes.index(NoStoreDefaultMiddleware)
    assert i < classes.index(CORSMiddleware)
    assert i < classes.index(RateLimitMiddleware)


# ── the middleware on a small app ────────────────────────────────────────────


def _small_app():
    async def plain(request):
        return JSONResponse({"ok": True})

    async def own(request):
        return JSONResponse({"ok": True}, headers={"Cache-Control": "public, max-age=60"})

    async def stream(request):
        async def chunks():
            for i in range(3):
                yield f'{{"type": "delta", "data": {i}}}\n'.encode()

        return StreamingResponse(chunks(), media_type="application/x-ndjson")

    app = Starlette(
        routes=[
            Route("/api/plain", plain),
            Route("/api/own", own),
            Route("/api/stream", stream),
            Route("/landing", plain),
        ]
    )
    return NoStoreDefaultMiddleware(app)


async def test_small_app_rules():
    async with asgi_client(_small_app()) as client:
        plain = await client.get("/api/plain")
        own = await client.get("/api/own")
        other = await client.get("/landing")
    assert plain.headers["cache-control"] == EXPECTED
    assert own.headers.get_list("cache-control") == ["public, max-age=60"]
    assert "cache-control" not in other.headers


async def test_streaming_route_still_streams():
    async with asgi_client(_small_app()) as client, client.stream("GET", "/api/stream") as r:
        assert r.headers["cache-control"] == EXPECTED
        assert r.headers["content-type"].startswith("application/x-ndjson")
        lines = [line async for line in r.aiter_lines() if line]
    assert lines == [f'{{"type": "delta", "data": {i}}}' for i in range(3)]


def test_covers():
    assert covers("/api/documents")
    assert covers("/dashboard")
    assert covers("/dashboard/verify")
    for path in ("/", "/demo", "/dashboard.js", "/dashboard.css", "/health", "/q/x", "/s/x"):
        assert not covers(path), path


# ── lock: every /api/ route is covered ───────────────────────────────────────


def test_every_api_and_dashboard_route_is_covered():
    from oncofiles import server

    paths = [
        getattr(r, "path", "")
        for r in server.mcp._additional_http_routes  # every @mcp.custom_route
    ]
    api = [p for p in paths if p.startswith("/api/")]
    assert len(api) > 40, "custom routes not found"
    dash = [p for p in paths if p == "/dashboard" or p.startswith("/dashboard/")]
    assert dash
    missing = [p for p in api + dash if not covers(p)]
    assert not missing, missing

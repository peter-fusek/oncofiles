"""#1256: CORS for browser-based local MCP clients (MCP Inspector).

A loopback Origin gets CORS on the MCP/OAuth protocol paths only, never with
``Access-Control-Allow-Credentials``; every other origin and path keeps the
app-wide ``CORSMiddleware`` behaviour byte for byte. Runs against the
production stack built from ``server.main()``'s own middleware list.
"""

from __future__ import annotations

import pytest

from oncofiles.protocol_cors import (
    ProtocolCORSMiddleware,
    is_loopback_origin,
    is_protocol_path,
)
from tests.test_redirect_location import asgi_client, main_wiring, production_http_app

INSPECTOR = "http://localhost:6274"
LOOPBACK_ORIGINS = [
    INSPECTOR,
    "http://127.0.0.1:6274",
    "http://[::1]:6274",
    "https://localhost",
    "http://localhost",
    "https://127.0.0.1:65535",
]
FOREIGN_ORIGINS = [
    "https://evil.test",
    "http://localhost.evil.test",
    "http://127.0.0.1.evil.test",
    "http://evil.test#@localhost",
    "http://user@localhost:6274",
    "http://localhost:6274/",
    "http://localhost:99999",
    "http://localhost:0",
    "ftp://localhost",
    "null",
    "http://LOCALHOST:6274",
    " http://localhost:6274",
]
FIRST_PARTY = ["https://oncofiles.com"]
VENDORS = ["https://claude.ai", "https://chatgpt.com"]

PREFLIGHT_PATHS = [
    "/mcp",
    "/register",
    "/token",
    "/revoke",
    "/.well-known/oauth-authorization-server",
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-protected-resource/mcp",
]


def _preflight_headers(origin: str, method: str = "POST") -> dict:
    return {
        "Origin": origin,
        "Access-Control-Request-Method": method,
        "Access-Control-Request-Headers": "authorization, content-type, mcp-protocol-version",
    }


def _assert_loopback_cors(r, origin: str) -> None:
    assert r.headers.get("access-control-allow-origin") == origin
    assert "access-control-allow-credentials" not in r.headers
    assert "origin" in r.headers.get("vary", "").lower()


# ── pure rules ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("origin", LOOPBACK_ORIGINS)
def test_loopback_origins_match(origin):
    assert is_loopback_origin(origin)


@pytest.mark.parametrize("origin", [*FOREIGN_ORIGINS, *FIRST_PARTY, "", None])
def test_other_origins_do_not_match(origin):
    assert not is_loopback_origin(origin)


@pytest.mark.parametrize("path", PREFLIGHT_PATHS)
def test_protocol_paths(path):
    assert is_protocol_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "/authorize",
        "/authorize/consent",
        "/ops/mcp",
        "/mcp/",
        "/mcpx",
        "/registerx",
        "/api/documents",
        "/dashboard/verify",
        "/.well-known/oauth-authorization-serverx",
        "/.well-known/openid-configuration",
    ],
)
def test_other_paths_are_not_protocol_paths(path):
    assert not is_protocol_path(path)


# ── production stack: loopback origin on the protocol paths ──────────────────


@pytest.mark.parametrize("path", PREFLIGHT_PATHS)
@pytest.mark.parametrize("origin", [INSPECTOR, "http://127.0.0.1:3000", "http://[::1]:6274"])
async def test_loopback_preflight_is_allowed_without_credentials(monkeypatch, path, origin):
    app = production_http_app(monkeypatch)
    async with asgi_client(app) as client:
        r = await client.options(path, headers=_preflight_headers(origin))
    assert r.status_code == 204, (path, r.text)
    _assert_loopback_cors(r, origin)
    methods = r.headers["access-control-allow-methods"]
    for m in ("GET", "POST", "DELETE", "OPTIONS"):
        assert m in methods
    allowed = r.headers["access-control-allow-headers"].lower()
    for h in ("authorization", "content-type", "mcp-protocol-version", "last-event-id"):
        assert h in allowed


async def test_loopback_metadata_get(monkeypatch):
    app = production_http_app(monkeypatch)
    async with asgi_client(app) as client:
        r = await client.get(
            "/.well-known/oauth-authorization-server", headers={"Origin": INSPECTOR}
        )
    assert r.status_code == 200
    _assert_loopback_cors(r, INSPECTOR)


async def test_loopback_register_actual_response(monkeypatch):
    app = production_http_app(monkeypatch)
    body = {
        "client_name": "Local Inspector Test",
        "redirect_uris": ["http://localhost:6274/oauth/callback"],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    async with asgi_client(app) as client:
        r = await client.post("/register", json=body, headers={"Origin": INSPECTOR})
    assert r.status_code in (200, 201), r.text
    _assert_loopback_cors(r, INSPECTOR)


@pytest.mark.parametrize("path", ["/token", "/revoke"])
async def test_loopback_token_and_revoke_errors_carry_cors(monkeypatch, path):
    app = production_http_app(monkeypatch)
    async with asgi_client(app) as client:
        r = await client.post(
            path,
            data={"grant_type": "authorization_code", "code": "synthetic", "client_id": "x"},
            headers={"Origin": INSPECTOR},
        )
    assert r.status_code >= 400
    _assert_loopback_cors(r, INSPECTOR)


async def test_loopback_mcp_401_exposes_www_authenticate(monkeypatch):
    app = production_http_app(monkeypatch)
    msg = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "synthetic", "version": "0"},
        },
    }
    async with asgi_client(app) as client:
        r = await client.post(
            "/mcp",
            json=msg,
            headers={"Origin": INSPECTOR, "Accept": "application/json, text/event-stream"},
        )
    assert r.status_code == 401
    assert "www-authenticate" in r.headers
    _assert_loopback_cors(r, INSPECTOR)
    exposed = r.headers["access-control-expose-headers"].lower()
    assert "www-authenticate" in exposed
    assert "mcp-session-id" in exposed


# ── a vendor's web app: the protocol paths, never with credentials (#1618) ───


@pytest.mark.parametrize("origin", VENDORS)
@pytest.mark.parametrize("path", PREFLIGHT_PATHS)
async def test_vendor_preflight_is_allowed_without_credentials(monkeypatch, path, origin):
    app = production_http_app(monkeypatch)
    async with asgi_client(app) as client:
        r = await client.options(path, headers=_preflight_headers(origin))
    assert r.status_code == 204
    _assert_loopback_cors(r, origin)


@pytest.mark.parametrize("origin", VENDORS)
async def test_vendor_mcp_answer_carries_no_credentials(monkeypatch, origin):
    app = production_http_app(monkeypatch)
    async with asgi_client(app) as client:
        r = await client.post("/mcp", json={}, headers={"Origin": origin})
    assert r.status_code == 401
    _assert_loopback_cors(r, origin)


@pytest.mark.parametrize(
    "origin", [*VENDORS, "https://sub.claude.ai", "https://claude.ai.evil.test"]
)
@pytest.mark.parametrize("path", ["/api/documents", "/dashboard/verify", "/authorize"])
async def test_a_vendor_origin_gets_nothing_outside_the_protocol(monkeypatch, path, origin):
    app = production_http_app(monkeypatch)
    async with asgi_client(app) as client:
        pre = await client.options(path, headers=_preflight_headers(origin))
        act = await client.get("/api/documents", headers={"Origin": origin})
    # without an allowed origin a browser hands the page nothing
    for r in (pre, act):
        assert "access-control-allow-origin" not in r.headers
    assert pre.status_code == 400


# ── nothing for other origins or other paths ─────────────────────────────────


@pytest.mark.parametrize("origin", ["https://evil.test", *FOREIGN_ORIGINS[1:3]])
@pytest.mark.parametrize("path", ["/register", "/token", "/mcp"])
async def test_foreign_origin_preflight_gets_nothing(monkeypatch, origin, path):
    app = production_http_app(monkeypatch)
    async with asgi_client(app) as client:
        r = await client.options(path, headers=_preflight_headers(origin))
    assert r.status_code == 400
    assert "access-control-allow-origin" not in r.headers


@pytest.mark.parametrize("origin", ["https://evil.test", *FOREIGN_ORIGINS[1:3]])
async def test_foreign_origin_actual_mcp_gets_no_allow_origin(monkeypatch, origin):
    app = production_http_app(monkeypatch)
    async with asgi_client(app) as client:
        r = await client.post("/mcp", json={}, headers={"Origin": origin})
    assert "access-control-allow-origin" not in r.headers


@pytest.mark.parametrize("path", ["/api/documents", "/dashboard/verify"])
async def test_loopback_origin_on_dashboard_routes_gets_nothing(monkeypatch, path):
    app = production_http_app(monkeypatch)
    async with asgi_client(app) as client:
        pre = await client.options(path, headers=_preflight_headers(INSPECTOR))
        if path == "/api/documents":
            act = await client.get(path, headers={"Origin": INSPECTOR})
        else:
            act = await client.post(path, json={}, headers={"Origin": INSPECTOR})
    assert pre.status_code == 400
    assert "access-control-allow-origin" not in pre.headers
    assert "access-control-allow-origin" not in act.headers


async def test_loopback_origin_on_authorize_gets_nothing(monkeypatch):
    app = production_http_app(monkeypatch)
    async with asgi_client(app) as client:
        r = await client.options("/authorize", headers=_preflight_headers(INSPECTOR, "GET"))
    assert r.status_code == 400
    assert "access-control-allow-origin" not in r.headers


# ── our own origin: byte for byte as without the layer ────────


def _app_without_layer(monkeypatch):
    from fastmcp.server.auth.auth import ClientRegistrationOptions

    from oncofiles import server
    from oncofiles.persistent_oauth import PersistentOAuthProvider
    from tests.test_redirect_location import HOST, OPERATOR_TOKEN

    wiring = main_wiring(monkeypatch)
    middleware = [m for m in wiring["middleware"] if m.cls is not ProtocolCORSMiddleware]
    assert len(middleware) == len(wiring["middleware"]) - 1
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", OPERATOR_TOKEN)
    provider = PersistentOAuthProvider(
        bearer_token=OPERATOR_TOKEN,
        base_url=f"https://{HOST}",
        client_registration_options=ClientRegistrationOptions(enabled=True),
    )
    monkeypatch.setattr(server.mcp, "auth", provider)
    return server.mcp.http_app(
        transport="streamable-http", stateless_http=True, middleware=middleware
    )


def _comparable(r) -> tuple:
    headers = sorted((k, v) for k, v in r.headers.multi_items() if k.lower() != "date")
    return r.status_code, headers, r.content


@pytest.mark.parametrize("origin", [*FIRST_PARTY, "https://evil.test"])
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("OPTIONS", "/register"),
        ("OPTIONS", "/token"),
        ("OPTIONS", "/mcp"),
        ("OPTIONS", "/api/documents"),
        ("GET", "/.well-known/oauth-authorization-server"),
        ("GET", "/privacy"),
    ],
)
async def test_other_origins_unchanged_byte_for_byte(monkeypatch, origin, method, path):
    async def call(app):
        async with asgi_client(app) as client:
            if method == "OPTIONS":
                return await client.options(path, headers=_preflight_headers(origin))
            return await client.get(path, headers={"Origin": origin})

    with_layer = await call(production_http_app(monkeypatch))
    without = await call(_app_without_layer(monkeypatch))
    assert _comparable(with_layer) == _comparable(without)
    if origin in FIRST_PARTY and method == "OPTIONS":
        assert with_layer.headers["access-control-allow-origin"] == origin
        assert with_layer.headers["access-control-allow-credentials"] == "true"


# ── wiring ───────────────────────────────────────────────────────────────────


def test_main_places_the_layer_directly_outside_cors_and_rate_limit(monkeypatch):
    from starlette.middleware.cors import CORSMiddleware

    from oncofiles.ratelimit import RateLimitMiddleware

    classes = [m.cls for m in main_wiring(monkeypatch)["middleware"]]
    assert classes.count(ProtocolCORSMiddleware) == 1
    i = classes.index(ProtocolCORSMiddleware)
    assert classes[i + 1] is CORSMiddleware
    assert i < classes.index(RateLimitMiddleware)

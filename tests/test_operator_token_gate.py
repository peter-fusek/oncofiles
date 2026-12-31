"""The operator token is taken only from the server itself.

From any other direct peer it is answered exactly like a wrong token, on
every route; forwarded headers never make a peer local. Invented token.
"""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from oncofiles import operator_token_gate as gate
from oncofiles import persistent_oauth

TOKEN = "operator-token-for-tests"


async def _echo(request):
    return JSONResponse({"auth": request.headers.get("authorization"), "refused": gate.refused()})


def _client(peer: str) -> TestClient:
    app = Starlette(
        routes=[Route("/x", _echo, methods=["GET", "POST"])],
        middleware=[Middleware(gate.OperatorTokenGate, token_getter=lambda: TOKEN)],
    )
    return TestClient(app, client=(peer, 40000))


@pytest.fixture(autouse=True)
def _gate_on(monkeypatch):
    monkeypatch.delenv(gate.PUBLIC_ENV, raising=False)


@pytest.mark.parametrize("peer", ["172.17.0.3", "10.0.0.5", "203.0.113.9", "testclient"])
def test_from_outside_the_token_becomes_an_unknown_one(peer):
    before = gate.counters()["refused_outside"]
    out = _client(peer).get("/x", headers={"Authorization": f"Bearer {TOKEN}"}).json()
    assert out["refused"] is True and TOKEN not in out["auth"]
    assert gate.counters()["refused_outside"] == before + 1
    assert gate.refused() is False  # never leaks into the next request


@pytest.mark.parametrize("peer", ["127.0.0.1", "::1"])
def test_from_the_server_itself_it_passes(peer):
    out = _client(peer).get("/x", headers={"Authorization": f"Bearer {TOKEN}"}).json()
    assert out == {"auth": f"Bearer {TOKEN}", "refused": False}


@pytest.mark.parametrize(
    "header", ["Bearer something-else", "Bearer onco_abc", "Basic abc", f"Bearer {TOKEN}x"]
)
def test_other_credentials_are_untouched(header):
    out = _client("203.0.113.9").get("/x", headers={"Authorization": header}).json()
    assert out == {"auth": header, "refused": False}


def test_forwarded_headers_never_make_a_peer_local():
    headers = {
        "Authorization": f"Bearer {TOKEN}",
        "X-Forwarded-For": "127.0.0.1",
        "Forwarded": "for=127.0.0.1",
        "X-Real-IP": "127.0.0.1",
    }
    assert _client("172.17.0.3").get("/x", headers=headers).json()["refused"] is True


def test_any_spelling_of_the_header_is_caught():
    for value in (f"bearer {TOKEN}", f"BEARER  {TOKEN} ", TOKEN):
        out = _client("172.17.0.3").get("/x", headers={"Authorization": value}).json()
        assert out["refused"] is True, value


def test_the_rollback_switch_restores_the_old_answer(monkeypatch):
    monkeypatch.setenv(gate.PUBLIC_ENV, "true")
    out = _client("203.0.113.9").get("/x", headers={"Authorization": f"Bearer {TOKEN}"}).json()
    assert out["refused"] is False
    monkeypatch.setenv(gate.PUBLIC_ENV, "yes")  # only the exact value
    out = _client("203.0.113.9").get("/x", headers={"Authorization": f"Bearer {TOKEN}"}).json()
    assert out["refused"] is True


def test_the_refusal_line_never_holds_the_token(caplog, monkeypatch):
    monkeypatch.setattr(gate, "_last_log", 0.0)
    monkeypatch.setattr(gate.time, "monotonic", lambda: 10_000.0)
    with caplog.at_level("WARNING", logger=gate.logger.name):
        _client("203.0.113.9").get("/x", headers={"Authorization": f"Bearer {TOKEN}"})
    assert "refused" in caplog.text and TOKEN not in caplog.text


async def test_token_verification_refuses_as_a_second_line():
    provider = persistent_oauth.PersistentOAuthProvider.__new__(
        persistent_oauth.PersistentOAuthProvider
    )
    provider._bearer_token, provider._db = TOKEN, None
    mark = gate._refused.set(True)
    try:
        assert await provider.verify_token(TOKEN) is None
        assert persistent_oauth._verified_caller_is_admin.get() is False
    finally:
        gate._refused.reset(mark)


async def test_the_real_app_answers_it_like_a_wrong_token(db, monkeypatch):
    """The production app with the real provider: from a peer that is not the
    server, the operator token and a wrong token get the same answer on /mcp
    and on a dashboard route; on loopback the token is still accepted."""
    import httpx
    from fastmcp.server.auth.auth import ClientRegistrationOptions

    from oncofiles import server

    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", TOKEN)
    monkeypatch.setattr(server, "MCP_BEARER_TOKEN", TOKEN)
    monkeypatch.setattr(server, "MCP_TRANSPORT", "streamable-http")
    provider = persistent_oauth.PersistentOAuthProvider(
        bearer_token=TOKEN,
        base_url="http://127.0.0.1",
        client_registration_options=ClientRegistrationOptions(enabled=True),
    )
    provider.set_db(db)
    monkeypatch.setattr(server.mcp, "auth", provider)

    @asynccontextmanager
    async def lifespan(_server):
        yield {"db": db, "files": None, "gdrive": None, "gmail": None, "calendar": None}

    monkeypatch.setattr(server.mcp, "_lifespan", lifespan)
    app = server.mcp.http_app(transport="streamable-http", stateless_http=True)
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "whoami"}}

    async def ask(peer, token, path="/mcp"):
        transport = httpx.ASGITransport(app=app, client=(peer, 40000))
        async with httpx.AsyncClient(transport=transport, base_url="http://app.test") as http:
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            if path == "/mcp":
                return await http.post(path, json=call, headers=headers)
            return await http.get(path, headers=headers)

    async with app.router.lifespan_context(app):
        for path in ("/mcp", "/api/schedules"):
            real = await ask("172.17.0.3", TOKEN, path)
            wrong = await ask("172.17.0.3", "not-the-token", path)
            assert real.status_code == wrong.status_code, path
            assert real.status_code == 401, path
            assert real.content == wrong.content, path
        inside = await ask("127.0.0.1", TOKEN, "/api/schedules")
        assert inside.status_code == 200


def test_the_app_installs_the_gate_outermost():
    from oncofiles import server

    app = server.mcp.http_app()
    assert app.user_middleware[0].cls is gate.OperatorTokenGate

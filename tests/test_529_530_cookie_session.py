"""#529 cookie-only dashboard session and #530 local Google ID token check.

#529: ``/dashboard/verify`` used to return the session token in its JSON body
and the dashboard kept it in ``sessionStorage``, readable by any injected
script. Now the HttpOnly ``__Host-oncofiles_session`` cookie is the only credential:
the body carries no token, the dashboard sends no Authorization header, and
the server reads the cookie for dashboard routes (the ``Bearer session:``
header and the operator bearer keep working for tests, scripts and ops). A
state-changing request whose cookie would arrive cross-origin gets no session.

#530: the Google ID token is verified locally with google-auth
(``verify_oauth2_token``), never via the remote ``tokeninfo`` endpoint. The
verifier is mocked here; no test reaches the network.

All identities and values are synthetic.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import httpx
import pytest
from google.auth import exceptions as google_exceptions
from starlette.applications import Starlette
from starlette.routing import Route

from oncofiles import config, dashboard_upload, google_id_token, server, session_revocation
from oncofiles.chat import core
from oncofiles.chat.core import ChatEvent
from oncofiles.database import Database
from tests.helpers import PRIMARY_TEST_UUID

BEARER = "synthetic-operator-token-529"
CLIENT_ID = "synthetic-client-529.apps.example.test"
CAREGIVER = "carer-529@example.test"
HOST = "oncofiles.example.test"
SRC = Path(__file__).resolve().parent.parent / "src" / "oncofiles"


@pytest.fixture(autouse=True)
def _http_mode(monkeypatch):
    for mod in ("oncofiles.config", "oncofiles.server"):
        monkeypatch.setattr(f"{mod}.MCP_BEARER_TOKEN", BEARER)
    monkeypatch.setattr(server, "MCP_TRANSPORT", "streamable-http")
    monkeypatch.setattr(server, "GOOGLE_OAUTH_CLIENT_ID", CLIENT_ID)
    server._rate_limits.clear()
    yield
    server._rate_limits.clear()


@pytest.fixture
async def cdb(db: Database) -> Database:
    await db.db.execute(
        "UPDATE patients SET slug = ?, caregiver_email = ? WHERE patient_id = ?",
        ("cookie-529", CAREGIVER, PRIMARY_TEST_UUID),
    )
    await db.db.commit()
    return db


def _app(db: Database) -> Starlette:
    app = Starlette(
        routes=[
            Route("/dashboard/verify", server.dashboard_verify, methods=["POST"]),
            Route("/api/logout", server.api_logout, methods=["POST"]),
            Route("/api/patients", server.api_list_patients, methods=["GET"]),
            Route("/api/upload", server.api_upload, methods=["POST"]),
            Route("/api/chat", server.api_chat, methods=["POST"]),
        ]
    )
    app.state.fastmcp_server = SimpleNamespace(_lifespan_result={"db": db, "files": None})
    return app


def _client(db: Database) -> httpx.AsyncClient:
    # https base URL: the cookie is Secure, so the client only sends it over https.
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app(db)), base_url=f"https://{HOST}"
    )


def _set_cookie(client: httpx.AsyncClient, email: str = CAREGIVER) -> str:
    token = server._make_session_token(email)
    client.cookies.set("__Host-oncofiles_session", quote(token, safe=""), domain=HOST)
    return token


def _verified(claims: dict | None = None, code: str = ""):
    return google_id_token.Verified(claims=claims, code=code)


def _claims(**over) -> dict:
    return {
        "iss": "https://accounts.google.com",
        "aud": CLIENT_ID,
        "email": CAREGIVER,
        "email_verified": True,
        "name": "Synthetic Carer",
        **over,
    }


# ── #529: verify sets the cookie only ─────────────────────────────────


async def test_verify_sets_only_the_cookie_and_no_token_in_the_body(cdb, monkeypatch):
    monkeypatch.setattr(google_id_token, "verify", lambda cred, cid: _verified(_claims()))
    async with _client(cdb) as client:
        resp = await client.post("/dashboard/verify", json={"credential": "synthetic-jwt"})
        assert resp.status_code == 200
        body = resp.json()
        # plus the account's stored language (2026-12-05), never a token
        assert body == {
            "ok": True,
            "email": CAREGIVER,
            "name": "Synthetic Carer",
            "ui_lang": "en",
            "ui_lang_source": "accept_language",
        }
        assert "session_token" not in body
        set_cookie = resp.headers["set-cookie"].lower()
        assert "__host-oncofiles_session=" in set_cookie  # lower-cased above
        assert "httponly" in set_cookie and "secure" in set_cookie
        assert "samesite=lax" in set_cookie
        cookie_value = client.cookies.get("__Host-oncofiles_session")
        assert cookie_value and cookie_value not in resp.text
        assert resp.headers.get("cache-control") == "no-store"
        # ... and that cookie alone is a working dashboard session.
        patients = await client.get("/api/patients")
        assert patients.status_code == 200
        ids = [p["patient_id"] for p in patients.json()["own"]]
        assert PRIMARY_TEST_UUID in ids


async def test_no_cookie_no_header_is_unauthorized(cdb):
    async with _client(cdb) as client:
        resp = await client.get("/api/patients")
    assert resp.status_code == 401


async def test_cookie_only_read(cdb):
    async with _client(cdb) as client:
        _set_cookie(client)
        resp = await client.get("/api/patients")
    assert resp.status_code == 200
    assert any(p["patient_id"] == PRIMARY_TEST_UUID for p in resp.json()["own"])


async def test_forged_or_expired_cookie_is_unauthorized(cdb, monkeypatch):
    async with _client(cdb) as client:
        client.cookies.set("__Host-oncofiles_session", "forged-synthetic-session", domain=HOST)
        assert (await client.get("/api/patients")).status_code == 401
    monkeypatch.setattr(server, "_SESSION_MAX_AGE", -10)
    async with _client(cdb) as client:
        _set_cookie(client)
        assert (await client.get("/api/patients")).status_code == 401


async def test_an_other_authorization_header_never_falls_back_to_the_cookie(cdb):
    async with _client(cdb) as client:
        _set_cookie(client)
        resp = await client.get("/api/patients", headers={"Authorization": "Bearer wrong"})
    assert resp.status_code == 401


async def test_bearer_session_header_still_works(cdb):
    token = server._make_session_token(CAREGIVER)
    async with _client(cdb) as client:
        resp = await client.get(
            "/api/patients", headers={"Authorization": f"Bearer session:{token}"}
        )
    assert resp.status_code == 200


async def test_operator_bearer_still_works(cdb):
    async with _client(cdb) as client:
        resp = await client.get("/api/patients", headers={"Authorization": f"Bearer {BEARER}"})
    assert resp.status_code == 200


# ── #529: writes with the cookie (upload XHR, chat stream) ─────────────


@pytest.fixture
def handled(monkeypatch):
    calls: list[tuple[str, list[str]]] = []

    async def fake(db, pid, uploads):
        calls.append((pid, [u.filename for u in uploads]))
        return dashboard_upload.Outcome(200, {"path": "curated_inbox", "uploaded": 1, "files": []})

    monkeypatch.setattr(dashboard_upload, "handle_upload", fake)
    return calls


def _upload(client: httpx.AsyncClient, **headers):
    return client.post(
        "/api/upload?patient_id=cookie-529",
        files={"files": ("synthetic.pdf", b"%PDF-1.4 synthetic", "application/pdf")},
        headers=headers,
    )


async def test_cookie_only_upload_write(cdb, handled):
    async with _client(cdb) as client:
        _set_cookie(client)
        resp = await _upload(
            client, **{"Sec-Fetch-Site": "same-origin", "Origin": f"https://{HOST}"}
        )
    assert resp.status_code == 200, resp.text
    assert handled == [(PRIMARY_TEST_UUID, ["synthetic.pdf"])]


@pytest.mark.parametrize(
    "headers",
    [
        {"Sec-Fetch-Site": "same-site"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Origin": "https://evil.example.test"},
        {"Origin": "https://docs.oncofiles.example.test"},
    ],
)
async def test_cross_origin_write_gets_no_cookie_session(cdb, handled, headers):
    async with _client(cdb) as client:
        _set_cookie(client)
        resp = await _upload(client, **headers)
    assert resp.status_code == 401
    assert handled == []


async def test_cross_origin_read_still_sees_the_cookie_session(cdb):
    """GET reads are safe methods: SameSite=Lax already decides, and a
    cross-site page cannot read the JSON answer."""
    async with _client(cdb) as client:
        _set_cookie(client)
        resp = await client.get("/api/patients", headers={"Sec-Fetch-Site": "same-site"})
    assert resp.status_code == 200


@pytest.fixture
def chat_on(monkeypatch):
    from oncofiles import chat_dashboard

    monkeypatch.setattr(config, "CHAT_ENABLED", True)
    monkeypatch.setattr(config, "CHAT_ALLOWED_EMAILS", (), raising=False)
    seen: list[str] = []

    async def answer(db, *, patient_id, principal, messages, lang):
        seen.append(patient_id)
        yield ChatEvent("status", {"status": "queued"})
        yield ChatEvent("delta", {"text": "synthetic answer"})
        yield ChatEvent("done", {"route": "router:labs", "citations": 0})

    monkeypatch.setattr(core, "answer", answer)
    core.reset_state()
    chat_dashboard.limiter.reset()
    yield seen
    core.reset_state()
    chat_dashboard.limiter.reset()


async def test_cookie_only_chat_stream(cdb, chat_on):
    body = {
        "patient_id": "cookie-529",
        "lang": "sk",
        "messages": [{"role": "user", "content": "Synthetic question?"}],
    }
    async with _client(cdb) as client:
        _set_cookie(client)
        resp = await client.post(
            "/api/chat",
            json=body,
            headers={"Sec-Fetch-Site": "same-origin", "Origin": f"https://{HOST}"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"].startswith("application/x-ndjson")
        types = [json.loads(line)["type"] for line in resp.text.splitlines() if line.strip()]
        assert "delta" in types and "done" in types
        assert chat_on == [PRIMARY_TEST_UUID]
        # Without the cookie the same request is not a session.
        client.cookies.clear()
        resp = await client.post("/api/chat", json=body)
        assert resp.status_code == 401


# ── #529: logout revokes the cookie's session ─────────────────────────


async def test_logout_revokes_the_cookie_session(cdb):
    async with _client(cdb) as client:
        token = _set_cookie(client)
        assert (await client.get("/api/patients")).status_code == 200
        resp = await client.post("/api/logout", headers={"Sec-Fetch-Site": "same-origin"})
        assert resp.status_code == 200
        assert "max-age=0" in resp.headers["set-cookie"].lower()
    parsed = server._parse_session_token(token)
    assert parsed is not None and session_revocation.is_revoked(parsed[2])
    assert server._verify_session_token(token) is None
    # The revoked token, replayed as a cookie, no longer authenticates.
    async with _client(cdb) as client:
        client.cookies.set("__Host-oncofiles_session", quote(token, safe=""), domain=HOST)
        assert (await client.get("/api/patients")).status_code == 401


async def test_cross_site_logout_revokes_nothing(cdb):
    async with _client(cdb) as client:
        token = _set_cookie(client)
        resp = await client.post("/api/logout", headers={"Sec-Fetch-Site": "cross-site"})
    assert resp.status_code == 200
    assert server._verify_session_token(token) == CAREGIVER


# ── #530: local ID token verification ─────────────────────────────────


@pytest.mark.parametrize(
    ("code", "status", "error"),
    [
        ("invalid", 401, "invalid Google token"),
        ("audience", 401, "invalid token audience"),
        ("unavailable", 500, "token verification failed"),
    ],
)
async def test_verify_route_error_shapes(cdb, monkeypatch, code, status, error):
    monkeypatch.setattr(google_id_token, "verify", lambda cred, cid: _verified(code=code))
    async with _client(cdb) as client:
        resp = await client.post("/dashboard/verify", json={"credential": "synthetic-jwt"})
        assert resp.status_code == status
        assert resp.json() == {"error": error}
        assert "set-cookie" not in resp.headers
        assert client.cookies.get("__Host-oncofiles_session") is None


async def test_verify_route_refuses_unverified_email(cdb, monkeypatch):
    monkeypatch.setattr(
        google_id_token, "verify", lambda cred, cid: _verified(_claims(email_verified=False))
    )
    async with _client(cdb) as client:
        resp = await client.post("/dashboard/verify", json={"credential": "synthetic-jwt"})
    assert resp.status_code == 401 and resp.json() == {"error": "email not verified"}


async def test_verify_route_passes_the_configured_client_id(cdb, monkeypatch):
    seen = []

    def fake(cred, cid):
        seen.append((cred, cid))
        return _verified(_claims())

    monkeypatch.setattr(google_id_token, "verify", fake)
    async with _client(cdb) as client:
        await client.post("/dashboard/verify", json={"credential": "synthetic-jwt"})
    assert seen == [("synthetic-jwt", CLIENT_ID)]


def _patch_lib(monkeypatch, *, result=None, exc=None):
    calls = []

    def fake(token, request, audience=None, clock_skew_in_seconds=0):
        calls.append({"token": token, "audience": audience, "skew": clock_skew_in_seconds})
        if exc is not None:
            raise exc
        return result

    monkeypatch.setattr(google_id_token.id_token, "verify_oauth2_token", fake)
    return calls


def test_verifier_accepts_a_valid_token(monkeypatch):
    calls = _patch_lib(monkeypatch, result=_claims())
    out = google_id_token.verify("synthetic-jwt", CLIENT_ID)
    assert out.claims == _claims() and out.code == ""
    assert calls == [
        {"token": "synthetic-jwt", "audience": CLIENT_ID, "skew": google_id_token.CLOCK_SKEW_S}
    ]


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (ValueError("Token expired, 1 < 2"), "invalid"),
        (ValueError("Could not verify token signature."), "invalid"),
        (ValueError("Token has wrong audience other.example.test, expected one of"), "audience"),
        (google_exceptions.MalformedError("Wrong number of segments in token"), "invalid"),
        (google_exceptions.GoogleAuthError("Wrong issuer."), "invalid"),
        (google_exceptions.TransportError("certs unreachable"), "unavailable"),
        (RuntimeError("surprise"), "unavailable"),
    ],
)
def test_verifier_maps_library_errors(monkeypatch, exc, code):
    _patch_lib(monkeypatch, exc=exc)
    out = google_id_token.verify("synthetic-jwt", CLIENT_ID)
    assert out.claims is None and out.code == code


@pytest.mark.parametrize(
    ("claims", "code"),
    [
        (_claims(iss="https://evil.example.test"), "invalid"),
        (_claims(aud="another-client.example.test"), "audience"),
    ],
)
def test_verifier_rechecks_issuer_and_audience(monkeypatch, claims, code):
    _patch_lib(monkeypatch, result=claims)
    assert google_id_token.verify("synthetic-jwt", CLIENT_ID).code == code


def test_verifier_refuses_empty_input_without_calling_the_library(monkeypatch):
    calls = _patch_lib(monkeypatch, result=_claims())
    assert google_id_token.verify("", CLIENT_ID).code == "invalid"
    assert google_id_token.verify("synthetic-jwt", "").code == "invalid"
    assert calls == []


def test_no_tokeninfo_call_anywhere():
    for path in SRC.rglob("*.py"):
        assert "oauth2.googleapis.com/tokeninfo" not in path.read_text(), path


# ── dashboard.js never holds the token ────────────────────────────────


def test_dashboard_js_keeps_no_session_token():
    js = (SRC / "dashboard.js").read_text()
    for needle in (
        "session_token",
        "Bearer session:",
        "authHeader",
        "sessionStorage.setItem('oncofiles_token'",
        "X-Dashboard-Token",
        "setRequestHeader('Authorization'",
    ):
        assert needle not in js, needle
    # Migration: a token an older dashboard left behind is removed, never read.
    assert "sessionStorage.removeItem('oncofiles_token')" in js
    assert "sessionStorage.getItem('oncofiles_token')" not in js


# ── #898: the consent flow reads the cookie /dashboard/verify sets ────


async def test_consent_flow_uses_the_cookie_from_verify(cdb, monkeypatch):
    from oncofiles.persistent_oauth import PersistentOAuthProvider, _binding_for_code
    from tests import test_898_oauth_unbound_token as t898

    monkeypatch.setattr("oncofiles.config.MCP_OAUTH_ALLOW_UNBOUND", False)
    monkeypatch.setattr("oncofiles.config.MCP_OAUTH_EXTRA_REDIRECT_URIS", ())
    _binding_for_code.clear()
    server._consumed_consent_nonces.clear()
    server._consent_nonces_per_tid.clear()
    provider = PersistentOAuthProvider(db=cdb)
    await provider.register_client(t898._client_info())
    monkeypatch.setattr("oncofiles.server.auth", provider)

    monkeypatch.setattr(google_id_token, "verify", lambda cred, cid: _verified(_claims()))
    async with _client(cdb) as client:
        resp = await client.post("/dashboard/verify", json={"credential": "synthetic-jwt"})
        assert resp.status_code == 200
        cookie = "__Host-oncofiles_session=" + client.cookies.get("__Host-oncofiles_session")

    app = t898._FastMCPLike(provider)
    start, page = await t898._call(app, qs=t898._qs("chal-529"), cookie=cookie)
    assert start["status"] == 200 and CAREGIVER in page.decode("utf-8")
    start, _ = await t898._consent(app, page, cookie)
    assert app.calls == ["GET /authorize"] and len(app.codes) == 1
    client_info = await provider.get_client(t898.CLIENT_ID)
    auth_code = await provider.load_authorization_code(client_info, app.codes[0])
    await provider.exchange_authorization_code(client_info, auth_code)
    rows = await t898._token_rows(cdb)
    assert {r["user_email"] for r in rows} == {CAREGIVER}
    _binding_for_code.clear()
    server._consumed_consent_nonces.clear()
    server._consent_nonces_per_tid.clear()

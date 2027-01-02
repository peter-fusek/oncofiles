"""#1217 / #1219: sharing hardening on top of #1173 slice A.

#1217: a read-only viewer's own AI connector (MCP) is OFF per invitation
unless the owner allows it; the dashboard read-only view is unaffected.
#1219: an accepted grant is bound to the Google account (keyed hash of the ID
token ``sub``) that accepted it and ends after twelve months unless renewed.

Invented patients, addresses and Google account ids only (example.test).
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, quote, urlparse

import httpx
import pytest
from mcp.server.auth.provider import AuthorizationParams
from mcp.shared.auth import OAuthClientInformationFull
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from oncofiles import google_id_token, server, session_revocation, sharing
from oncofiles.database import Database
from oncofiles.persistent_oauth import (
    PersistentOAuthProvider,
    _binding_for_code,
    _verified_viewer_grants,
    consented_binding,
    token_digest,
)
from tests.helpers import PRIMARY_TEST_UUID, make_doc

OWNER = "owner-1217@example.test"
VIEWER = "viewer-1217@example.test"
SUB = "100000000000000001217"  # invented Google account id of the viewer
OTHER_SUB = "100000000000000009999"  # another Google account, same address
A = PRIMARY_TEST_UUID
BEARER = "synthetic-bearer-1217"
CLIENT_ID = "synthetic-client-1217.apps.example.test"
MCP_CLIENT = "synthetic-connector-1217"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
HOST = "oncofiles.example.test"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("SHARING_ENABLED", "true")
    monkeypatch.setenv("HOLDING_STORE_SECRET", "synthetic-holding-secret-1217")
    for mod in ("oncofiles.config", "oncofiles.server"):
        monkeypatch.setattr(f"{mod}.MCP_BEARER_TOKEN", BEARER)
    monkeypatch.setattr("oncofiles.config.MCP_OAUTH_ALLOW_UNBOUND", False)
    monkeypatch.setattr(server, "MCP_TRANSPORT", "streamable-http")
    monkeypatch.setattr(server, "GOOGLE_OAUTH_CLIENT_ID", CLIENT_ID)
    monkeypatch.setattr("oncofiles.mailer.is_configured", lambda: True)
    monkeypatch.setattr("oncofiles.mailer.send_mail", AsyncMock(return_value=True))
    sharing._touched.clear()
    server._rate_limits.clear()
    _binding_for_code.clear()
    yield
    _binding_for_code.clear()
    server._rate_limits.clear()


@pytest.fixture
async def hdb(db: Database) -> Database:
    await db.db.execute(
        "UPDATE patients SET slug = ?, display_name = ?, caregiver_email = ? WHERE patient_id = ?",
        ("harden-a", "Hardy Invented", OWNER, A),
    )
    await db.db.commit()
    await db.insert_document(
        make_doc(file_id="harden-a-1", filename="20310505_A_SynthClinic_Labs_HardenA.pdf"),
        patient_id=A,
    )
    return db


def _subh(sub: str = SUB) -> str | None:
    return sharing.sub_hash(sub)


async def _invite(db, **kw) -> int:
    res = await sharing.invite(
        db, patient=await db.get_patient(A), owner_email=OWNER, invitee_email=VIEWER, **kw
    )
    assert res["ok"], res
    return res["member_id"]


async def _invite_and_accept(db, *, sub: str = SUB, **kw) -> int:
    mid = await _invite(db, **kw)
    res = await sharing.decide(db, VIEWER, mid, accept=True, sub_hash=_subh(sub))
    assert res["ok"], res
    return mid


# ── #1219: Google-sub binding ────────────────────────────────────────────


def test_sub_hash_is_keyed_and_fails_closed(monkeypatch):
    h = _subh()
    assert h and len(h) == 32 and SUB not in h
    assert _subh(OTHER_SUB) != h
    assert sharing.sub_hash("") is None and sharing.sub_hash(None) is None
    monkeypatch.setenv("HOLDING_STORE_SECRET", "another-synthetic-secret")
    assert _subh() != h  # keyed: another secret, another hash
    monkeypatch.delenv("HOLDING_STORE_SECRET")
    assert _subh() is None


async def test_acceptance_stores_the_sub_hash_and_the_access_end(hdb):
    mid = await _invite_and_accept(hdb)
    row = await hdb.get_patient_member(mid, patient_id=A)
    assert row["google_sub_hash"] == _subh()
    assert SUB not in json.dumps({k: str(v) for k, v in row.items()})
    end = datetime.strptime(row["access_expires_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    days = (end - datetime.now(UTC)).days
    assert sharing.ACCESS_TTL_DAYS - 1 <= days <= sharing.ACCESS_TTL_DAYS


async def test_accept_without_a_sub_hash_is_refused(hdb):
    mid = await _invite(hdb)
    assert await sharing.decide(hdb, VIEWER, mid, accept=True, sub_hash=None) == {
        "ok": False,
        "code": "sign_in_again",
    }
    assert (await hdb.get_patient_member(mid, patient_id=A))["status"] == "pending"
    # declining needs no sub
    assert (await sharing.decide(hdb, VIEWER, mid, accept=False, sub_hash=None))["ok"]
    with pytest.raises(ValueError):
        await hdb.decide_invitation(mid, email_hash="x", accept=True, now="2031-07-19T04:05:06Z")


async def test_same_address_with_another_google_account_gets_nothing(hdb):
    await _invite_and_accept(hdb)
    assert list(await sharing.viewer_grants(hdb, VIEWER, sub_hash=_subh())) == [A]
    assert await sharing.viewer_grants(hdb, VIEWER, sub_hash=_subh(OTHER_SUB)) == {}
    assert await sharing.viewer_grants(hdb, VIEWER, sub_hash=None) == {}
    assert await sharing.viewer_member(hdb, VIEWER, A, sub_hash=_subh(OTHER_SUB)) is None


async def test_row_accepted_before_the_binding_grants_nothing(hdb):
    """An accepted row with no stored sub hash (pre-migration) is no grant."""
    mid = await _invite_and_accept(hdb)
    await hdb.db.execute("UPDATE patient_members SET google_sub_hash = NULL WHERE id = ?", (mid,))
    await hdb.db.commit()
    assert await sharing.viewer_grants(hdb, VIEWER, sub_hash=_subh()) == {}


# ── #1219: expiry + renewal ──────────────────────────────────────────────


async def _expire(db, mid):
    past = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    await db.db.execute(
        "UPDATE patient_members SET access_expires_at = ? WHERE id = ?", (past, mid)
    )
    await db.db.commit()


async def test_expired_access_is_refused_and_the_owner_renews_it(hdb):
    mid = await _invite_and_accept(hdb)
    await _expire(hdb, mid)
    assert await sharing.viewer_grants(hdb, VIEWER, sub_hash=_subh()) == {}
    (member,) = await sharing.list_members(hdb, A)
    assert member["status"] == "access_expired"
    res = await sharing.renew_access(
        hdb, patient=await hdb.get_patient(A), owner_email=OWNER, member_id=mid
    )
    assert res["ok"] and res["access_expires_at"] > datetime.now(UTC).strftime("%Y")
    assert list(await sharing.viewer_grants(hdb, VIEWER, sub_hash=_subh())) == [A]
    (member,) = await sharing.list_members(hdb, A)
    assert member["status"] == "accepted"


async def test_renew_refuses_pending_and_foreign_rows(hdb):
    mid = await _invite(hdb)
    patient = await hdb.get_patient(A)
    assert (await sharing.renew_access(hdb, patient=patient, owner_email=OWNER, member_id=mid))[
        "code"
    ] == "not_accepted"
    assert (
        await sharing.renew_access(hdb, patient=patient, owner_email=OWNER, member_id=mid + 99)
    )["code"] == "not_found"


# ── #1217: AI connector flag ─────────────────────────────────────────────


async def test_invitation_ai_connector_is_off_by_default_and_only_true_turns_it_on(hdb):
    mid = await _invite(hdb)
    assert (await hdb.get_patient_member(mid, patient_id=A))["is_ai_connector_allowed"] == 0
    await sharing.revoke(hdb, patient=await hdb.get_patient(A), owner_email=OWNER, member_id=mid)
    mid = await _invite(hdb, allow_ai_connector="true")  # a string is not the boolean
    assert (await hdb.get_patient_member(mid, patient_id=A))["is_ai_connector_allowed"] == 0
    await sharing.revoke(hdb, patient=await hdb.get_patient(A), owner_email=OWNER, member_id=mid)
    mid = await _invite(hdb, allow_ai_connector=True)
    assert (await hdb.get_patient_member(mid, patient_id=A))["is_ai_connector_allowed"] == 1


async def test_mcp_grant_needs_the_flag_dashboard_grant_does_not(hdb):
    mid = await _invite_and_accept(hdb)
    assert list(await sharing.viewer_grants(hdb, VIEWER, sub_hash=_subh())) == [A]
    assert await sharing.viewer_grants(hdb, VIEWER, sub_hash=_subh(), for_mcp=True) == {}
    patient = await hdb.get_patient(A)
    res = await sharing.set_ai_connector(
        hdb, patient=patient, owner_email=OWNER, member_id=mid, allowed=True
    )
    assert res == {"ok": True, "member_id": mid, "allow_ai_connector": True}
    assert list(await sharing.viewer_grants(hdb, VIEWER, sub_hash=_subh(), for_mcp=True)) == [A]
    # the sub binding still applies over MCP
    assert await sharing.viewer_grants(hdb, VIEWER, sub_hash=_subh(OTHER_SUB), for_mcp=True) == {}
    await sharing.set_ai_connector(
        hdb, patient=patient, owner_email=OWNER, member_id=mid, allowed=False
    )
    assert await sharing.viewer_grants(hdb, VIEWER, sub_hash=_subh(), for_mcp=True) == {}
    # a non-boolean is refused and changes nothing
    bad = await sharing.set_ai_connector(
        hdb, patient=patient, owner_email=OWNER, member_id=mid, allowed="yes"
    )
    assert bad == {"ok": False, "code": "bad_request"}


async def test_ai_connector_audit_row_has_no_address(hdb):
    mid = await _invite_and_accept(hdb)
    await sharing.set_ai_connector(
        hdb, patient=await hdb.get_patient(A), owner_email=OWNER, member_id=mid, allowed=True
    )
    async with hdb.db.execute(
        "SELECT input_summary FROM activity_log WHERE tool_name = 'sharing_ai_connector'"
    ) as cur:
        (row,) = [dict(r) for r in await cur.fetchall()]
    assert OWNER not in row["input_summary"] and VIEWER not in row["input_summary"]
    assert json.loads(row["input_summary"])["ai_connector"] is True


# ── session token carries the sub hash ───────────────────────────────────


def test_session_token_carries_the_sub_hash_inside_the_signed_tid():
    h = _subh()
    token = server._make_session_token(VIEWER, h)
    assert server._verify_session_token(token) == VIEWER
    assert server._session_sub_hash(token) == h
    tid = server._parse_session_token(token)[2]
    assert tid.endswith("~" + h) and len(tid.split("~")[0]) == 16
    # without a sub, the old shape
    plain = server._make_session_token(VIEWER)
    assert server._session_sub_hash(plain) is None
    assert "~" not in server._parse_session_token(plain)[2]
    # a swapped sub breaks the signature
    email, expiry, _tid, sig, sep = server._parse_session_token(token)
    forged = sep.join([email, str(expiry), tid.split("~")[0] + "~" + _subh(OTHER_SUB), sig])
    assert server._verify_session_token(forged, log=False) is None


async def test_a_session_with_the_sub_hash_is_still_revocable(db):
    token = server._make_session_token(VIEWER, _subh())
    tid, expiry = server._extract_session_tid_and_expiry(token)
    await session_revocation.revoke(db.db, tid, expiry)
    try:
        assert server._verify_session_token(token, log=False) is None
    finally:
        session_revocation._reset_for_tests()


# ── dashboard end to end (verify → accept → read) ────────────────────────


def _app(db: Database) -> Starlette:
    app = Starlette(
        routes=[
            Route("/dashboard/verify", server.dashboard_verify, methods=["POST"]),
            Route("/api/documents", server.api_documents, methods=["GET"]),
            Route("/api/invitations", server.api_invitations, methods=["GET"]),
            Route("/api/invitations/accept", server.api_invitations_accept, methods=["POST"]),
            Route("/api/members/ai-connector", server.api_members_ai_connector, methods=["POST"]),
            Route("/api/members/renew", server.api_members_renew, methods=["POST"]),
        ]
    )
    app.state.fastmcp_server = SimpleNamespace(_lifespan_result={"db": db, "files": None})
    return app


def _client(db) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app(db)), base_url=f"https://{HOST}"
    )


def _claims(sub: str, email: str = VIEWER) -> dict:
    return {
        "iss": "https://accounts.google.com",
        "aud": CLIENT_ID,
        "sub": sub,
        "email": email,
        "email_verified": True,
        "name": "Synthetic Person",
    }


async def _sign_in(client, monkeypatch, sub: str, email: str = VIEWER):
    monkeypatch.setattr(
        google_id_token,
        "verify",
        lambda cred, cid: google_id_token.Verified(claims=_claims(sub, email)),
    )
    client.cookies.clear()
    resp = await client.post("/dashboard/verify", json={"credential": "synthetic-jwt"})
    assert resp.status_code == 200


SAME_ORIGIN = {"sec-fetch-site": "same-origin"}


async def test_dashboard_grant_follows_the_google_account(hdb, monkeypatch):
    mid = await _invite(hdb)
    async with _client(hdb) as client:
        await _sign_in(client, monkeypatch, SUB)
        cards = (await client.get("/api/invitations")).json()["invitations"]
        assert [c["id"] for c in cards] == [mid]
        accepted = await client.post(
            "/api/invitations/accept", json={"member_id": mid}, headers=SAME_ORIGIN
        )
        assert accepted.status_code == 200, accepted.text
        ok = await client.get("/api/documents", params={"patient_id": "harden-a"})
        assert ok.status_code == 200
        assert ok.json()["documents"], "the accepting account reads the documents"
        # the same address with another Google account: no grant at all
        await _sign_in(client, monkeypatch, OTHER_SUB)
        other = await client.get("/api/documents", params={"patient_id": "harden-a"})
        assert other.json().get("documents", []) == []
        # back to the accepting account, then the access ends
        await _sign_in(client, monkeypatch, SUB)
        await _expire(hdb, mid)
        ended = await client.get("/api/documents", params={"patient_id": "harden-a"})
        assert ended.json().get("documents", []) == []


async def test_dashboard_read_does_not_need_the_ai_flag(hdb, monkeypatch):
    mid = await _invite(hdb)  # AI connector off
    async with _client(hdb) as client:
        await _sign_in(client, monkeypatch, SUB)
        await client.post("/api/invitations/accept", json={"member_id": mid}, headers=SAME_ORIGIN)
        resp = await client.get("/api/documents", params={"patient_id": "harden-a"})
        assert resp.json()["documents"]


async def test_a_session_without_the_sub_hash_must_sign_in_again(hdb):
    mid = await _invite(hdb)
    async with _client(hdb) as client:
        token = server._make_session_token(VIEWER)  # an older session: no sub hash
        client.cookies.set("__Host-oncofiles_session", quote(token, safe=""), domain=HOST)
        resp = await client.post(
            "/api/invitations/accept", json={"member_id": mid}, headers=SAME_ORIGIN
        )
    assert resp.status_code == 409 and resp.json() == {"error": "sign_in_again"}


# ── owner routes ─────────────────────────────────────────────────────────


def _request(db, body):
    request = MagicMock()
    request.query_params = {}
    request.headers = {"authorization": "Bearer session:synthetic"}
    request.app.state.fastmcp_server._lifespan_result = {"db": db, "files": None}
    request.json = AsyncMock(return_value=body)
    return request


@contextmanager
def _caller(email, sub=SUB):
    unauthorized = JSONResponse({"error": "unauthorized"}, status_code=401)
    with (
        patch.object(server, "_get_dashboard_email", return_value=email),
        patch.object(server, "_get_dashboard_sub_hash", return_value=_subh(sub)),
        patch.object(server, "_check_bearer", return_value=unauthorized),
        patch.object(server, "_is_admin_email", return_value=False),
        patch.object(server, "_cross_origin", return_value=None),
    ):
        yield


async def test_the_patient_list_says_where_my_assistant_is_allowed(hdb):
    mid = await _invite_and_accept(hdb)
    patient = await hdb.get_patient(A)
    seen = []
    for allowed in (False, True, False):
        await sharing.set_ai_connector(
            hdb, patient=patient, owner_email=OWNER, member_id=mid, allowed=allowed
        )
        with _caller(VIEWER):
            data = json.loads((await server.api_list_patients(_get(hdb))).body)
        seen.append([p["ai_connector"] for p in data["shared"]])
    assert seen == [[False], [True], [False]]


async def test_owner_toggles_the_ai_connector_and_renews(hdb):
    mid = await _invite_and_accept(hdb)
    with _caller(OWNER):
        on = await server.api_members_ai_connector(
            _request(hdb, {"patient_id": "harden-a", "member_id": mid, "allowed": True})
        )
        assert on.status_code == 200, on.body
        await _expire(hdb, mid)
        renewed = await server.api_members_renew(
            _request(hdb, {"patient_id": "harden-a", "member_id": mid})
        )
        assert renewed.status_code == 200
        listed = json.loads((await server.api_members(_get(hdb))).body)
    (member,) = listed["members"]
    assert member["allow_ai_connector"] is True and member["status"] == "accepted"
    assert listed["access_ttl_days"] == sharing.ACCESS_TTL_DAYS


def _get(db):
    request = MagicMock()
    request.query_params = {"patient_id": "harden-a"}
    request.headers = {"authorization": "Bearer session:synthetic"}
    request.app.state.fastmcp_server._lifespan_result = {"db": db, "files": None}
    return request


@pytest.mark.parametrize("who", [VIEWER, "stranger-1217@example.test"])
async def test_only_the_owner_may_toggle_or_renew(hdb, who):
    mid = await _invite_and_accept(hdb)
    with _caller(who):
        for route, body in (
            (server.api_members_ai_connector, {"member_id": mid, "allowed": True}),
            (server.api_members_renew, {"member_id": mid}),
        ):
            resp = await route(_request(hdb, {"patient_id": "harden-a", **body}))
            assert resp.status_code in (403, 404), (route.__name__, resp.status_code)
    row = await hdb.get_patient_member(mid, patient_id=A)
    assert row["is_ai_connector_allowed"] == 0


# ── MCP end to end: consent → token → verify_token ───────────────────────


def _client_info():
    return OAuthClientInformationFull(
        client_id=MCP_CLIENT,
        client_secret="synthetic-secret",
        client_name="Synthetic Connector",
        redirect_uris=[REDIRECT],
        grant_types=["authorization_code", "refresh_token"],
        token_endpoint_auth_method="client_secret_post",
    )


async def _mcp_token(db, *, sub_hash, email=VIEWER):
    provider = PersistentOAuthProvider(db=db)
    await provider.register_client(_client_info())
    client = await provider.get_client(MCP_CLIENT)
    params = AuthorizationParams(
        state="s",
        scopes=[],
        code_challenge="chal-1217",
        code_challenge_method="S256",
        redirect_uri=REDIRECT,
        redirect_uri_provided_explicitly=True,
    )
    with consented_binding(email, MCP_CLIENT, "chal-1217", REDIRECT, sub_hash=sub_hash):
        loc = await provider.authorize(client, params)
    code = parse_qs(urlparse(loc).query)["code"][0]
    auth_code = await provider.load_authorization_code(client, code)
    tok = await provider.exchange_authorization_code(client, auth_code)
    return provider, client, tok


async def _grants_for(provider, token) -> dict:
    assert await provider.verify_token(token) is not None
    return dict(_verified_viewer_grants.get())


async def test_mcp_viewer_without_the_flag_gets_no_patient(hdb):
    await _invite_and_accept(hdb)
    provider, _client, tok = await _mcp_token(hdb, sub_hash=_subh())
    assert await _grants_for(provider, tok.access_token) == {}


async def test_mcp_viewer_with_the_flag_gets_the_patient(hdb):
    mid = await _invite_and_accept(hdb, allow_ai_connector=True)
    provider, _client, tok = await _mcp_token(hdb, sub_hash=_subh())
    assert await _grants_for(provider, tok.access_token) == {A: mid}
    # the owner switches it off: the next call has no grant
    await sharing.set_ai_connector(
        hdb, patient=await hdb.get_patient(A), owner_email=OWNER, member_id=mid, allowed=False
    )
    assert await _grants_for(provider, tok.access_token) == {}


async def test_mcp_token_of_another_google_account_gets_nothing(hdb):
    await _invite_and_accept(hdb, allow_ai_connector=True)
    provider, _client, tok = await _mcp_token(hdb, sub_hash=_subh(OTHER_SUB))
    assert await _grants_for(provider, tok.access_token) == {}
    unbound_provider, _unused, unbound = await _mcp_token(hdb, sub_hash=None)
    assert await _grants_for(unbound_provider, unbound.access_token) == {}


async def test_mcp_expired_access_gets_nothing(hdb):
    mid = await _invite_and_accept(hdb, allow_ai_connector=True)
    provider, _client, tok = await _mcp_token(hdb, sub_hash=_subh())
    await _expire(hdb, mid)
    assert await _grants_for(provider, tok.access_token) == {}


async def test_sub_binding_is_persisted_and_survives_a_refresh(hdb):
    mid = await _invite_and_accept(hdb, allow_ai_connector=True)
    provider, client, tok = await _mcp_token(hdb, sub_hash=_subh())
    async with hdb.db.execute("SELECT DISTINCT user_sub_hash FROM mcp_oauth_tokens") as cur:
        assert [r[0] for r in await cur.fetchall()] == [_subh()]
    refresh = await provider.load_refresh_token(client, tok.refresh_token)
    new = await provider.exchange_refresh_token(client, refresh, [])
    async with hdb.db.execute(
        "SELECT user_sub_hash FROM mcp_oauth_tokens WHERE token = ?",
        (token_digest(new.access_token),),
    ) as cur:
        assert (await cur.fetchone())[0] == _subh()
    assert await _grants_for(provider, new.access_token) == {A: mid}


async def test_consent_binds_the_session_sub_hash(hdb):
    """The /authorize/consent POST passes the session's sub hash on to the
    binding (the middleware reads it from the signed tid)."""
    token = server._make_session_token(VIEWER, _subh())
    tid = server._parse_session_token(token)[2]
    assert server._tid_sub_hash(tid) == _subh()
    assert server._tid_sub_hash(tid.split("~")[0]) is None
    assert server._tid_sub_hash("") is None


async def test_consent_middleware_binds_the_sub_hash_end_to_end(hdb, monkeypatch):
    """GET /authorize → consent page → POST /authorize/consent with a viewer
    session that carries the sub hash → the minted token row holds it."""
    from tests import test_898_oauth_unbound_token as t898

    server._consumed_consent_nonces.clear()
    server._consent_nonces_per_tid.clear()
    mid = await _invite_and_accept(hdb, allow_ai_connector=True)
    provider = PersistentOAuthProvider(db=hdb)
    await provider.register_client(_client_info().model_copy(update={"client_id": t898.CLIENT_ID}))
    monkeypatch.setattr("oncofiles.server.auth", provider)
    app = t898._FastMCPLike(provider)
    cookie = "__Host-oncofiles_session=" + quote(
        server._make_session_token(VIEWER, _subh()), safe=""
    )
    _, page = await t898._call(app, qs=t898._qs("chal-e2e"), cookie=cookie)
    await t898._consent(app, page, cookie)
    assert len(app.codes) == 1
    client = await provider.get_client(t898.CLIENT_ID)
    auth_code = await provider.load_authorization_code(client, app.codes[0])
    tok = await provider.exchange_authorization_code(client, auth_code)
    assert await _grants_for(provider, tok.access_token) == {A: mid}

"""#1557: the MCP OAuth grant as the key, with "Connected assistants".

Locks: migration 145 (grant columns), a grant id that survives refresh
rotation, the account's grant list (no token, no digest, the client name as
supplied), ``last_used_at`` at most hourly, soft revoke of one grant and of all
(the next tool call and the next refresh fail, also in a second container,
rows marked not deleted, not restored at startup), the dashboard routes
(session only, same-origin, one activity_log row), erasure of an account's
last record, and the new-grant notice e-mail (flag, once, language, no
patient data; fake SMTP). Synthetic accounts and values only.
"""

from __future__ import annotations

import json
import time
from email import message_from_string
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from mcp.server.auth.provider import AuthorizationParams, TokenError
from mcp.shared.auth import OAuthClientInformationFull
from starlette.requests import Request

from oncofiles import (
    account_prefs,
    connected_assistants,
    mailer,
    patient_erasure,
    persistent_oauth,
    server,
)
from oncofiles.persistent_oauth import (
    PersistentOAuthProvider,
    _binding_for_code,
    consented_binding,
    token_digest,
)
from tests import fake_smtp
from tests.test_856_data_rights import (  # noqa: F401 (fixtures)
    A_EMAIL,
    A_SLUG,
    B_EMAIL,
    A,
    fake_copy,
    fake_revoke,
    two,
)

CLAUDE = "synthetic-claude-1557"
GPT = "synthetic-gpt-1557"
CLAUDE_REDIRECT = "https://claude.ai/api/mcp/auth_callback"
GPT_REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"
OWNER = "owner-1557@example.test"
OTHER = "other-1557@example.test"
TWO_HOURS_S = 2 * 3600
STALE_GRANT_AGE_S = 2 * 86400


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr("oncofiles.config.MCP_OAUTH_ALLOW_UNBOUND", False)
    monkeypatch.delenv("OAUTH_GRANT_NOTICE_ENABLED", raising=False)
    _binding_for_code.clear()
    persistent_oauth._last_used_touch.clear()
    yield
    _binding_for_code.clear()
    persistent_oauth._last_used_touch.clear()


def _client(client_id, redirect, name):
    return OAuthClientInformationFull(
        client_id=client_id,
        client_secret="synthetic-secret",
        client_name=name,
        redirect_uris=[redirect],
        grant_types=["authorization_code", "refresh_token"],
        token_endpoint_auth_method="client_secret_post",
    )


async def _provider(db, monkeypatch=None):
    p = PersistentOAuthProvider(db=db)
    await p.register_client(_client(CLAUDE, CLAUDE_REDIRECT, "Synthetic Assistant"))
    await p.register_client(_client(GPT, GPT_REDIRECT, "Synthetic GPT Helper"))
    if monkeypatch is not None:
        monkeypatch.setattr(server, "auth", p)
    return p


@pytest.fixture
async def provider(db, monkeypatch):
    return await _provider(db, monkeypatch)


async def _grant(p, email, *, client_id=CLAUDE, challenge="chal-1557"):
    redirect = CLAUDE_REDIRECT if client_id == CLAUDE else GPT_REDIRECT
    client = await p.get_client(client_id)
    params = AuthorizationParams(
        state="s",
        scopes=[],
        code_challenge=challenge,
        code_challenge_method="S256",
        redirect_uri=redirect,
        redirect_uri_provided_explicitly=True,
    )
    with consented_binding(email, client_id, challenge, redirect):
        loc = await p.authorize(client, params)
    code = parse_qs(urlparse(loc).query)["code"][0]
    auth_code = await p.load_authorization_code(client, code)
    return client, await p.exchange_authorization_code(client, auth_code)


async def _rows(db) -> list[dict]:
    async with db.db.execute(
        "SELECT token, token_type, user_email, grant_uuid, granted_at, last_used_at, "
        "revoked_at, notice_sent_at FROM mcp_oauth_tokens ORDER BY token"
    ) as cur:
        return [dict(r) for r in await cur.fetchall()]


async def _row(db, token: str) -> dict:
    return next(r for r in await _rows(db) if r["token"] == token_digest(token))


# ── migration + grant identity ───────────────────────────────────────────


async def test_migration_145_adds_the_grant_columns(db):
    async with db.db.execute("PRAGMA table_info(mcp_oauth_tokens)") as cur:
        cols = {r["name"]: r for r in await cur.fetchall()}
    for name in ("grant_uuid", "granted_at", "last_used_at", "revoked_at", "notice_sent_at"):
        assert cols[name]["type"] == "TEXT" and cols[name]["dflt_value"] is None


async def test_grant_id_survives_refresh_rotation(db, provider):
    client, tok = await _grant(provider, OWNER)
    first = await _row(db, tok.access_token)
    assert connected_assistants.is_grant_id(first["grant_uuid"])
    assert first["granted_at"] and first["granted_at"].endswith("Z")
    refresh = await provider.load_refresh_token(client, tok.refresh_token)
    new = await provider.exchange_refresh_token(client, refresh, [])
    rows = await _rows(db)
    assert len(rows) == 2  # the old pair is gone, the new pair carries the grant
    assert {r["grant_uuid"] for r in rows} == {first["grant_uuid"]}
    assert {r["granted_at"] for r in rows} == {first["granted_at"]}
    assert (await _row(db, new.access_token))["user_email"] == OWNER


async def test_a_legacy_row_gets_a_grant_id_at_refresh_and_at_listing(db, provider):
    client, tok = await _grant(provider, OWNER)
    await db.db.execute("UPDATE mcp_oauth_tokens SET grant_uuid = NULL, granted_at = NULL")
    await db.db.commit()
    grants = await connected_assistants.list_grants(db, OWNER)
    assert len(grants) == 1 and connected_assistants.is_grant_id(grants[0]["grant_id"])
    assert len({r["grant_uuid"] for r in await _rows(db)}) == 1
    # and a refresh of a row without one assigns a fresh one
    await db.db.execute("UPDATE mcp_oauth_tokens SET grant_uuid = NULL")
    await db.db.commit()
    refresh = await provider.load_refresh_token(client, tok.refresh_token)
    await provider.exchange_refresh_token(client, refresh, [])
    ids = {r["grant_uuid"] for r in await _rows(db)}
    assert len(ids) == 1 and None not in ids


# ── listing ───────────────────────────────────────────────────────────────


async def test_list_shows_only_the_accounts_grants_without_secrets(db, provider):
    _, tok_claude = await _grant(provider, OWNER, challenge="c1")
    _, tok_gpt = await _grant(provider, OWNER, client_id=GPT, challenge="c2")
    _, tok_other = await _grant(provider, OTHER, challenge="c3")
    grants = await connected_assistants.list_grants(db, OWNER.upper())  # case-insensitive
    assert len(grants) == 2
    by_kind = {g["client_kind"]: g for g in grants}
    assert set(by_kind) == {"claude", "chatgpt"}
    assert by_kind["claude"]["client_name"] == "Synthetic Assistant"
    assert by_kind["claude"]["client_name_source"] == "supplied_by_app"
    assert by_kind["claude"]["last_used_at"] is None
    assert set(by_kind["claude"]) == {
        "grant_id", "client_kind", "client_name", "client_name_source",
        "connected_at", "last_used_at", "last_used_known", "scopes",
    }  # fmt: skip
    blob = json.dumps(grants)
    for tok in (tok_claude, tok_gpt, tok_other):
        for secret in (tok.access_token, tok.refresh_token):
            assert secret not in blob and token_digest(secret) not in blob
    assert "sha256:" not in blob and OTHER not in blob
    assert len(await connected_assistants.list_grants(db, OTHER)) == 1
    assert await connected_assistants.list_grants(db, "nobody-1557@example.test") == []


async def test_an_expired_grant_is_not_listed(db, provider):
    await _grant(provider, OWNER)
    await db.db.execute("UPDATE mcp_oauth_tokens SET expires_at = ?", (int(time.time()) - 10,))
    await db.db.commit()
    assert await connected_assistants.list_grants(db, OWNER) == []


# ── last_used_at ──────────────────────────────────────────────────────────


async def test_last_used_at_is_written_at_most_hourly(db, provider):
    long_ago = persistent_oauth.iso_now(time.time() - TWO_HOURS_S)
    _, tok = await _grant(provider, OWNER)
    assert await provider.verify_token(tok.access_token) is not None
    stamp = (await _row(db, tok.access_token))["last_used_at"]
    assert stamp and stamp.endswith("Z")
    assert (await _row(db, tok.refresh_token))["last_used_at"] == stamp  # whole grant
    await db.db.execute("UPDATE mcp_oauth_tokens SET last_used_at = ?", (long_ago,))
    await db.db.commit()
    await provider.verify_token(tok.access_token)  # within the hour: memory says no
    assert (await _row(db, tok.access_token))["last_used_at"] == long_ago
    persistent_oauth._last_used_touch.clear()  # e.g. another container
    await provider.verify_token(tok.access_token)
    assert (await _row(db, tok.access_token))["last_used_at"] > long_ago
    listed = (await connected_assistants.list_grants(db, OWNER))[0]["last_used_at"]
    assert listed > long_ago


async def test_the_sql_guard_skips_a_fresh_stamp(db, provider):
    _, tok = await _grant(provider, OWNER)
    await provider.verify_token(tok.access_token)
    stamp = (await _row(db, tok.access_token))["last_used_at"]
    persistent_oauth._last_used_touch.clear()
    await provider.verify_token(tok.access_token)  # a stamp under an hour old stays
    assert (await _row(db, tok.access_token))["last_used_at"] == stamp


# ── revoke ────────────────────────────────────────────────────────────────


async def test_revoke_stops_the_next_tool_call_and_the_next_refresh(db, provider):
    client, tok = await _grant(provider, OWNER, challenge="c1")
    _, keep = await _grant(provider, OWNER, client_id=GPT, challenge="c2")
    other_container = await _provider(db)
    await other_container.restore_from_db()
    grant_id = (await _row(db, tok.access_token))["grant_uuid"]
    refresh = await provider.load_refresh_token(client, tok.refresh_token)

    res = await connected_assistants.revoke_grant(db, OWNER, grant_id, provider=provider)
    assert res == {"status": "revoked", "grants": 1, "rows": 2}
    assert await provider.verify_token(tok.access_token) is None
    with pytest.raises(TokenError):
        await provider.exchange_refresh_token(client, refresh, [])
    # a second container still holding the pair in memory refuses it too
    assert token_digest(tok.access_token) in other_container.access_tokens
    other_client = await other_container.get_client(CLAUDE)
    other_refresh = await other_container.load_refresh_token(other_client, tok.refresh_token)
    assert other_refresh is not None
    with pytest.raises(TokenError):
        await other_container.exchange_refresh_token(other_client, other_refresh, [])
    other_container = await _provider(db)
    await other_container.restore_from_db()
    assert token_digest(tok.access_token) not in other_container.access_tokens
    # marked, not deleted; the other grant keeps working
    revoked = [r for r in await _rows(db) if r["grant_uuid"] == grant_id]
    assert all(r["revoked_at"] for r in revoked)
    assert len(revoked) == 2 and all(r["revoked_at"] for r in revoked)
    assert await provider.verify_token(keep.access_token) is not None
    assert [g["client_kind"] for g in await connected_assistants.list_grants(db, OWNER)] == [
        "chatgpt"
    ]
    # a restart does not bring it back
    fresh = await _provider(db)
    await fresh.restore_from_db()
    assert token_digest(tok.access_token) not in fresh.access_tokens
    assert token_digest(tok.refresh_token) not in fresh.refresh_tokens


async def test_a_second_container_refuses_a_tool_call_of_a_revoked_grant(db, provider):
    _, tok = await _grant(provider, OWNER)
    other_container = await _provider(db)
    await other_container.restore_from_db()
    grant_id = (await _row(db, tok.access_token))["grant_uuid"]
    await connected_assistants.revoke_grant(db, OWNER, grant_id, provider=provider)
    assert token_digest(tok.access_token) in other_container.access_tokens
    assert await other_container.verify_token(tok.access_token) is None
    assert token_digest(tok.access_token) not in other_container.access_tokens


RACE_MOMENTS = ["before_new_pair", "between_new_pair_and_delete", "after_delete"]


@pytest.mark.parametrize("scope", ["one", "all"])
@pytest.mark.parametrize("moment", RACE_MOMENTS)
async def test_a_revoke_racing_a_refresh_leaves_no_live_pair(
    db, provider, monkeypatch, moment, scope
):
    """Security review: a revoke (one grant, or "sign out all") landing at any
    point of the refresh rotation (after its read of the old row) must not
    leave a live new pair. The new pair is written before the old one goes,
    and the tombstones are checked after the rotation."""
    client, tok = await _grant(provider, OWNER)
    grant_id = (await _row(db, tok.access_token))["grant_uuid"]
    refresh = await provider.load_refresh_token(client, tok.refresh_token)
    issued = []
    real_issue = provider._issue_token_pair
    real_delete = provider._delete_tokens
    real_persist = provider._persist_token_pair

    def issue(*a, **kw):
        out = real_issue(*a, **kw)
        issued.append(out)
        return out

    async def revoke():
        if scope == "one":
            res = await connected_assistants.revoke_grant(db, OWNER, grant_id, provider=provider)
            assert res["status"] == "revoked"
        else:
            await connected_assistants.revoke_all(db, OWNER, provider=provider)

    async def persist(*a, **kw):
        if moment == "before_new_pair":
            await revoke()
        await real_persist(*a, **kw)
        if moment == "between_new_pair_and_delete":
            await revoke()

    async def delete(*a, **kw):
        await real_delete(*a, **kw)
        if moment == "after_delete":
            await revoke()

    monkeypatch.setattr(provider, "_issue_token_pair", issue)
    monkeypatch.setattr(provider, "_delete_tokens", delete)
    monkeypatch.setattr(provider, "_persist_token_pair", persist)
    with pytest.raises(TokenError):
        await provider.exchange_refresh_token(client, refresh, [])
    monkeypatch.setattr(provider, "_issue_token_pair", real_issue)
    monkeypatch.setattr(provider, "_delete_tokens", real_delete)
    monkeypatch.setattr(provider, "_persist_token_pair", real_persist)
    (new,) = issued
    assert await provider.verify_token(new.access_token) is None
    assert await provider.load_refresh_token(client, new.refresh_token) is None
    new_rows = [r for r in await _rows(db) if r["token"] == token_digest(new.access_token)]
    assert new_rows and all(r["revoked_at"] for r in new_rows)
    # a second container that restores now gets nothing either
    fresh = await _provider(db)
    await fresh.restore_from_db()
    assert token_digest(new.access_token) not in fresh.access_tokens
    assert await fresh.verify_token(new.access_token) is None


async def test_the_tombstone_alone_refuses_the_grant(db, provider):
    """Even when a row was written live after the revoke (the race the rows
    alone cannot close), the tombstone refuses it on every verification and
    refresh."""
    client, tok = await _grant(provider, OWNER)
    grant_id = (await _row(db, tok.access_token))["grant_uuid"]
    await connected_assistants.revoke_grant(db, OWNER, grant_id)
    await db.db.execute("UPDATE mcp_oauth_tokens SET revoked_at = NULL")  # simulate the race
    await db.db.commit()
    assert await provider.verify_token(tok.access_token) is None
    fresh = await _provider(db)
    await fresh.restore_from_db()
    fresh_client = await fresh.get_client(CLAUDE)
    fresh_refresh = await fresh.load_refresh_token(fresh_client, tok.refresh_token)
    assert fresh_refresh is not None
    with pytest.raises(TokenError):
        await fresh.exchange_refresh_token(fresh_client, fresh_refresh, [])


async def test_the_account_marker_refuses_older_grants_but_not_a_new_one(db, provider):
    _, old = await _grant(provider, OWNER, challenge="c1")
    await connected_assistants.revoke_all(db, OWNER)
    await db.db.execute(
        "UPDATE mcp_oauth_tokens SET revoked_at = NULL, grant_uuid = ?",
        ("00000000-0000-4000-8000-000000001557",),
    )  # a grant id no tombstone names: only the account marker covers it
    await db.db.commit()
    assert await provider.verify_token(old.access_token) is None
    await db.db.execute(
        "UPDATE mcp_oauth_revocations SET revoked_at = ? WHERE account_hash IS NOT NULL",
        (persistent_oauth.iso_now(time.time() - TWO_HOURS_S),),
    )  # the marker is older than the next grant
    await db.db.commit()
    _, new = await _grant(provider, OWNER, challenge="c2")
    assert await provider.verify_token(new.access_token) is not None


async def test_a_tombstone_lookup_error_fails_closed(db, provider, monkeypatch):
    _, tok = await _grant(provider, OWNER)
    real_execute = db.db.execute

    def failing(sql, *a, **kw):
        if "mcp_oauth_revocations" in sql:
            raise RuntimeError("database is locked")
        return real_execute(sql, *a, **kw)

    monkeypatch.setattr(db.db, "execute", failing)
    assert await provider.verify_token(tok.access_token) is None


@pytest.mark.parametrize("who", [OTHER, "nobody-1557@example.test"])
async def test_another_accounts_grant_is_not_found(db, provider, who):
    _, tok = await _grant(provider, OWNER)
    grant_id = (await _row(db, tok.access_token))["grant_uuid"]
    assert await connected_assistants.revoke_grant(db, who, grant_id) == {"status": "not_found"}
    assert await provider.verify_token(tok.access_token) is not None


@pytest.mark.parametrize("bad", ["", "not-a-uuid", None, 7, "AAAAAAAA-0000-4000-8000-000000000000"])
async def test_a_malformed_grant_id_is_not_found(db, provider, bad):
    await _grant(provider, OWNER)
    assert await connected_assistants.revoke_grant(db, OWNER, bad) == {"status": "not_found"}


async def test_revoking_twice_is_not_found_the_second_time(db, provider):
    _, tok = await _grant(provider, OWNER)
    grant_id = (await _row(db, tok.access_token))["grant_uuid"]
    assert (await connected_assistants.revoke_grant(db, OWNER, grant_id))["status"] == "revoked"
    assert await connected_assistants.revoke_grant(db, OWNER, grant_id) == {"status": "not_found"}


async def test_revoke_all_signs_out_every_assistant_of_the_account(db, provider):
    _, t1 = await _grant(provider, OWNER, challenge="c1")
    _, t2 = await _grant(provider, OWNER, client_id=GPT, challenge="c2")
    _, t3 = await _grant(provider, OTHER, challenge="c3")
    res = await connected_assistants.revoke_all(db, OWNER, provider=provider)
    assert res == {"status": "revoked", "grants": 2, "rows": 4}
    assert await provider.verify_token(t1.access_token) is None
    assert await provider.verify_token(t2.access_token) is None
    assert await provider.verify_token(t3.access_token) is not None
    assert await connected_assistants.list_grants(db, OWNER) == []
    assert len(await _rows(db)) == 6  # nothing deleted


# ── dashboard routes ──────────────────────────────────────────────────────


def _request(db, method, path, body=b"", *, origin=""):
    headers = [(b"host", b"oncofiles.com"), (b"content-type", b"application/json")]
    if origin:
        headers.append((b"origin", origin.encode()))
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "headers": headers,
        "query_string": b"",
        "scheme": "https",
        "server": ("oncofiles.com", 443),
        "client": ("127.0.0.1", 1),
        "app": SimpleNamespace(
            state=SimpleNamespace(fastmcp_server=SimpleNamespace(_lifespan_result={"db": db}))
        ),
    }
    sent = {"done": False}

    async def receive():
        if sent["done"]:
            return {"type": "http.disconnect"}
        sent["done"] = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


@pytest.fixture
def session(monkeypatch):
    who = {"email": OWNER}
    monkeypatch.setattr(server, "_check_dashboard_auth", lambda req: None)
    monkeypatch.setattr(server, "_get_dashboard_email", lambda req: who["email"])
    return who


async def _audit_rows(db) -> list[dict]:
    async with db.db.execute(
        "SELECT tool_name, input_summary, output_summary FROM activity_log "
        "WHERE tool_name LIKE 'connected_assistant%' ORDER BY id"
    ) as cur:
        return [dict(r) for r in await cur.fetchall()]


async def test_routes_list_and_revoke_for_the_signed_in_account(db, provider, session):
    _, t1 = await _grant(provider, OWNER, challenge="c1")
    _, t2 = await _grant(provider, OWNER, client_id=GPT, challenge="c2")
    resp = await server.api_connected_assistants(_request(db, "GET", "/api/connected-assistants"))
    assert resp.status_code == 200 and resp.headers["cache-control"] == "no-store"
    grants = json.loads(resp.body)["grants"]
    assert len(grants) == 2
    target = next(g for g in grants if g["client_kind"] == "claude")["grant_id"]

    body = json.dumps({"grant_id": target}).encode()
    resp = await server.api_connected_assistants_revoke(
        _request(db, "POST", "/api/connected-assistants/revoke", body)
    )
    assert resp.status_code == 200 and json.loads(resp.body) == {"ok": True, "grants_revoked": 1}
    assert await provider.verify_token(t1.access_token) is None
    assert await provider.verify_token(t2.access_token) is not None

    resp = await server.api_connected_assistants_revoke(
        _request(db, "POST", "/api/connected-assistants/revoke", body)
    )
    assert resp.status_code == 404 and json.loads(resp.body) == {"error": "not_found"}

    resp = await server.api_connected_assistants_revoke_all(
        _request(db, "POST", "/api/connected-assistants/revoke-all", b"{}")
    )
    assert resp.status_code == 200 and json.loads(resp.body)["grants_revoked"] == 1
    assert await provider.verify_token(t2.access_token) is None

    audit = await _audit_rows(db)
    assert [r["tool_name"] for r in audit] == [
        "connected_assistant_revoke",
        "connected_assistant_revoke",
        "connected_assistants_revoke_all",
    ]
    for r in audit:
        assert OWNER not in r["input_summary"] + r["output_summary"]
        assert target not in r["output_summary"]
        assert "caller_email_hash" in json.loads(r["input_summary"])


async def test_routes_need_a_session_account(db, provider, monkeypatch):
    monkeypatch.setattr(server, "_check_dashboard_auth", lambda req: None)
    monkeypatch.setattr(server, "_get_dashboard_email", lambda req: None)  # operator bearer
    for fn, method, path in (
        (server.api_connected_assistants, "GET", "/api/connected-assistants"),
        (server.api_connected_assistants_revoke, "POST", "/api/connected-assistants/revoke"),
        (
            server.api_connected_assistants_revoke_all,
            "POST",
            "/api/connected-assistants/revoke-all",
        ),
    ):
        resp = await fn(_request(db, method, path, b"{}"))
        assert resp.status_code == 403, path


async def test_revoke_refuses_a_cross_origin_post(db, provider, session):
    _, tok = await _grant(provider, OWNER)
    resp = await server.api_connected_assistants_revoke_all(
        _request(db, "POST", "/api/connected-assistants/revoke-all", b"{}", origin="https://x.test")
    )
    assert resp.status_code == 403
    assert await provider.verify_token(tok.access_token) is not None


async def test_revoke_rejects_bad_bodies(db, provider, session):
    for body, status in ((b"not json", 400), (b"[1]", 400), (b"x" * 2048, 413)):
        resp = await server.api_connected_assistants_revoke(
            _request(db, "POST", "/api/connected-assistants/revoke", body)
        )
        assert resp.status_code == status, body[:10]


# ── erasure of the account's last record ─────────────────────────────────


async def test_erasing_the_last_record_revokes_the_accounts_grants(
    two,  # noqa: F811 (fixture)
    fake_copy,  # noqa: F811 (fixture)
    fake_revoke,  # noqa: F811 (fixture)
    monkeypatch,
):
    edb = two
    p = await _provider(edb, monkeypatch)
    _, ta = await _grant(p, A_EMAIL, challenge="ca")
    _, tb = await _grant(p, B_EMAIL, challenge="cb")
    out = await patient_erasure.erase_patient(
        edb, patient_id=A, confirm_slug=A_SLUG, dry_run=False, reason="synthetic erasure"
    )
    assert out["status"] == "erased"
    assert out["assistant_grants_revoked"] == {"accounts": 1, "grants": 1}
    assert await p.verify_token(ta.access_token) is None
    assert await p.verify_token(tb.access_token) is not None


async def test_an_account_with_another_record_keeps_its_grants(
    two,  # noqa: F811 (fixture)
    monkeypatch,
):
    edb = two
    p = await _provider(edb, monkeypatch)
    _, tb = await _grant(p, B_EMAIL)
    # B still has its record: erasing a record that also listed B revokes nothing
    res = await connected_assistants.revoke_for_erased_accounts(edb, f"{A_EMAIL}, {B_EMAIL}")
    assert res == {"accounts": 0, "grants": 0}
    assert await p.verify_token(tb.access_token) is not None
    gone = "former-1557@example.test"
    _, tg = await _grant(p, gone, challenge="cg")
    res = await connected_assistants.revoke_for_erased_accounts(edb, gone, provider=p)
    assert res == {"accounts": 1, "grants": 1}
    assert await p.verify_token(tg.access_token) is None


# ── new-grant notice ──────────────────────────────────────────────────────


@pytest.fixture
def smtp(monkeypatch):
    monkeypatch.setenv("MAIL_FROM_SK", "Zdravomat <noreply@zdravomat.example>")
    return fake_smtp.install(monkeypatch)


def _messages(instances):
    return [message_from_string(msg.as_string()) for inst in instances for msg, _ in inst.sent]


def _body(msg) -> str:
    # the text part (the notice also has an HTML part in the mails' look)
    part = next(p for p in msg.walk() if p.get_content_type() == "text/plain")
    return part.get_payload(decode=True).decode()


async def test_no_notice_while_the_flag_is_off(db, provider, smtp):
    await _grant(provider, OWNER)
    assert await connected_assistants.send_due_grant_notices(db) == {"sent": 0, "failed": 0}
    assert smtp == []


async def test_one_notice_per_grant_in_the_accounts_language(db, provider, smtp, monkeypatch):
    monkeypatch.setenv("OAUTH_GRANT_NOTICE_ENABLED", "true")
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", "synthetic-bearer-1557")
    _, tok = await _grant(provider, OWNER, challenge="c1")
    await _grant(provider, OTHER, client_id=GPT, challenge="c2")
    await account_prefs.set_explicit(db, OTHER, "sk")
    assert (await connected_assistants.send_due_grant_notices(db))["sent"] == 2
    assert (await connected_assistants.send_due_grant_notices(db))["sent"] == 0  # once
    msgs = {m["To"]: m for m in _messages(smtp)}
    assert set(msgs) == {OWNER, OTHER}

    en = msgs[OWNER]
    assert en["X-Mailin-Tag"].startswith("oauth_grant_notice")
    assert en["Auto-Submitted"] == "auto-generated"
    assert "Oncofiles" in en["From"]
    text = _body(en)
    assert "Claude was connected to your Oncofiles records" in text
    assert "https://oncofiles.com/dashboard" in text and "Synthetic Assistant" not in text
    # text plus the same words in the mails' look (#1262); never the client's own name
    kinds = [p.get_content_type() for p in en.walk() if not p.is_multipart()]
    assert kinds == ["text/plain", "text/html"]
    page = next(p for p in en.walk() if p.get_content_type() == "text/html")
    page = page.get_payload(decode=True).decode()
    assert "Synthetic Assistant" not in page and "logo-en.png" in page

    sk = msgs[OTHER]
    assert "Zdravomat" in sk["From"]
    sk_text = _body(sk)
    assert "ChatGPT" in sk_text and "Zdravomate" in sk_text and "?lang=sk" in sk_text
    assert "Oncofiles" not in sk_text
    # no secret, digest or patient data in any notice
    for m in msgs.values():
        blob = _body(m)
        for secret in (tok.access_token, tok.refresh_token, token_digest(tok.access_token)):
            assert secret not in blob
    assert all(r["notice_sent_at"] for r in await _rows(db))


async def _older(db, email: str) -> None:
    """Grants of one second have no fixed order: this account came first."""
    await db.db.execute(
        "UPDATE mcp_oauth_tokens SET granted_at = ? WHERE user_email = ?",
        (persistent_oauth.iso_now(time.time() - 60), email),
    )
    await db.db.commit()


async def test_one_flooded_account_never_holds_back_the_notices_of_others(
    db, provider, smtp, monkeypatch
):
    """#1618: more owed notices than a pass takes, all of an account over its
    daily limit; another account's notice still goes out in that pass."""
    monkeypatch.setenv("OAUTH_GRANT_NOTICE_ENABLED", "true")
    monkeypatch.setattr(mailer, "SECURITY_PER_RECIPIENT", 1)
    for n in range(4):
        await _grant(provider, OWNER, challenge=f"flood-{n}")
    await _grant(provider, OTHER, client_id=GPT, challenge="victim")
    await _older(db, OWNER)
    out = await connected_assistants.send_due_grant_notices(db, limit=2)
    assert out == {"sent": 2, "failed": 0}
    assert [m["To"] for m in _messages(smtp)] == [OWNER, OTHER]


async def test_an_address_that_always_fails_goes_behind_the_others(db, provider, smtp, monkeypatch):
    """#1618: many owed notices of an address the relay always refuses take one
    place of a pass, and none before the others in the next pass."""
    monkeypatch.setenv("OAUTH_GRANT_NOTICE_ENABLED", "true")
    monkeypatch.setattr(connected_assistants, "_notice_failures", {})
    tried: list[str] = []

    async def send(to, *_args, **_kw):
        tried.append(to[0])
        return to[0] != OWNER

    monkeypatch.setattr(mailer, "send_mail", send)
    for n in range(4):
        await _grant(provider, OWNER, challenge=f"failing-{n}")
    await _grant(provider, OTHER, client_id=GPT, challenge="victim")
    await _older(db, OWNER)
    assert await connected_assistants.send_due_grant_notices(db, limit=2) == {
        "sent": 1,
        "failed": 1,
    }
    assert tried == [OWNER, OTHER]
    await _grant(provider, OTHER, client_id=GPT, challenge="victim-2")
    tried.clear()
    assert (await connected_assistants.send_due_grant_notices(db, limit=1))["sent"] == 1
    assert tried == [OTHER]
    assert OWNER not in repr(connected_assistants._notice_failures)


async def test_a_refused_send_is_retried_by_the_next_pass(db, provider, monkeypatch):
    monkeypatch.setenv("OAUTH_GRANT_NOTICE_ENABLED", "true")
    fake_smtp.install(monkeypatch, fail_with=OSError("synthetic relay down"))
    await _grant(provider, OWNER)
    assert await connected_assistants.send_due_grant_notices(db) == {"sent": 0, "failed": 1}
    assert not any(r["notice_sent_at"] for r in await _rows(db))
    instances = fake_smtp.install(monkeypatch)
    assert (await connected_assistants.send_due_grant_notices(db))["sent"] == 1
    assert len(_messages(instances)) == 1


async def test_old_legacy_and_revoked_grants_are_never_announced(db, provider, smtp, monkeypatch):
    monkeypatch.setenv("OAUTH_GRANT_NOTICE_ENABLED", "true")
    _, old = await _grant(provider, OWNER, challenge="c1")
    _, legacy = await _grant(provider, OWNER, client_id=GPT, challenge="c2")
    _, revoked = await _grant(provider, OTHER, challenge="c3")
    stale = persistent_oauth.iso_now(time.time() - STALE_GRANT_AGE_S)
    await db.db.execute(
        "UPDATE mcp_oauth_tokens SET granted_at = ? WHERE grant_uuid = ?",
        (stale, (await _row(db, old.access_token))["grant_uuid"]),
    )
    await db.db.execute(
        "UPDATE mcp_oauth_tokens SET granted_at = NULL WHERE grant_uuid = ?",
        ((await _row(db, legacy.access_token))["grant_uuid"],),
    )
    await db.db.commit()
    await connected_assistants.revoke_all(db, OTHER)
    assert (await connected_assistants.send_due_grant_notices(db))["sent"] == 0
    assert smtp == [] or _messages(smtp) == []


async def test_the_inbound_loop_sends_the_due_notices(db, provider, smtp, monkeypatch):
    import asyncio

    from oncofiles import inbound_loop

    monkeypatch.setenv("OAUTH_GRANT_NOTICE_ENABLED", "true")
    await _grant(provider, OWNER)
    counts = await inbound_loop.inbound_iteration(db, asyncio.Semaphore(1))
    assert counts["grant_notice_sent"] == 1
    assert inbound_loop.summarize(counts)["grant_notices_sent"] == 1


def test_notice_text_has_one_language_and_no_supplied_name():
    subject, text = connected_assistants.notice_text("en", "loopback", "2027-03-04T05:06:07Z")
    assert "an app on your computer" in text and "4 March 2027" in text  # U-033
    # U-127 / B9: the card and the button by name, and the link to that card
    assert '"Connected assistants"' in text and '"Remove access"' in text
    assert text.count("/dashboard#assistants-card") == 1
    assert text.rstrip().endswith("Oncofiles")
    subject, text = connected_assistants.notice_text("sk", "other", "2027-03-04T05:06:07Z")
    assert "iná aplikácia" in text and "4. 3. 2027" in text
    assert "„Pripojení asistenti“" in text and "„Zrušiť prístup“" in text
    assert text.rstrip().endswith("Zdravomat")


def test_the_oauth_endpoints_never_send_mail():
    """The notice goes out from the lifespan loop only (the #591 lock walks the
    OAuth provider; this is the readable twin)."""
    src = Path(persistent_oauth.__file__).read_text()
    assert "send_mail" not in src and "connected_assistants" not in src

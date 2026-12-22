"""#1386 stage 1: builder keys ofk_live_ / ofk_test_ and the "Apps and keys" panel.

Invented patients and addresses only (example.test); dates 2027 or later.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from starlette.responses import JSONResponse

from oncofiles import audit_middleware, builder_keys, server, sharing
from oncofiles.database import Database
from oncofiles.persistent_oauth import (
    PersistentOAuthProvider,
    _verified_auth_method,
    _verified_builder_key,
    _verified_patient_id,
)
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_tool_surface import OPERATOR_TOKEN, _client, live_server  # noqa: F401

OWNER = "owner-keys@example.test"
OTHER = "other-keys@example.test"
A = PRIMARY_TEST_UUID
B = "00000000-0000-4000-8000-0000000013a6"
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def keys_on(monkeypatch):
    monkeypatch.setenv("BUILDER_KEYS_ENABLED", "true")
    monkeypatch.setenv("HOLDING_STORE_SECRET", "synthetic-holding-secret-keys")
    monkeypatch.delenv("BUILDER_KEY_SECRET", raising=False)
    monkeypatch.delenv("AUDIT_EMAIL_HASH_SECRET", raising=False)
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", OPERATOR_TOKEN)
    builder_keys._last_used_noted.clear()


@pytest.fixture
async def kdb(db: Database, keys_on) -> Database:
    await db.db.execute(
        "UPDATE patients SET slug = ?, display_name = ?, caregiver_email = ? WHERE patient_id = ?",
        ("keys-a", "Kamil Invented", OWNER, A),
    )
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) VALUES (?,?,?,?)",
        (B, "keys-b", "Bea Invented", OTHER),
    )
    await db.db.commit()
    return db


async def _create(db, **kw) -> dict:
    res = await builder_keys.create(db, patient=await db.get_patient(A), owner_email=OWNER, **kw)
    assert res["ok"], res
    return res


class _ExplodingDb:
    """Any DB access fails the test: shape checks must not touch the DB."""

    def __getattr__(self, name):
        raise AssertionError(f"DB touched: {name}")


# ── shape, checksum, test keys (no DB) ───────────────────────────────────


def test_minted_key_shape_and_checksum():
    key, key_id = builder_keys.mint()
    assert key.startswith(f"ofk_live_{key_id}_")
    assert builder_keys.parse(key) == ("live", key_id)
    assert len(key) == len("ofk_live_") + 12 + 1 + 40 + 6


def test_every_single_character_typo_is_refused():
    key, _ = builder_keys.mint()
    body_start = len("ofk_live_")
    for i in range(body_start, len(key)):
        if key[i] == "_":
            continue
        swap = "a" if key[i] != "a" else "b"
        typo = key[:i] + swap + key[i + 1 :]
        if re.fullmatch(r"[A-Za-z0-9_]+", typo):
            assert builder_keys.parse(typo) is None, i
    assert builder_keys.parse(key[:-1]) is None
    assert builder_keys.parse(key.replace("ofk_live_", "ofk_test_", 1)) is None
    assert builder_keys.parse(None) is None


async def test_typo_test_key_and_malformed_never_touch_the_db(keys_on):
    key, _ = builder_keys.mint()
    test_key, _ = builder_keys.mint(builder_keys.TEST)
    for bad in (key[:-1] + ("X" if key[-1] != "X" else "Y"), test_key, "ofk_live_short", "ofk_"):
        assert await builder_keys.authenticate(_ExplodingDb(), bad) is None


# ── authenticate ─────────────────────────────────────────────────────────


async def test_valid_key_authenticates_and_is_stored_hashed(kdb):
    res = await _create(kdb, label="laptop script")
    key = res["key"]
    got = await builder_keys.authenticate(kdb, key)
    assert got is not None and got.patient_id == A and got.scope == "read"
    async with kdb.db.execute("SELECT * FROM patient_tokens WHERE key_id = ?", (got.key_id,)) as c:
        row = dict(await c.fetchone())
    assert key not in json.dumps({k: str(v) for k, v in row.items()})
    assert row["token_hash"] == builder_keys.key_hash(key)
    assert row["key_kind"] == "live" and row["scope"] == "read"
    assert row["created_by_hash"] == builder_keys.owner_hash(OWNER)
    assert row["last_used_at"]  # first use written


async def test_last_used_is_written_at_most_once_an_hour(kdb):
    res = await _create(kdb)
    await builder_keys.authenticate(kdb, res["key"])
    with patch.object(kdb, "touch_builder_key", AsyncMock()) as touch:
        for _ in range(5):
            assert await builder_keys.authenticate(kdb, res["key"]) is not None
        touch.assert_not_called()


async def test_revoked_expired_unknown_off_and_former_caregiver_are_refused(kdb, monkeypatch):
    revoked = await _create(kdb)
    out = await builder_keys.revoke(
        kdb, patient=await kdb.get_patient(A), owner_email=OWNER, key_id=revoked["key_id"]
    )
    assert out["ok"]
    assert await builder_keys.authenticate(kdb, revoked["key"]) is None

    expired = await _create(kdb, expiry_days=7)
    past = (datetime.now(UTC) - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    await kdb.db.execute(
        "UPDATE patient_tokens SET expires_at = ? WHERE key_id = ?", (past, expired["key_id"])
    )
    await kdb.db.commit()
    assert await builder_keys.authenticate(kdb, expired["key"]) is None

    unknown, _ = builder_keys.mint()
    assert await builder_keys.authenticate(kdb, unknown) is None

    live = await _create(kdb)
    monkeypatch.setenv("BUILDER_KEYS_ENABLED", "false")
    assert await builder_keys.authenticate(kdb, live["key"]) is None
    monkeypatch.setenv("BUILDER_KEYS_ENABLED", "true")
    assert await builder_keys.authenticate(kdb, live["key"]) is not None

    # the creator is no longer a caregiver of the patient
    await kdb.db.execute("UPDATE patients SET caregiver_email = ? WHERE patient_id = ?", (OTHER, A))
    await kdb.db.commit()
    assert await builder_keys.authenticate(kdb, live["key"]) is None


async def test_gmail_variant_of_the_creator_still_counts(kdb):
    await kdb.db.execute(
        "UPDATE patients SET caregiver_email = ? WHERE patient_id = ?",
        ("Kamil.Invented+x@gmail.com", A),
    )
    await kdb.db.commit()
    res = await builder_keys.create(
        kdb, patient=await kdb.get_patient(A), owner_email="kamilinvented@gmail.com"
    )
    assert await builder_keys.authenticate(kdb, res["key"]) is not None


async def test_a_legacy_resolver_never_resolves_a_builder_key(kdb):
    res = await _create(kdb)
    assert await kdb.resolve_patient_from_token(res["key"]) is None


async def test_pinned_secret_keeps_keys_across_a_holding_secret_rotation(kdb, monkeypatch):
    from oncofiles import secrets_keys

    res = await _create(kdb)
    pinned = "hex:" + secrets_keys.derived_builder_key_hash_key().hex()
    monkeypatch.setenv("BUILDER_KEY_SECRET", pinned)
    monkeypatch.setenv("HOLDING_STORE_SECRET", "rotated-synthetic-holding-secret")
    assert await builder_keys.authenticate(kdb, res["key"]) is not None
    monkeypatch.delenv("BUILDER_KEY_SECRET")
    assert await builder_keys.authenticate(kdb, res["key"]) is None  # rotation revokes all


# ── create rules ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("days", [None, 0, 1, 14, 365, "30", True])
async def test_only_7_30_90_days(kdb, days):
    out = await builder_keys.create(
        kdb, patient=await kdb.get_patient(A), owner_email=OWNER, expiry_days=days
    )
    assert out == {"ok": False, "code": "invalid_expiry"}


@pytest.mark.parametrize("days", [7, 30, 90])
async def test_expiry_choices(kdb, days):
    res = await _create(kdb, expiry_days=days)
    exp = datetime.strptime(res["expires_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    assert (exp - datetime.now(UTC)).days in (days - 1, days)


@pytest.mark.parametrize("scope", ["write", "full", "propose", None])
async def test_only_read_scope(kdb, scope):
    out = await builder_keys.create(
        kdb, patient=await kdb.get_patient(A), owner_email=OWNER, scope=scope
    )
    assert out == {"ok": False, "code": "invalid_scope"}


async def test_caps(kdb, monkeypatch):
    monkeypatch.setattr(builder_keys, "MAX_LIVE_KEYS_PER_PATIENT", 2)
    await _create(kdb)
    await _create(kdb)
    out = await builder_keys.create(kdb, patient=await kdb.get_patient(A), owner_email=OWNER)
    assert out["code"] == "too_many_keys"
    monkeypatch.setattr(builder_keys, "MAX_LIVE_KEYS_PER_PATIENT", 99)
    monkeypatch.setattr(builder_keys, "MAX_CREATES_PER_DAY", 2)
    out = await builder_keys.create(kdb, patient=await kdb.get_patient(A), owner_email=OWNER)
    assert out["code"] == "daily_limit"


async def test_key_of_another_patient_is_not_found(kdb):
    res = await _create(kdb)
    out = await builder_keys.revoke(
        kdb, patient=await kdb.get_patient(B), owner_email=OTHER, key_id=res["key_id"]
    )
    assert out == {"ok": False, "code": "not_found"}
    assert await builder_keys.authenticate(kdb, res["key"]) is not None


async def test_create_and_revoke_are_audited_with_the_key_id_never_the_key(kdb):
    res = await _create(kdb)
    await builder_keys.revoke(
        kdb, patient=await kdb.get_patient(A), owner_email=OWNER, key_id=res["key_id"]
    )
    async with kdb.db.execute(
        "SELECT tool_name, key_id, input_summary FROM activity_log "
        "WHERE tool_name LIKE 'builder_key_%' ORDER BY id"
    ) as c:
        rows = [dict(r) for r in await c.fetchall()]
    assert [r["tool_name"] for r in rows] == ["builder_key_create", "builder_key_revoke"]
    assert all(r["key_id"] == res["key_id"] for r in rows)
    assert res["key"] not in json.dumps(rows)
    assert OWNER not in json.dumps(rows)


# ── scope gate ───────────────────────────────────────────────────────────


def test_tool_refusal_rules():
    key = builder_keys.BuilderKey(key_id="abcdefghijkm", patient_id=A, scope="read", row_id=1)
    for tool in sharing.VIEWER_TOOLS:
        if tool not in builder_keys.HUMAN_APPROVAL_TOOLS:
            assert builder_keys.tool_refusal(key, tool) is None, tool
    for tool in builder_keys.HUMAN_APPROVAL_TOOLS:
        assert builder_keys.tool_refusal(key, tool) == "human_approval_required"
    for tool in (
        "add_clinical_record",
        "upload_document",
        "delete_document",
        "",
        "export_manifest",
    ):
        assert builder_keys.tool_refusal(key, tool) == "key_scope_insufficient"
    assert builder_keys.tool_refusal(None, "add_clinical_record") is None


async def test_middleware_refuses_before_the_tool_and_keys_get_their_own_bucket(kdb):
    from oncofiles import patient_middleware
    from oncofiles.patient_middleware import PatientResolutionMiddleware

    key = builder_keys.BuilderKey(key_id="abcdefghijkm", patient_id=A, scope="read", row_id=1)
    ran = []

    async def call_next(context):
        ran.append(context.message.name)
        return "ok"

    patient_middleware._tool_call_times.clear()
    for tool, expected in (
        ("list_documents", None),
        ("add_clinical_record", "key_scope_insufficient"),
        ("verify_fact", "human_approval_required"),
        ("correct_fact", "human_approval_required"),
        ("confirm_lesion_link", "human_approval_required"),
    ):
        context = MagicMock()
        context.message.name = tool
        context.fastmcp_context.request_context.lifespan_context = {"db": kdb, "transport": "http"}
        t1 = _verified_patient_id.set(A)
        t2 = _verified_builder_key.set(key)
        try:
            out = await PatientResolutionMiddleware().on_call_tool(context, call_next)
        finally:
            _verified_builder_key.reset(t2)
            _verified_patient_id.reset(t1)
        if expected is None:
            assert out == "ok"
        else:
            text = out.content[0].text
            assert json.loads(text)["error"] == expected, tool
    assert ran == ["list_documents"]
    assert "key:abcdefghijkm" in patient_middleware._tool_call_times


def test_helpers_second_layer_refuses_outside_scope():
    from oncofiles.patient_middleware import _current_patient_id, _current_tool_name
    from oncofiles.tools._helpers import _get_patient_id

    key = builder_keys.BuilderKey(key_id="abcdefghijkm", patient_id=A, scope="read", row_id=1)
    t1 = _current_patient_id.set(A)
    t2 = _verified_builder_key.set(key)
    try:
        t3 = _current_tool_name.set("list_documents")
        assert _get_patient_id() == A
        _current_tool_name.reset(t3)
        t3 = _current_tool_name.set("add_clinical_record")
        with pytest.raises(ValueError):
            _get_patient_id()
        _current_tool_name.reset(t3)
    finally:
        _verified_builder_key.reset(t2)
        _current_patient_id.reset(t1)


# ── verify_token ─────────────────────────────────────────────────────────


async def test_verify_token_sets_the_key_context(kdb):
    res = await _create(kdb)
    provider = PersistentOAuthProvider(db=kdb, bearer_token="static-synthetic-bearer-1386")
    tok = await provider.verify_token(res["key"])
    assert tok is not None and tok.client_id == f"key:{res['key_id']}"
    assert _verified_patient_id.get() == A
    assert _verified_auth_method.get() == "builder_key"
    assert _verified_builder_key.get().key_id == res["key_id"]
    unknown, _ = builder_keys.mint()
    assert await provider.verify_token(unknown) is None
    assert _verified_builder_key.get() is None
    assert _verified_patient_id.get() == ""


# ── end to end over HTTP ─────────────────────────────────────────────────


async def _raw_401(url: str, token: str) -> httpx.Response:
    async with httpx.AsyncClient() as http:
        return await http.post(
            f"{url}/mcp",
            content=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
        )


def _text(result) -> str:
    return " ".join(getattr(x, "text", "") for x in result.content)


async def test_end_to_end_scope_audit_401_and_no_key_in_logs(
    live_server,  # noqa: F811
    kdb,
    caplog,
):
    caplog.set_level(logging.DEBUG)
    res = await _create(kdb, label="e2e script")
    key = res["key"]

    async with _client(f"{live_server}/mcp", key) as c:
        ok = await c.call_tool("list_documents", {}, raise_on_error=False)
        assert not ok.is_error, _text(ok)
        write = await c.call_tool(
            "add_clinical_record",
            {"record_type": "lab", "source": "manual", "param": "X", "value_num": 1.0},
            raise_on_error=False,
        )
        err = json.loads(_text(write))["error"]  # #1391 envelope
        assert write.is_error and err["reason"] == "key_scope_insufficient"
        verify = await c.call_tool("verify_fact", {"fact_id": 1}, raise_on_error=False)
        err = json.loads(_text(verify))["error"]
        assert verify.is_error and err["reason"] == "human_approval_required"
        other = await c.call_tool(
            "list_documents", {"patient_slug": "keys-b"}, raise_on_error=False
        )
        assert other.is_error and "access denied" in _text(other).lower()
    async with kdb.db.execute("SELECT COUNT(*) FROM clinical_records") as cur:
        assert (await cur.fetchone())[0] == 0

    await asyncio.gather(*list(audit_middleware._audit_tasks))
    async with kdb.db.execute(
        "SELECT tool_name, key_id, auth_method FROM activity_log WHERE agent_id = 'auto'"
    ) as cur:
        rows = [dict(r) for r in await cur.fetchall()]
    assert rows and all(
        r["key_id"] == res["key_id"] and r["auth_method"] == "builder_key" for r in rows
    )

    # revoked / expired / unknown / test key / typo → the same 401
    unknown, _ = builder_keys.mint()
    test_key, _ = builder_keys.mint(builder_keys.TEST)
    expired = await _create(kdb)
    await kdb.db.execute(
        "UPDATE patient_tokens SET expires_at = ? WHERE key_id = ?",
        (
            (datetime.now(UTC) - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            expired["key_id"],
        ),
    )
    await kdb.db.commit()
    await builder_keys.revoke(
        kdb, patient=await kdb.get_patient(A), owner_email=OWNER, key_id=res["key_id"]
    )
    answers = [
        await _raw_401(live_server, t)
        for t in (key, expired["key"], unknown, test_key, key[:-1] + "Q", "garbage-token")
    ]
    assert [a.status_code for a in answers] == [401] * 6
    assert len({a.content for a in answers}) == 1
    assert len({a.headers.get("www-authenticate") for a in answers}) == 1

    for secret in (key, expired["key"], unknown, test_key):
        assert secret not in caplog.text
        for rec in caplog.records:
            assert secret not in rec.getMessage()


# ── dashboard routes ─────────────────────────────────────────────────────


def _request(db, patient_id=None, *, body=None):
    request = MagicMock()
    request.query_params = {"patient_id": patient_id} if patient_id is not None else {}
    request.path_params = {}
    request.headers = {"authorization": "Bearer session:synthetic"}
    request.app.state.fastmcp_server._lifespan_result = {"db": db, "files": None}
    request.json = AsyncMock(return_value=body or {})
    return request


@contextmanager
def _caller(email, *, admin=False):
    unauthorized = JSONResponse({"error": "unauthorized"}, status_code=401)
    with (
        patch.object(server, "_get_dashboard_email", return_value=email),
        patch.object(server, "_check_bearer", return_value=unauthorized),
        patch.object(server, "_is_admin_email", return_value=admin),
    ):
        yield


async def test_owner_creates_lists_and_revokes_keys_and_legacy_tokens(kdb):
    legacy = await kdb.create_patient_token(A, label="old script")
    with _caller(OWNER):
        resp = await server.api_builder_keys_create(
            _request(kdb, body={"patient_id": "keys-a", "expiry_days": 30, "label": "cron"})
        )
        assert resp.status_code == 200, resp.body
        assert resp.headers["cache-control"] == "no-store"
        data = json.loads(resp.body)
        assert builder_keys.parse(data["key"]) == ("live", data["key_id"])

        listing_resp = await server.api_builder_keys(_request(kdb, "keys-a"))
        assert listing_resp.headers["cache-control"] == "no-store"
        listing = json.loads(listing_resp.body)
        assert [(k["label"], k["status"], k["scope"]) for k in listing["keys"]] == [
            ("cron", "active", "read")
        ]
        assert [(t["label"], t["status"]) for t in listing["legacy_tokens"]] == [
            ("old script", "active")
        ]
        assert data["key"] not in json.dumps(listing)
        assert "token_hash" not in json.dumps(listing)
        assert "created_by_hash" not in json.dumps(listing)

        rev = await server.api_builder_keys_revoke(
            _request(kdb, body={"patient_id": "keys-a", "key_id": data["key_id"]})
        )
        assert rev.status_code == 200
        token_id = listing["legacy_tokens"][0]["id"]
        rev_legacy = await server.api_builder_keys_revoke_legacy(
            _request(kdb, body={"patient_id": "keys-a", "token_id": token_id})
        )
        assert rev_legacy.status_code == 200
        listing = json.loads((await server.api_builder_keys(_request(kdb, "keys-a"))).body)
        assert listing["keys"][0]["status"] == "revoked"
        assert listing["legacy_tokens"][0]["status"] == "revoked"
    assert await kdb.resolve_patient_from_token(legacy) is None
    assert await builder_keys.authenticate(kdb, data["key"]) is None
    async with kdb.db.execute("SELECT COUNT(*) FROM patient_tokens") as cur:
        assert (await cur.fetchone())[0] == 2  # nothing deleted


async def test_stranger_and_admin_read_only_view_are_refused(kdb):
    res = await _create(kdb)
    for who, admin in ((OTHER, False), ("admin-keys@example.test", True)):
        with _caller(who, admin=admin):
            got = await server.api_builder_keys(_request(kdb, "keys-a"))
            assert got.status_code in (403, 404), who
            for fn in (
                server.api_builder_keys_create,
                server.api_builder_keys_revoke,
                server.api_builder_keys_revoke_legacy,
            ):
                resp = await fn(
                    _request(
                        kdb,
                        body={"patient_id": "keys-a", "key_id": res["key_id"], "token_id": 1},
                    )
                )
                assert resp.status_code in (403, 404), (who, fn.__name__)
    assert await builder_keys.authenticate(kdb, res["key"]) is not None


async def test_routes_are_unknown_paths_while_switched_off(kdb, monkeypatch):
    from starlette.exceptions import HTTPException

    monkeypatch.setenv("BUILDER_KEYS_ENABLED", "false")
    with _caller(OWNER):
        for fn in (
            server.api_builder_keys,
            server.api_builder_keys_create,
            server.api_builder_keys_revoke,
            server.api_builder_keys_revoke_legacy,
        ):
            with pytest.raises(HTTPException) as exc:
                await fn(_request(kdb, "keys-a", body={"patient_id": "keys-a"}))
            assert exc.value.status_code == 404


# ── dashboard client side ────────────────────────────────────────────────


def test_dashboard_panel_rules():
    js = (ROOT / "src/oncofiles/dashboard.js").read_text()
    html = (ROOT / "src/oncofiles/dashboard.html").read_text()
    assert 'id="keys-card"' in html
    for action in ("createBuilderKey", "copyBuilderKey", "revokeBuilderKey", "revokeLegacyToken"):
        assert re.search(rf"\b{action}: 1", js), action  # DEMO_BLOCKED_ACTIONS
        assert f"function {action}(" in js
    start = js.index("// ── #1386: apps and keys")
    end = js.index("// #856 data rights", start)
    block = js[start:end]
    assert "innerHTML" not in block
    assert "confirm(" not in block and "alert(" not in block
    assert "/api/builder-keys" in js and "d.builder_keys" in js


def test_demo_twin_has_no_secret():
    from oncofiles import demo_dashboard

    # #1591: the twin is the switched-off answer unless the feature is on
    assert demo_dashboard.build([], "test", features={})["builder_keys"] == {"enabled": False}
    twin = demo_dashboard.build([], "test", features={"builder_keys": True})["builder_keys"]
    text = json.dumps(twin)
    assert "ofk_" not in text and "onco_" not in text
    assert twin["keys"] and twin["legacy_tokens"]

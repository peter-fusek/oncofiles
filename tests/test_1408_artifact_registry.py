"""Artifact registry (#1408, epic #1386 stage 1): builders' artifacts per patient.

Locks: the feature switch (off = hidden from tools/list, refused, dashboard
``enabled: false``), patient scope (caregiver ACL, admin must name the
patient, a foreign artifact id is ``not_found``: the id is attribution, never
access), validation (https link, fact ids of THIS patient), append-only
versions with optimistic locking, archive = soft delete, the source sealed
AES-GCM with its associated data (never in clear, never logged, refused
without a key), data rights (export decrypts, erasure removes) and the store
map, the audit summary, the user surface (titles EN + SK, annotations, not
for viewers), the dashboard routes (#867 ACL, write refusal, cross-origin)
and the dashboard card (no innerHTML, dispatcher, demo twin).

Everything is invented: titles, example.test links, dates 2027+.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import zipfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.responses import JSONResponse

from oncofiles import artifacts as rules
from oncofiles import data_rights, demo_dashboard, server, sharing, store_map, usage
from oncofiles.audit_redaction import summarize_args
from oncofiles.database import Database
from oncofiles.persistent_oauth import _verified_caller_is_admin
from oncofiles.sk_connector import USER_TOOL_TITLES_SK
from oncofiles.tool_surface import (
    FEATURE_GATED_TOOLS,
    OPERATOR_TOOLS,
    USER_TOOL_TITLES,
    USER_TOOLS,
    feature_hidden,
)
from oncofiles.tools import artifacts as tools
from tests.conftest import PRIMARY_TEST_UUID

OTHER_UUID = "00000000-0000-4000-8000-000000001408"
OTHER_SLUG = "other-artifact-test"
A_EMAIL = "carer-art-a@example.test"
OTHER_EMAIL = "carer-art-b@example.test"
FACT_A = "facedfac-edfa-cedf-aced-facedfacedaa"
FACT_B = "facedfac-edfa-cedf-aced-facedfacedbb"
SRC = Path(server.__file__).parent
SOURCE = "<html><body>Invented marker chart, synthetic only</body></html>"


class _Ctx:
    session_id = None

    class _Req:
        def __init__(self, db):
            self.lifespan_context = {"db": db}

    def __init__(self, db):
        self.request_context = self._Req(db)


@pytest.fixture(autouse=True)
def _switches(monkeypatch):
    monkeypatch.setenv(rules.ENABLED_ENV, "true")
    monkeypatch.setenv("HOLDING_STORE_SECRET", "synthetic-holding-secret-1408")
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", "synthetic-bearer-1408")


async def _fact(db, pid: str, fhir_id: str | None, code: str = "HGB") -> int:
    cur = await db.db.execute(
        "INSERT INTO clinical_records (patient_id, record_type, param, code, occurred_at, "
        "value_num, verification, page_number, evidence, fhir_id, metadata_json, source) "
        "VALUES (?, 'lab', ?, ?, '2027-04-01', 120.0, 'machine', 1, ?, ?, '{}', 't')",
        (pid, code, code, f"{code} 120", fhir_id),
    )
    await db.db.commit()
    return int(cur.lastrowid)


@pytest.fixture
async def env(db: Database):
    await db.db.execute(
        "UPDATE patients SET caregiver_email = ? WHERE patient_id = ?",
        (A_EMAIL, PRIMARY_TEST_UUID),
    )
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) "
        "VALUES (?, ?, ?, ?)",
        (OTHER_UUID, OTHER_SLUG, "Other Invented", OTHER_EMAIL),
    )
    await db.db.commit()
    await _fact(db, PRIMARY_TEST_UUID, FACT_A)
    await _fact(db, OTHER_UUID, FACT_B)
    return SimpleNamespace(db=db, ctx=_Ctx(db))


@pytest.fixture
def admin():
    token = _verified_caller_is_admin.set(True)
    yield
    _verified_caller_is_admin.reset(token)


def _j(s: str) -> dict:
    return json.loads(s)


async def _register(env, **over) -> dict:
    kw = {"title": "Invented marker chart", "url": "https://claude.ai/public/artifacts/x1"}
    kw.update(over)
    out = _j(await tools.artifact_register(env.ctx, **kw))
    assert out.get("status") == "registered", out
    return out["artifact"]


# ── feature switch ────────────────────────────────────────────────────────


async def test_switch_off_refuses_every_tool(env, monkeypatch):
    monkeypatch.delenv(rules.ENABLED_ENV)
    assert not rules.enabled()
    calls = [
        tools.artifact_list(env.ctx),
        tools.artifact_get(env.ctx, artifact_id="x"),
        tools.artifact_register(env.ctx, title="t"),
        tools.artifact_add_version(env.ctx, artifact_id="x", expected_version=1),
        tools.artifact_archive(env.ctx, artifact_id="x"),
    ]
    for call in calls:
        assert _j(await call) == {"error": "feature_disabled"}
    async with env.db.db.execute("SELECT COUNT(*) FROM artifacts") as cur:
        assert (await cur.fetchone())[0] == 0


def test_only_the_exact_value_true_turns_it_on(monkeypatch):
    for value, on in (("true", True), ("TRUE", False), ("1", False), ("", False)):
        monkeypatch.setenv(rules.ENABLED_ENV, value)
        assert rules.enabled() is on


def test_switch_off_hides_the_tools_from_tools_list(monkeypatch):
    from oncofiles.server import mcp

    monkeypatch.delenv(rules.ENABLED_ENV)
    names = {t.name for t in asyncio.run(mcp.list_tools())}
    assert not names & tools.ARTIFACT_TOOLS
    assert all(feature_hidden(n) for n in tools.ARTIFACT_TOOLS)
    assert asyncio.run(mcp.get_tool("artifact_list")) is None

    monkeypatch.setenv(rules.ENABLED_ENV, "true")
    listed = {t.name: t for t in asyncio.run(mcp.list_tools())}
    assert set(listed) >= tools.ARTIFACT_TOOLS
    assert not any(feature_hidden(n) for n in tools.ARTIFACT_TOOLS)


def test_gated_tools_are_exactly_the_registry_tools():
    from oncofiles.health_facts import TOOLS as HEALTH_FACTS_TOOLS

    # #1560: the health-facts tools are gated too (their own switch)
    assert set(FEATURE_GATED_TOOLS) == tools.ARTIFACT_TOOLS | set(HEALTH_FACTS_TOOLS)


# ── register / list / get ─────────────────────────────────────────────────


async def test_register_list_get_roundtrip(env):
    art = await _register(env, fact_ids=[FACT_A.upper()], source=SOURCE, note="first cut")
    assert art["version"] == 1 and art["status"] == "active"
    assert art["fact_ids"] == [FACT_A]
    assert art["client_kind"] == "other"  # no verified token in-process
    assert rules.artifact_uuid(art["artifact_id"]) == art["artifact_id"]
    listed = _j(await tools.artifact_list(env.ctx))
    assert listed["count"] == 1
    assert "source" not in json.dumps(listed["artifacts"][0])
    got = _j(await tools.artifact_get(env.ctx, artifact_id=art["artifact_id"]))
    v1 = got["versions"][0]
    assert v1["has_source"] and v1["note"] == "first cut"
    assert v1["version"] == 1
    assert "source" not in v1
    with_src = _j(
        await tools.artifact_get(env.ctx, artifact_id=art["artifact_id"], include_source=True)
    )
    assert with_src["versions"][0]["source"] == SOURCE
    assert with_src["versions"][0]["source_bytes"] == len(SOURCE.encode())


async def test_client_kind_comes_from_the_verified_token(env):
    from oncofiles.persistent_oauth import _verified_client_kind

    token = _verified_client_kind.set("claude")
    try:
        art = await _register(env)
    finally:
        _verified_client_kind.reset(token)
    assert art["client_kind"] == "claude"


def test_client_kinds_mirror_usage():
    assert rules.CLIENT_KINDS == usage.CLIENT_KINDS


async def test_source_is_sealed_in_the_db(env):
    art = await _register(env, source=SOURCE)
    async with env.db.db.execute(
        "SELECT v.source_enc, v.row_uuid, v.source_sha256, a.created_by_hash "
        "FROM artifact_versions v JOIN artifacts a ON a.id = v.artifact_id "
        "WHERE a.artifact_uuid = ?",
        (art["artifact_id"],),
    ) as cur:
        blob, row_uuid, sha, created_by = await cur.fetchone()
    assert SOURCE.encode() not in bytes(blob)
    assert rules.unseal(blob, PRIMARY_TEST_UUID, row_uuid) == SOURCE
    assert len(sha) == 64
    assert "@" not in created_by
    # the associated data binds patient and row: another one never decrypts
    with pytest.raises(Exception):  # noqa: B017 - cryptography InvalidTag
        rules.unseal(blob, OTHER_UUID, row_uuid)
    with pytest.raises(Exception):  # noqa: B017
        rules.unseal(blob, PRIMARY_TEST_UUID, "00000000-0000-4000-8000-000000000000")


async def test_source_refused_without_the_key_but_a_version_without_one_is_fine(env, monkeypatch):
    monkeypatch.delenv("HOLDING_STORE_SECRET")
    out = _j(await tools.artifact_register(env.ctx, title="t", source=SOURCE))
    assert out == {"error": "source_key_missing", "field": "source"}
    art = await _register(env)
    assert art["version"] == 1


async def test_unreadable_source_never_logs_the_text(env, caplog, monkeypatch):
    art = await _register(env, source=SOURCE)
    monkeypatch.setenv("HOLDING_STORE_SECRET", "a-different-synthetic-secret")
    with caplog.at_level(logging.DEBUG):
        got = _j(
            await tools.artifact_get(env.ctx, artifact_id=art["artifact_id"], include_source=True)
        )
    assert got["versions"][0]["source"] is None
    assert got["versions"][0]["source_unreadable"] is True
    assert SOURCE not in caplog.text and "Invented marker" not in caplog.text


# ── validation ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url",
    [
        "http://example.test/a",
        "https://user:pw@example.test/a",
        "https://user@example.test/a",
        "javascript:alert(1)",
        "https://",
        "https://exa mple.test/a",
        "https://example.test/a\nb",
        "https://localhost/a",
        "ftp://example.test/a",
        "https://example.test/" + "a" * rules.MAX_URL_CHARS,
    ],
)
def test_url_must_be_a_plain_https_link(url):
    with pytest.raises(rules.ArtifactError):
        rules.url(url)


def test_url_accepts_artifact_links():
    link = "https://claude.ai/public/artifacts/deadbeef-cafe-babe-feed-abcdefabcdef?x=1"
    assert rules.url(link) == link
    assert rules.url(None) is None and rules.url("  ") is None


@pytest.mark.parametrize(
    "kw,code",
    [
        ({"title": ""}, "missing_field"),
        ({"title": "x" * (rules.MAX_TITLE_CHARS + 1)}, "too_long"),
        ({"title": "t", "fact_ids": ["not-a-uuid"]}, "invalid_value"),
        ({"title": "t", "fact_ids": [FACT_B]}, "unknown_fact_ids"),  # the other patient's
        ({"title": "t", "source": "x" * (rules.MAX_SOURCE_BYTES + 1)}, "too_long"),
        ({"title": "t", "note": "x" * (rules.MAX_NOTE_CHARS + 1)}, "too_long"),
        ({"title": "t", "url": "http://example.test"}, "invalid_url"),
    ],
)
async def test_register_refusals_write_nothing(env, kw, code):
    out = _j(await tools.artifact_register(env.ctx, **kw))
    assert out["error"] == code
    assert "x" * 50 not in json.dumps(out)  # never echoes the value
    async with env.db.db.execute("SELECT COUNT(*) FROM artifacts") as cur:
        assert (await cur.fetchone())[0] == 0


async def test_fact_id_computed_for_a_row_without_a_stored_fhir_id_is_accepted(env):
    row_id = await _fact(env.db, PRIMARY_TEST_UUID, None, code="PLT")
    computed = await env.db.fact_ids_for_rows(patient_id=PRIMARY_TEST_UUID, row_ids=[row_id])
    fid = computed[row_id]
    art = await _register(env, fact_ids=[fid, FACT_A])
    assert art["fact_ids"] == [fid, FACT_A]


async def test_deleted_fact_is_not_accepted(env):
    await env.db.db.execute(
        "UPDATE clinical_records SET deleted_at = '2031-05-01' WHERE fhir_id = ?",
        (FACT_A,),
    )
    await env.db.db.commit()
    out = _j(await tools.artifact_register(env.ctx, title="t", fact_ids=[FACT_A]))
    assert out["error"] == "unknown_fact_ids"


# ── versions, conflicts, archive ──────────────────────────────────────────


async def test_versions_are_append_only_with_optimistic_locking(env):
    art = await _register(env, source="v1")
    aid = art["artifact_id"]
    out = _j(
        await tools.artifact_add_version(
            env.ctx, artifact_id=aid, expected_version=1, source="v2", note="second",
            fact_ids=[FACT_A], title="Renamed invented chart",
        )
    )  # fmt: skip
    assert out["status"] == "version_added" and out["version"] == 2
    assert out["artifact"]["title"] == "Renamed invented chart"
    assert out["artifact"]["fact_ids"] == [FACT_A]
    stale = _j(await tools.artifact_add_version(env.ctx, artifact_id=aid, expected_version=1))
    assert stale == {"error": "conflict", "current_version": 2}
    bad = _j(await tools.artifact_add_version(env.ctx, artifact_id=aid, expected_version="2"))
    assert bad["error"] == "invalid_value"
    got = _j(await tools.artifact_get(env.ctx, artifact_id=aid, include_source=True))
    assert [v["source"] for v in got["versions"]] == ["v1", "v2"]
    assert [v["version"] for v in got["versions"]] == [1, 2]


async def test_archive_is_a_soft_delete_and_idempotent(env):
    art = await _register(env)
    aid = art["artifact_id"]
    first = _j(await tools.artifact_archive(env.ctx, artifact_id=aid))
    assert first["status"] == "archived" and first["artifact"]["archived_at"]
    again = _j(await tools.artifact_archive(env.ctx, artifact_id=aid))
    assert again["status"] == "already_archived"
    assert _j(await tools.artifact_list(env.ctx))["count"] == 0
    listed = _j(await tools.artifact_list(env.ctx, include_archived=True))
    assert listed["artifacts"][0]["status"] == "archived"
    refused = _j(await tools.artifact_add_version(env.ctx, artifact_id=aid, expected_version=1))
    assert refused == {"error": "archived"}
    async with env.db.db.execute("SELECT COUNT(*) FROM artifact_versions") as cur:
        assert (await cur.fetchone())[0] == 1  # nothing deleted


async def test_unknown_or_malformed_id_is_not_found(env):
    for ref in ("not-a-uuid", "deadbeef-cafe-babe-feed-fedcbafedcba", None, 12):
        assert _j(await tools.artifact_get(env.ctx, artifact_id=ref)) == {"error": "not_found"}
        assert _j(await tools.artifact_archive(env.ctx, artifact_id=ref)) == {"error": "not_found"}


# ── patient scope: the artifact id is attribution, never access ──────────


async def test_foreign_artifact_id_is_not_found_and_admin_must_name_the_patient(env, admin):
    with pytest.raises(ValueError, match="patient_slug"):
        await tools.artifact_list(env.ctx)
    other = _j(
        await tools.artifact_register(env.ctx, title="Other invented", patient_slug=OTHER_SLUG)
    )["artifact"]
    token = _verified_caller_is_admin.set(False)
    try:
        # the bound (non-admin) patient cannot reach the other patient's artifact by its id
        for call in (
            tools.artifact_get(env.ctx, artifact_id=other["artifact_id"]),
            tools.artifact_archive(env.ctx, artifact_id=other["artifact_id"]),
            tools.artifact_add_version(
                env.ctx, artifact_id=other["artifact_id"], expected_version=1
            ),
        ):
            assert _j(await call) == {"error": "not_found"}
        with pytest.raises(ValueError):
            await tools.artifact_list(env.ctx, patient_slug=OTHER_SLUG)
    finally:
        _verified_caller_is_admin.reset(token)
    async with env.db.db.execute(
        "SELECT status, version FROM artifacts WHERE artifact_uuid = ?", (other["artifact_id"],)
    ) as cur:
        assert tuple(await cur.fetchone()) == ("active", 1)


async def test_db_helpers_filter_on_the_patient(env):
    art = await _register(env)
    assert (
        await env.db.artifact_by_uuid(patient_id=OTHER_UUID, artifact_uuid=art["artifact_id"])
        is None
    )
    assert await env.db.artifacts_list(patient_id=OTHER_UUID) == []
    row = await env.db.artifact_by_uuid(
        patient_id=PRIMARY_TEST_UUID, artifact_uuid=art["artifact_id"]
    )
    assert await env.db.artifact_versions(patient_id=OTHER_UUID, artifact_id=row["id"]) == []
    assert not await env.db.artifact_set_archived(
        patient_id=OTHER_UUID, artifact_id=row["id"], archived_by_hash="t"
    )


# ── data rights, store map, schema ────────────────────────────────────────


async def test_export_decrypts_the_source_and_leaves_out_hashes(env):
    await _register(env, source=SOURCE)
    data = b"".join([c async for c in data_rights.export_stream(env.db, PRIMARY_TEST_UUID)])
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        versions = [json.loads(x) for x in zf.read("tables/artifact_versions.jsonl").splitlines()]
        arts = [json.loads(x) for x in zf.read("tables/artifacts.jsonl").splitlines()]
    assert versions[0]["source"] == SOURCE
    for row in versions:
        assert not {"source_enc", "row_uuid", "created_by_hash"} & set(row)
    assert arts and not {"created_by_hash", "archived_by_hash"} & set(arts[0])


async def test_erasure_scope_removes_both_tables_in_registry_order(env):
    await _register(env, source=SOURCE)
    counts = await data_rights.count_rows(env.db, PRIMARY_TEST_UUID)
    assert counts["artifacts"] == 1 and counts["artifact_versions"] == 1
    order = [r.table for r in data_rights.REGISTRY]
    assert order.index("artifact_versions") < order.index("artifacts") < order.index("patients")
    await env.db.db.execute("PRAGMA foreign_keys = ON")
    for table in ("artifact_versions", "artifacts"):
        rule = data_rights.rule_for(table)
        await env.db.db.execute(
            f"DELETE FROM {table} WHERE {rule.erase_scope}", {"pid": PRIMARY_TEST_UUID}
        )
    await env.db.db.commit()
    counts = await data_rights.count_rows(env.db, PRIMARY_TEST_UUID)
    assert counts["artifacts"] == 0 and counts["artifact_versions"] == 0


def test_store_map_classifies_both_tables_as_authoritative():
    for table in ("artifacts", "artifact_versions"):
        assert store_map.kind_of(table) == store_map.AUTHORITATIVE_DB
        assert data_rights.rule_for(table).export is True
    assert data_rights.rule_for("artifact_versions").decoder == "artifact"


# ── audit, surface, viewers ───────────────────────────────────────────────


def test_audit_summary_keeps_no_free_text():
    args = {
        "title": "Invented marker chart", "url": "https://example.test/secret-path",
        "source": SOURCE, "note": "invented note", "fact_ids": [FACT_A],
        "artifact_id": "deadbeef-cafe-babe-feed-abcdefabcdef", "expected_version": 2,
        "include_source": True, "patient_slug": "q1b",
    }  # fmt: skip
    for tool in tools.ARTIFACT_TOOLS:
        summary = summarize_args(args, tool)
        for key in ("title", "url", "source", "note", "artifact_id"):
            assert str(args[key]) not in summary, (tool, key)
        assert FACT_A not in summary
        assert "expected_version=2" in summary


def test_tools_on_user_surface_with_titles_and_annotations():
    from oncofiles.server import mcp

    assert tools.ARTIFACT_TOOLS <= USER_TOOLS
    assert not tools.ARTIFACT_TOOLS & OPERATOR_TOOLS
    listed = {t.name: t for t in asyncio.run(mcp.list_tools())}
    for name in tools.ARTIFACT_TOOLS:
        assert USER_TOOL_TITLES[name] and USER_TOOL_TITLES_SK[name]
        assert listed[name].title == USER_TOOL_TITLES[name]
        assert listed[name].annotations.open_world_hint is False
    for name in tools.ARTIFACT_READ_TOOLS:
        assert listed[name].annotations.read_only_hint is True
    for name in tools.ARTIFACT_WRITE_TOOLS:
        assert listed[name].annotations.read_only_hint is False
    assert listed["artifact_archive"].annotations.destructive_hint is True
    assert listed["artifact_register"].annotations.destructive_hint is False


def test_viewers_get_no_artifact_tool_or_route():
    assert not tools.ARTIFACT_TOOLS & sharing.VIEWER_TOOLS
    assert "api_artifacts" not in sharing.VIEWER_DASHBOARD_ROUTES


def test_artifact_id_is_documented_as_attribution_only():
    for fn in (tools.artifact_get, tools.artifact_register, tools.artifact_add_version):
        assert "never" in (fn.__doc__ or "") and "access" in (fn.__doc__ or "")
    assert "never access control" in (tools.__doc__ or "")


# ── dashboard routes ──────────────────────────────────────────────────────


def _request(db, patient_id=None, *, body=None, headers=None) -> MagicMock:
    request = MagicMock()
    request.query_params = {"patient_id": patient_id} if patient_id is not None else {}
    request.path_params = {}
    request.headers = {"authorization": "Bearer session:synthetic", **(headers or {})}
    request.app.state.fastmcp_server._lifespan_result = {"db": db, "files": None}
    request.json = AsyncMock(return_value=body if body is not None else {})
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


async def test_route_lists_for_the_caregiver_and_hides_foreign(env):
    art = await _register(env, source=SOURCE)
    with _caller(A_EMAIL):
        resp = await server.api_artifacts(_request(env.db, PRIMARY_TEST_UUID))
    body = json.loads(resp.body)
    assert resp.status_code == 200 and body["enabled"] is True
    assert [a["artifact_id"] for a in body["artifacts"]] == [art["artifact_id"]]
    assert body["artifacts"][0]["last_version_at"]
    assert SOURCE not in resp.body.decode() and "hash" not in resp.body.decode()
    with _caller(OTHER_EMAIL):
        foreign = await server.api_artifacts(_request(env.db, PRIMARY_TEST_UUID))
    assert foreign.status_code == 404


async def test_route_says_disabled_while_off(env, monkeypatch):
    monkeypatch.delenv(rules.ENABLED_ENV)
    with _caller(A_EMAIL):
        resp = await server.api_artifacts(_request(env.db, PRIMARY_TEST_UUID))
    assert json.loads(resp.body) == {"enabled": False}


async def test_archive_route_owner_only_same_origin(env):
    art = await _register(env)
    body = {"patient_id": PRIMARY_TEST_UUID, "artifact_id": art["artifact_id"]}
    # an admin who is not the caregiver reads but never writes
    with _caller("admin-art@example.test", admin=True):
        ro = await server.api_artifacts_archive(_request(env.db, body=body))
    assert ro.status_code == 403
    # another caregiver: the one not-found
    with _caller(OTHER_EMAIL):
        foreign = await server.api_artifacts_archive(_request(env.db, body=body))
    assert foreign.status_code == 404
    # cross-origin refused
    with _caller(A_EMAIL):
        cross = await server.api_artifacts_archive(
            _request(env.db, body=body, headers={"origin": "https://evil.example.test"})
        )
    assert cross.status_code == 403
    # an unknown id of the own patient: not found
    with _caller(A_EMAIL):
        unknown = await server.api_artifacts_archive(
            _request(env.db, body={**body, "artifact_id": "deadbeef-cafe-babe-feed-fedcbafedcba"})
        )
    assert unknown.status_code == 404
    with _caller(A_EMAIL):
        ok = await server.api_artifacts_archive(_request(env.db, body=body))
        again = await server.api_artifacts_archive(_request(env.db, body=body))
    assert json.loads(ok.body)["status"] == "archived"
    assert json.loads(again.body)["status"] == "already_archived"
    async with env.db.db.execute(
        "SELECT archived_by_hash FROM artifacts WHERE artifact_uuid = ?", (art["artifact_id"],)
    ) as cur:
        who = (await cur.fetchone())[0]
    assert who.startswith("user:") and "@" not in who


# ── dashboard card ────────────────────────────────────────────────────────

JS = (SRC / "dashboard.js").read_text(encoding="utf-8")
HTML = (SRC / "dashboard.html").read_text(encoding="utf-8")


def _block() -> str:
    start = JS.index("// ── Apps and artifacts (#1408)")
    return JS[start : JS.index("async function archiveArtifact") + 2000]


def test_card_markup_is_bilingual_and_hidden_by_default():
    m = re.search(r'<section class="panel artifacts-card" id="artifacts-card" hidden[^>]*>', HTML)
    assert m
    assert 'data-sk="Vaše aplikácie a artefakty" data-en="Your apps and artifacts"' in HTML


def test_card_script_uses_the_dispatcher_and_no_inner_html():
    block = _block()
    assert "innerHTML" not in block
    assert "'archiveArtifact|'" in block
    assert "function archiveArtifact" in JS and "function loadArtifacts" in JS
    assert "await loadArtifacts();" in JS
    assert "assistantLink(a.url)" in block  # asks first, tests/test_1618_assistant_links.py
    demo_block = JS[JS.index("var DEMO_BLOCKED_ACTIONS = {") : JS.index("window._dispatch")]
    assert "archiveArtifact: 1" in demo_block
    assert "if (path === '/api/artifacts') return d.artifacts;" in JS


def test_demo_twin_has_the_route_shape():
    twin = demo_dashboard._artifacts_demo()
    assert twin["enabled"] is True and twin["artifacts"]
    row = {
        "artifact_uuid": "x", "title": "t", "url": None, "client_kind": "claude",
        "fact_ids_json": None, "status": "active", "version": 1,
        "created_at": "2031-01-01", "updated_at": "2031-01-01",
    }  # fmt: skip
    keys = set(rules.artifact_view(row))
    for item in twin["artifacts"]:
        assert set(item) == keys
        assert item["client_kind"] in rules.CLIENT_KINDS
        assert item["created_at"].startswith("2027")

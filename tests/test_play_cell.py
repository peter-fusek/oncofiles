"""#1386 stage 1: the play cell (anonymous read-only demo MCP).

* ``cells``: the cell switch (unset = production), the boot guard and its one
  list of forbidden production env names;
* production is unchanged: ``server.main`` with the env unset runs the
  production app (and never the play server); anonymous ``initialize`` on the
  production ``/mcp`` stays 401;
* the play process over real HTTP (uvicorn on 127.0.0.1, the exact stack
  ``play_server.main`` serves): anonymous ``initialize`` / ``tools/list`` /
  ``tools/call``, the production user surface listed (the names of
  production's own anonymous ``tools/list``), read tools answering from the
  read-only DB in the fixed patient scope, write tools ``demo_read_only`` in
  production's error envelope (#1391) with a correlation id, ``whoami`` /
  ``list_patients`` with a fixed demo answer, operator tools unknown,
  ``/health`` minimal, any other path 404, own rate limits;
* #1588: document links open the public demo page, "today" is pinned to the
  invented record's (``demo_data.DEMO_TODAY``), ``serverInfo.version`` is the
  app's; all of it only while the play cell runs (production untouched);
* the read-only DB: writes fail, a ``-wal`` file or a second patient or a
  credential row refuses the start;
* locks: the answered tools read only the DB (AST: no Drive, Files API, model
  or mail), the play server starts nothing in the background.

Synthetic data only (invented patient, values and dates 2027+).
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import socket
import sqlite3
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest

from oncofiles import cells
from oncofiles.database import Database
from oncofiles.sharing import VIEWER_TOOLS
from oncofiles.tool_annotations import READ_ONLY_TOOLS
from oncofiles.tool_surface import OPERATOR_TOOLS, USER_TOOLS
from tests.conftest import PRIMARY_TEST_UUID
from tests.helpers import make_doc

SRC = Path(__file__).resolve().parent.parent / "src" / "oncofiles"
DEMO_SLUG = "jana-testova"  # the seed's slug: the start check requires it (#1618)
DEMO_VALUE = 7.31  # invented
HEALTH_FACTS_TOOLS = frozenset(
    {"health_facts_preview", "health_facts_save", "health_record_summary", "health_facts_retract"}
)
ACCEPT = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "play-test", "version": "0"},
    },
}


# ── cells: switch + boot guard ───────────────────────────────────────────────


@pytest.mark.parametrize("value", [None, "", "prod", " PROD "])
def test_unset_or_prod_is_production(value):
    env = {} if value is None else {cells.CELL_ENV: value}
    assert cells.current_cell(env) == cells.PROD
    assert not cells.is_play(env)


def test_play_value():
    assert cells.current_cell({cells.CELL_ENV: "play"}) == cells.PLAY


@pytest.mark.parametrize("value", ["demo", "house", "plays", "prod,play"])
def test_unknown_cell_refuses(value):
    with pytest.raises(cells.CellConfigError, match="unknown_cell"):
        cells.current_cell({cells.CELL_ENV: value})


@pytest.mark.parametrize(
    "name",
    [
        "MCP_BEARER_TOKEN",
        "HOLDING_STORE_SECRET",
        "GOOGLE_OAUTH_CLIENT_SECRET",
        "GOOGLE_CREDENTIALS_BASE64",
        "GOOGLE_INTEGRATION_ENABLED",
        "BREVO_API_KEY",
        "SMTP_PASSWORD",
        "SMTP_HOST",
        "MAIL_FROM",
        "LOCAL_LLM_BASE_URL",
        "LOCAL_LLM_API_KEY",
        "TURSO_DATABASE_URL",
        "INBOUND_JOBS_SECRET",
        "INBOUND_GO_LIVE",
        "DASHBOARD_SESSION_SECRET",
        "AUDIT_EMAIL_HASH_SECRET",
        "ANTHROPIC_API_KEY",
        "DATABASE_PATH",
        "SIGNAL_NUMBER",
        "WITHINGS_CLIENT_SECRET",
        "SOME_FUTURE_TOKEN",
        "some_lowercase_secret",
    ],
)
def test_forbidden_env_names(name):
    assert cells.is_forbidden_env_name(name)
    env = {cells.CELL_ENV: "play", cells.PLAY_DB_ENV: "/x/play.db", name: "synthetic-value"}
    with pytest.raises(cells.CellConfigError, match="forbidden_env") as exc:
        cells.boot_guard(env)
    assert name in str(exc.value)
    assert "synthetic-value" not in str(exc.value)  # names only, never a value


def test_an_empty_forbidden_value_still_refuses():
    env = {cells.CELL_ENV: "play", cells.PLAY_DB_ENV: "/x/play.db", "MCP_BEARER_TOKEN": ""}
    with pytest.raises(cells.CellConfigError):
        cells.boot_guard(env)


@pytest.mark.parametrize(
    "name",
    [
        "PATH",
        "HOME",
        "HOSTNAME",
        "ONCOFILES_CELL",
        "PLAY_DB_PATH",
        "ONCOFILES_GIT_SHA",
        "ONCOFILES_DATA_DIR",
        "MCP_HOST",
        "MCP_PORT",
        "PORT",
        "TRUSTED_PROXIES",
        "LOG_LEVEL",
        "PLAY_RATE_LIMIT_PER_MIN",
    ],
)
def test_allowed_env_names(name):
    assert not cells.is_forbidden_env_name(name)


def test_every_bearer_derived_secret_is_forbidden():
    from oncofiles.secrets_keys import BEARER_DERIVED_KEYS

    names = [k.env for k in BEARER_DERIVED_KEYS]
    assert names
    for name in names:
        assert cells.is_forbidden_env_name(name), name


def test_boot_guard_needs_play_and_a_db_path():
    with pytest.raises(cells.CellConfigError, match="not_play"):
        cells.boot_guard({cells.PLAY_DB_ENV: "/x/play.db"})
    with pytest.raises(cells.CellConfigError, match="no_play_db"):
        cells.boot_guard({cells.CELL_ENV: "play"})
    assert cells.boot_guard({cells.CELL_ENV: "play", cells.PLAY_DB_ENV: "/x/p.db"}) == "/x/p.db"


def test_cells_module_is_import_free():
    tree = ast.parse((SRC / "cells.py").read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported <= {"__future__", "os", "collections"}


# ── production unchanged ─────────────────────────────────────────────────────


def _no_play_env(monkeypatch):
    monkeypatch.delenv(cells.CELL_ENV, raising=False)


def test_production_main_is_unchanged_without_the_env(monkeypatch):
    from oncofiles import play_server, server

    _no_play_env(monkeypatch)
    ran = {}
    monkeypatch.setattr(type(server.mcp), "run", lambda *a, **kw: ran.setdefault("prod", kw))
    monkeypatch.setattr(play_server, "main", lambda: ran.setdefault("play", True))
    server.main()
    assert "prod" in ran and "play" not in ran


def test_main_hands_over_to_play(monkeypatch):
    from oncofiles import play_server, server

    monkeypatch.setenv(cells.CELL_ENV, "play")
    ran = {}
    monkeypatch.setattr(type(server.mcp), "run", lambda *a, **kw: ran.setdefault("prod", kw))
    monkeypatch.setattr(play_server, "main", lambda: ran.setdefault("play", True))
    server.main()
    assert ran == {"play": True}


def test_main_refuses_an_unknown_cell(monkeypatch):
    from oncofiles import server

    monkeypatch.setenv(cells.CELL_ENV, "bogus")
    ran = {}
    monkeypatch.setattr(type(server.mcp), "run", lambda *a, **kw: ran.setdefault("prod", kw))
    with pytest.raises(SystemExit) as exc:
        server.main()
    assert exc.value.code == 2 and not ran


def test_play_main_refuses_production_env(monkeypatch, capsys):
    from oncofiles import play_server

    monkeypatch.setenv(cells.CELL_ENV, "play")
    monkeypatch.setenv(cells.PLAY_DB_ENV, "/nonexistent/play.db")
    monkeypatch.setenv("MCP_BEARER_TOKEN", "synthetic-operator-token")
    with pytest.raises(SystemExit) as exc:
        play_server.main()
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "MCP_BEARER_TOKEN" in err and "synthetic-operator-token" not in err


def test_production_never_registers_the_play_middleware():
    from oncofiles import server

    names = {type(m).__name__ for m in server.mcp.middleware}
    assert "PlayCallMiddleware" not in names
    assert {"AuditMiddleware", "PatientResolutionMiddleware"} <= names


async def test_production_anonymous_initialize_stays_401(monkeypatch, db):
    """The production lock of #1004, re-checked here: only play answers it."""
    from tests.test_tool_surface import live_server  # noqa: F401  (fixture factory)

    agen = live_server.__wrapped__(db, monkeypatch)
    url = await agen.__anext__()
    try:
        async with httpx.AsyncClient() as http:
            r = await http.post(f"{url}/mcp", content=json.dumps(INIT), headers=ACCEPT)
        assert r.status_code == 401
    finally:
        with pytest.raises(StopAsyncIteration):
            await agen.__anext__()


# ── read-only DB ─────────────────────────────────────────────────────────────


async def _build_play_db(path: Path, *, extra_patient: bool = False, token_row: bool = False):
    """A migrated file DB with ONE invented patient, a document and two facts."""
    database = Database(path)
    await database.connect()
    await database.migrate()
    await database.db.execute(
        "UPDATE patients SET slug = ?, display_name = ? WHERE patient_id = ?",
        (DEMO_SLUG, "Demo Patient", PRIMARY_TEST_UUID),
    )
    await database.db.commit()
    doc = await database.insert_document(
        make_doc(
            file_id="play_test_1",
            filename="20270305_DemoPatient_DemoLab_Labs_BloodCount.pdf",
            original_filename="20270305_DemoPatient_DemoLab_Labs_BloodCount.pdf",
            document_date=date(2027, 3, 5),
            gdrive_id=None,
        ),
        patient_id=PRIMARY_TEST_UUID,
    )
    facts = [
        {
            "category": "lab",
            "code": code,
            "label": code,
            "value_num": value,
            "unit": "10^9/L",
            "value_canonical": value,
            "unit_canonical": "10^9/L",
            "occurred_at": "2027-03-05",
            "page_number": 1,
            "evidence": f"{code} {value} 10^9/L",
            "verification": "machine",
        }
        for code, value in (("WBC", DEMO_VALUE), ("PLT", 251.0))
    ]
    await database.replace_document_facts(
        patient_id=PRIMARY_TEST_UUID, document_id=doc.id, facts=facts, extracted_by="rule:test"
    )
    if extra_patient:
        await database.db.execute(
            "INSERT INTO patients (patient_id, slug, display_name) VALUES (?, ?, ?)",
            ("00000000-0000-4000-8000-0000000000aa", "second-demo", "Second Demo"),
        )
    if token_row:
        await database.db.execute(
            "INSERT INTO patient_tokens (token_hash, patient_id, label) VALUES (?, ?, ?)",
            ("0" * 64, PRIMARY_TEST_UUID, "synthetic"),
        )
    await database.db.commit()
    for pragma in ("PRAGMA wal_checkpoint(TRUNCATE)", "PRAGMA journal_mode=DELETE"):
        async with database.db.execute(pragma) as cur:
            await cur.fetchall()
    await database.close()
    return doc.id


@pytest.fixture
async def play_db(tmp_path):
    path = tmp_path / "play.db"
    doc_id = await _build_play_db(path)
    return path, doc_id


async def test_read_only_connection_refuses_writes(play_db):
    path, _ = play_db
    database = Database(path)
    await database.connect_read_only()
    try:
        with pytest.raises(sqlite3.OperationalError):
            await database.db.execute("UPDATE patients SET display_name = 'x'")
        with pytest.raises(sqlite3.OperationalError):
            await database.db.execute("CREATE TABLE play_probe (x INTEGER)")
    finally:
        await database.close()
    assert not (path.parent / "play.db-wal").exists()
    assert not (path.parent / "play.db-shm").exists()


async def test_read_only_connection_refuses_a_wal_file(play_db):
    path, _ = play_db
    (path.parent / "play.db-wal").write_bytes(b"x" * 32)
    with pytest.raises(RuntimeError, match="wal_present"):
        await Database(path).connect_read_only()


async def test_read_only_connection_refuses_a_missing_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        await Database(tmp_path / "missing.db").connect_read_only()


@pytest.mark.parametrize(
    "kw, code",
    [({"extra_patient": True}, "play_db_patients"), ({"token_row": True}, "play_db_credentials")],
)
async def test_verify_play_db_refuses_other_shapes(tmp_path, kw, code):
    from oncofiles.play_server import verify_play_db

    path = tmp_path / "bad.db"
    await _build_play_db(path, **kw)
    database = Database(path)
    await database.connect_read_only()
    try:
        with pytest.raises(cells.CellConfigError, match=code):
            await verify_play_db(database)
    finally:
        await database.close()


async def test_verify_play_db_accepts_the_demo(play_db):
    from oncofiles.play_server import verify_play_db

    database = Database(play_db[0])
    await database.connect_read_only()
    try:
        assert await verify_play_db(database) == PRIMARY_TEST_UUID
    finally:
        await database.close()


# ── the play process over real HTTP ──────────────────────────────────────────


def _play_env(monkeypatch, path: Path, **extra: str) -> None:
    for name in list(os.environ):
        if cells.is_forbidden_env_name(name):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(cells.CELL_ENV, "play")
    monkeypatch.setenv(cells.PLAY_DB_ENV, str(path))
    for k, v in extra.items():
        monkeypatch.setenv(k, v)


@asynccontextmanager
async def _serve(app):
    import uvicorn

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, lifespan="on", log_level="warning"))
    task = asyncio.create_task(srv.serve(sockets=[sock]))
    for _ in range(500):
        if srv.started:
            break
        await asyncio.sleep(0.01)
    assert srv.started, "play test server did not start"
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        srv.should_exit = True
        await asyncio.wait_for(task, 10)
        sock.close()


@pytest.fixture
async def play_server_url(play_db, monkeypatch):
    from oncofiles import play_server

    # roomy buckets: one test makes many calls (the limits have their own test)
    _play_env(
        monkeypatch,
        play_db[0],
        ONCOFILES_GIT_SHA="abcdef1234567",
        PLAY_RATE_LIMIT_PER_MIN="6000",
        PLAY_RATE_LIMIT_BURST="1000",
    )
    async with _serve(play_server.build_play_stack()) as url:
        yield url


@asynccontextmanager
async def _anon_client(url: str):
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport

    async with Client(StreamableHttpTransport(f"{url}/mcp"), timeout=30) as client:
        yield client


def _text(result) -> str:
    return " ".join(getattr(x, "text", "") for x in result.content)


async def test_anonymous_initialize_and_the_user_surface(play_server_url):
    async with httpx.AsyncClient() as http:
        r = await http.post(f"{play_server_url}/mcp", content=json.dumps(INIT), headers=ACCEPT)
    assert r.status_code == 200
    payload = r.text.strip()
    if not payload.startswith("{"):
        payload = next(ln[5:] for ln in payload.splitlines() if ln.startswith("data:"))
    result = json.loads(payload)["result"]
    assert result["serverInfo"]["name"] == "Oncofiles demo"
    from oncofiles.config import VERSION

    assert result["serverInfo"]["version"] == VERSION  # the app's, not the library's
    instructions = result["instructions"]
    for needle in (
        "patient_overview",
        "fact_catalog",
        "fact_series",
        "visit_brief",
        "document_text",
        "dashboard_feed",
        "https://oncofiles.com/mcp",
        "https://zdravomat.sk/mcp",
        "500 documents",
        "https://oncofiles.com/docs/builders",
        "demo_read_only",
    ):
        assert needle in instructions, needle
    async with _anon_client(play_server_url) as c:
        tools = await c.list_tools()
    names = {t.name for t in tools}
    # the health-facts tools are never in an anonymous catalogue (#1560)
    assert names == set(USER_TOOLS) - HEALTH_FACTS_TOOLS
    assert names & OPERATOR_TOOLS == set()


async def test_listed_names_equal_productions_anonymous_tools_list(
    play_server_url, monkeypatch, db
):
    """#1588: the demo lists exactly what production's public /mcp lists for an
    anonymous ``tools/list`` (same feature gating, ``tool_surface.feature_hidden``)."""
    from tests.test_tool_surface import live_server  # noqa: F401  (fixture factory)

    listing = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}

    async def names_of(url: str) -> list[str]:
        async with httpx.AsyncClient() as http:
            r = await http.post(f"{url}/mcp", content=json.dumps(listing), headers=ACCEPT)
        assert r.status_code == 200
        return sorted(t["name"] for t in _rpc(r)["result"]["tools"])

    agen = live_server.__wrapped__(db, monkeypatch)
    prod_url = await agen.__anext__()
    try:
        prod = await names_of(prod_url)
    finally:
        with pytest.raises(StopAsyncIteration):
            await agen.__anext__()
    assert await names_of(play_server_url) == prod
    assert len(prod) == len(USER_TOOLS) - len(HEALTH_FACTS_TOOLS)


async def test_feature_switched_off_hides_the_tools_as_in_production(play_db, monkeypatch):
    """Production's default: the artifact registry is off, its five tools are
    neither listed nor callable; the demo follows the same switch."""
    from oncofiles import play_server
    from oncofiles.artifacts import ENABLED_ENV

    _play_env(monkeypatch, play_db[0])
    monkeypatch.delenv(ENABLED_ENV, raising=False)
    async with _serve(play_server.build_play_stack()) as url, _anon_client(url) as c:
        names = {t.name for t in await c.list_tools()}
        gone = await c.call_tool("artifact_list", {}, raise_on_error=False)
    assert not {n for n in names if n.startswith("artifact_")}
    assert len(names) == len(USER_TOOLS) - len(HEALTH_FACTS_TOOLS) - 5
    assert gone.is_error
    assert json.loads(_text(gone))["error"]["code"] == "TOOL_NOT_AVAILABLE"


async def test_listed_tools_match_production(play_server_url):
    """The same contract as production's user surface: names, schemas, hints."""
    from oncofiles import server
    from oncofiles.tool_surface import with_meta

    prod = {
        t.name: with_meta(t)
        for t in await server.mcp.list_tools()
        if t.name in USER_TOOLS and t.name not in HEALTH_FACTS_TOOLS
    }
    async with _anon_client(play_server_url) as c:
        play = {t.name: t for t in await c.list_tools()}
    assert set(prod) == set(play)
    for name, tool in play.items():
        assert tool.inputSchema == prod[name].parameters, name
        ann, prod_ann = tool.annotations, prod[name].annotations
        assert ann.readOnlyHint == prod_ann.read_only_hint, name
        assert ann.destructiveHint == prod_ann.destructive_hint, name


async def test_read_tool_answers_from_the_demo_db(play_server_url):
    async with _anon_client(play_server_url) as c:
        result = await c.call_tool("fact_series", {"codes": ["WBC"]}, raise_on_error=False)
        assert not result.is_error, _text(result)
        assert str(DEMO_VALUE) in _text(result)
        overview = await c.call_tool("patient_overview", {}, raise_on_error=False)
        assert not overview.is_error, _text(overview)
        own = await c.call_tool("patient_overview", {"patient_slug": DEMO_SLUG})
        assert not own.is_error


async def test_any_other_patient_slug_is_not_accessible(play_server_url):
    async with _anon_client(play_server_url) as c:
        result = await c.call_tool(
            "patient_overview", {"patient_slug": "someone-else"}, raise_on_error=False
        )
    assert result.is_error
    assert "Patient not found or access denied" in _text(result)


@pytest.mark.parametrize(
    "tool, args",
    [
        ("add_clinical_record", {"record_type": "note", "title": "x"}),
        ("verify_fact", {"fact_id": 1}),
        ("upload_document", {"filename": "x.pdf", "content_base64": "eA=="}),
        ("select_patient", {"patient_id": DEMO_SLUG}),
        ("view_document", {"file_id": "x"}),
        ("export_document_package", {}),
    ],
)
async def test_write_and_other_tools_answer_demo_read_only(play_server_url, play_db, tool, args):
    """In production's envelope (#1391): ``isError``, the same object as text and
    as structured content, a correlation id, and the demo's own hint + docs."""
    from oncofiles import mcp_errors

    async with _anon_client(play_server_url) as c:
        result = await c.call_tool(tool, args, raise_on_error=False)
    assert result.is_error
    body = json.loads(_text(result))
    assert result.structured_content == body
    assert body["tool"] == tool
    err = body["error"]
    assert set(err) == {
        "code", "message", "retryable", "hint", "docs_url", "correlation_id", "reason"
    }  # fmt: skip
    assert err["code"] == "TOOL_NOT_AVAILABLE" and err["reason"] == "demo_read_only"
    assert err["retryable"] is False
    assert mcp_errors.valid_correlation_id(err["correlation_id"])
    assert "https://oncofiles.com/mcp" in err["hint"] and "patient_overview" in err["hint"]
    assert err["docs_url"] == "https://oncofiles.com/docs/builders"


@pytest.mark.parametrize("tool", sorted(HEALTH_FACTS_TOOLS))
async def test_health_facts_tools_are_unknown_as_for_productions_anonymous_caller(
    play_server_url, tool
):
    """#1560: never in an anonymous catalogue, so not on the demo either."""
    async with _anon_client(play_server_url) as c:
        result = await c.call_tool(tool, {}, raise_on_error=False)
    assert result.is_error
    err = json.loads(_text(result))["error"]
    assert err["code"] == "TOOL_NOT_AVAILABLE" and "reason" not in err


def _rpc(response: httpx.Response) -> dict:
    text = response.text.strip()
    if not text.startswith("{"):
        text = [ln[5:].strip() for ln in text.splitlines() if ln.startswith("data:")][-1]
    return json.loads(text)


async def _raw_call(url: str, name: str, arguments: dict, headers: dict | None = None):
    body = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    async with httpx.AsyncClient() as http:
        r = await http.post(
            f"{url}/mcp", content=json.dumps(body), headers={**ACCEPT, **(headers or {})}
        )
    assert r.status_code == 200, r.text
    return r, _rpc(r)["result"]


async def test_not_found_envelope_equals_productions(play_server_url, monkeypatch, db):
    """#1588: the same tool call, the same miss, the same answer on the demo and
    on production (only the correlation id differs), each with its
    ``x-request-id`` header."""
    from tests.test_tool_surface import OPERATOR_TOKEN, live_server  # noqa: F401

    call = ("get_treatment_event", {"event_id": 987654})
    r_play, play = await _raw_call(play_server_url, *call)
    agen = live_server.__wrapped__(db, monkeypatch)
    prod_url = await agen.__anext__()
    try:
        _r, prod = await _raw_call(
            prod_url, *call, headers={"Authorization": f"Bearer {OPERATOR_TOKEN}"}
        )
    finally:
        with pytest.raises(StopAsyncIteration):
            await agen.__anext__()
    assert play["isError"] is True and prod["isError"] is True
    play_err, prod_err = play["structuredContent"]["error"], prod["structuredContent"]["error"]
    assert play_err["code"] == "NOT_FOUND" and play_err["reason"] == "not_found"
    assert json.loads(play["content"][0]["text"]) == play["structuredContent"]
    cid = play_err.pop("correlation_id")
    prod_err.pop("correlation_id")
    assert play_err == prod_err
    assert r_play.headers["x-request-id"] == cid


async def test_validation_and_unknown_tool_use_the_envelope(play_server_url):
    _r, bad = await _raw_call(play_server_url, "fact_series", {"codes": 5})
    assert bad["isError"] is True
    assert bad["structuredContent"]["error"]["code"] == "INVALID_PARAMETER"
    assert bad["structuredContent"]["error"].get("param") == "codes"
    r, unknown = await _raw_call(play_server_url, "no_such_tool", {})
    assert unknown["isError"] is True
    err = unknown["structuredContent"]["error"]
    assert err["code"] == "TOOL_NOT_AVAILABLE"
    assert err["correlation_id"] == r.headers["x-request-id"]


async def test_other_patient_is_the_envelope_too(play_server_url):
    _r, result = await _raw_call(play_server_url, "patient_overview", {"patient_slug": "x-y"})
    err = result["structuredContent"]["error"]
    assert err["code"] == "PATIENT_NOT_ACCESSIBLE"
    assert err["message"].startswith("Patient not found or access denied")


async def test_whoami_and_list_patients_give_the_demo_answer(play_server_url, play_db):
    """Production's error hints send a client to whoami / list_patients first:
    on the demo they answer honestly (one invented record, no account)."""
    async with _anon_client(play_server_url) as c:
        who = await c.call_tool("whoami", {}, raise_on_error=False)
        listed = await c.call_tool("list_patients", {}, raise_on_error=False)
    assert not who.is_error and not listed.is_error
    me = json.loads(_text(who))
    assert me["demo"] is True and me["email"] is None and me["is_admin"] is False
    assert me["auth_method"] == "none"
    assert me["bound_patient"] == {"slug": DEMO_SLUG, "name": "Demo Patient"}
    assert me["patients"] == [{"slug": DEMO_SLUG, "name": "Demo Patient", "invented": True}]
    assert "https://oncofiles.com/mcp" in me["guidance"] and "Google" in me["guidance"]
    assert me["docs_url"] == "https://oncofiles.com/docs/builders"
    patients = json.loads(_text(listed))
    assert patients["demo"] is True and len(patients["patients"]) == 1
    row = patients["patients"][0]
    assert row["slug"] == DEMO_SLUG and row["patient_id"] == PRIMARY_TEST_UUID
    assert row["documents"] == 1 and row["is_current"] is True and row["invented"] is True
    assert "https://oncofiles.com/mcp" in patients["guidance"]
    # the slug they return works on every read tool
    async with _anon_client(play_server_url) as c:
        own = await c.call_tool("patient_overview", {"patient_slug": row["slug"]})
    assert not own.is_error


async def test_document_links_open_the_public_demo_page(play_server_url, play_db):
    """#1588: on the demo a ``dashboard_url`` is the public demo page, never the
    sign-in wall; production's links are unchanged (and restored afterwards)."""
    from oncofiles import source_refs

    _path, doc_id = play_db
    async with _anon_client(play_server_url) as c:
        series = await c.call_tool("fact_series", {"codes": ["WBC"]}, raise_on_error=False)
        detail = await c.call_tool("document_detail", {"document_id": doc_id})
        found = await c.call_tool("search_documents", {}, raise_on_error=False)
    for result in (series, detail, found):
        text = _text(result)
        assert f"https://oncofiles.com/demo#doc={doc_id}" in text
        assert "oncofiles.com/dashboard" not in text
    assert source_refs.dashboard_url(doc_id, 2) == f"https://oncofiles.com/demo#doc={doc_id}&page=2"


def test_demo_links_and_pinned_today_are_off_outside_the_play_cell():

    from oncofiles import source_refs
    from oncofiles.chat import clock
    from oncofiles.tools import visit_brief

    doc, page = 7, 2
    link = f"https://oncofiles.com/dashboard#doc={doc}&page={page}"
    assert source_refs.dashboard_url(doc, page) == link
    assert clock.pinned_today() is None
    assert visit_brief._today() == datetime.now(UTC).date()


async def test_lifespan_pins_and_restores_links_and_today(play_db, monkeypatch):
    from oncofiles import demo_data, play_server, source_refs
    from oncofiles.chat import clock
    from oncofiles.tools import visit_brief

    _play_env(monkeypatch, play_db[0])
    async with play_server.play_lifespan(None):
        assert clock.today() == demo_data.DEMO_TODAY
        assert visit_brief._today().isoformat() == demo_data.DEMO_TODAY
        assert source_refs.dashboard_url(3) == "https://oncofiles.com/demo#doc=3"
        # an explicit instant is still converted, never the pin
        later = datetime.fromisoformat("2031-05-06T12:00:00+00:00")
        assert clock.today(later) == later.date().isoformat()
    assert clock.pinned_today() is None
    assert source_refs.dashboard_url(3) == "https://oncofiles.com/dashboard#doc=3"


async def test_every_answered_tool_without_required_args_runs_read_only(play_server_url):
    """Each read tool callable without arguments answers without touching
    anything but the read-only DB (a write would raise 'readonly database')."""
    async with _anon_client(play_server_url) as c:
        tools = {t.name: t for t in await c.list_tools()}
        ran = 0
        for name in sorted(cells.PLAY_READ_TOOLS - HEALTH_FACTS_TOOLS):
            if (tools[name].inputSchema or {}).get("required"):
                continue
            result = await c.call_tool(name, {}, raise_on_error=False)
            text = _text(result).lower()
            assert "readonly" not in text and "read-only database" not in text, name
            assert "demo_read_only" not in text, name
            ran += 1
    assert ran >= 8


async def test_health_is_minimal_and_contract_compatible(play_server_url):
    async with httpx.AsyncClient() as http:
        r = await http.get(f"{play_server_url}/health")
    assert r.status_code == 200
    assert '"commit":"abcdef1"' in r.text
    assert '"curated_run_active":false' in r.text
    body = r.json()
    assert set(body) == {"status", "version", "cell", "commit", "curated_run_active"}
    assert body["status"] == "ok" and body["cell"] == "play"


@pytest.mark.parametrize(
    "path", ["/", "/dashboard", "/ops/mcp", "/api/documents", "/q/abc", "/s/abc", "/readiness"]
)
async def test_every_other_path_is_404(play_server_url, path):
    async with httpx.AsyncClient() as http:
        r = await http.get(f"{play_server_url}{path}")
        p = await http.post(f"{play_server_url}{path}", content=b"{}")
    assert r.status_code == 404 and p.status_code == 404
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "no-store"


async def test_mcp_answers_carry_the_demo_headers(play_server_url):
    async with httpx.AsyncClient() as http:
        r = await http.post(f"{play_server_url}/mcp", content=json.dumps(INIT), headers=ACCEPT)
    assert r.headers["content-security-policy"].startswith("default-src 'none'")
    assert r.headers["x-robots-tag"] == "noindex, nofollow"


async def test_own_anonymous_rate_limit(play_db, monkeypatch):
    from oncofiles import play_server

    path, _doc_id = play_db
    _play_env(monkeypatch, path, PLAY_RATE_LIMIT_PER_MIN="1", PLAY_RATE_LIMIT_BURST="2")
    listing = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    async with _serve(play_server.build_play_stack()) as url, httpx.AsyncClient() as http:
        answers = [
            await http.post(f"{url}/mcp", content=json.dumps(listing), headers=ACCEPT)
            for _ in range(4)
        ]
        health = [(await http.get(f"{url}/health")).status_code for _ in range(5)]
    codes = [r.status_code for r in answers]
    assert codes[:2] == [200, 200] and 429 in codes[2:]
    refused = next(r for r in answers if r.status_code == 429)
    err = refused.json()["error"]  # #1391: the envelope, with the header's id
    assert err["code"] == "RATE_LIMITED"
    assert err["correlation_id"] == refused.headers["x-request-id"]
    assert health == [200] * 5  # /health is never limited


async def test_rate_limit_is_by_address_whatever_header_is_sent(play_db, monkeypatch):
    """A changing Authorization header or cookie opens no bucket of its own."""
    from oncofiles import play_server

    path, _doc_id = play_db
    _play_env(monkeypatch, path, PLAY_RATE_LIMIT_PER_MIN="1", PLAY_RATE_LIMIT_BURST="2")
    listing = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    stack = play_server.build_play_stack()
    async with _serve(stack) as url, httpx.AsyncClient() as http:
        codes = []
        for i in range(5):
            headers = {**ACCEPT, "authorization": f"Bearer synthetic-{i}"}
            if i % 2:
                headers = {**ACCEPT, "cookie": f"__Host-oncofiles_session=synthetic-{i}"}
            r = await http.post(f"{url}/mcp", content=json.dumps(listing), headers=headers)
            codes.append(r.status_code)
    assert codes[:2] == [200, 200] and codes[2:] == [429, 429, 429]
    from oncofiles.ratelimit import RateLimitMiddleware

    limiter = stack.app  # the gate wraps the request-id middleware, which wraps the limiter
    while not isinstance(limiter, RateLimitMiddleware):
        limiter = limiter.app
    assert limiter.config.ip_only and not limiter._known_good
    assert {k[1].split(":")[0] for k in limiter._principal} == {"ip"}


def test_play_rate_config_defaults(monkeypatch):
    from oncofiles import play_server
    from oncofiles.ratelimit import MCP

    for name in list(os.environ):
        if name.startswith(("PLAY_RATE_LIMIT_", "RATE_LIMIT_")):
            monkeypatch.delenv(name, raising=False)
    cfg = play_server.play_rate_config()
    mcp_limits = cfg.classes[MCP]
    assert cfg.enabled and cfg.static_bearer == ""
    assert mcp_limits.principal.per_minute == play_server.PLAY_MCP_PER_MIN
    assert mcp_limits.anon_global == mcp_limits.global_
    assert mcp_limits.max_body_bytes == play_server.PLAY_MCP_MAX_BODY_BYTES
    assert cfg.mcp_concurrency == play_server.PLAY_MCP_CONCURRENCY


async def test_lifespan_refuses_production_env(play_db, monkeypatch):
    from oncofiles import play_server

    _play_env(monkeypatch, play_db[0], HOLDING_STORE_SECRET="synthetic")
    with pytest.raises(cells.CellConfigError, match="forbidden_env"):
        async with play_server.play_lifespan(None):
            pass


async def test_lifespan_holds_only_the_db_and_starts_nothing(play_db, monkeypatch):
    from oncofiles import play_server, scheduler_singleton

    _play_env(monkeypatch, play_db[0])
    before = asyncio.all_tasks()
    async with play_server.play_lifespan(None) as ctx:
        assert set(ctx) == {"db", "transport", play_server.PLAY_PATIENT_KEY}
        assert ctx[play_server.PLAY_PATIENT_KEY] == PRIMARY_TEST_UUID
        assert asyncio.all_tasks() - before == set()
        status = scheduler_singleton.status()
        assert not scheduler_singleton.curated_loop_running()
        assert not status.get("background_loops")


def test_play_app_serves_only_mcp_and_health(monkeypatch):
    from oncofiles import play_server

    app = play_server.build_play_app()
    assert {getattr(r, "path", None) for r in app.router.routes} == {"/mcp", "/health"}


def test_play_mcp_has_no_audit_or_patient_middleware():
    from oncofiles import play_server

    play = play_server.build_play_mcp()
    names = {type(m).__name__ for m in play.middleware} - {"DereferenceRefsMiddleware"}
    assert names == {"PlayCallMiddleware", "ErrorContract"}
    assert type(play.middleware[0]).__name__ == "ErrorContract"  # outermost (#1391)
    assert play.auth is None


def test_play_stack_has_the_request_id_layer_outside_the_limiter(monkeypatch, play_db):
    from oncofiles import play_server
    from oncofiles.mcp_errors import RequestIdMiddleware
    from oncofiles.ratelimit import RateLimitMiddleware

    _play_env(monkeypatch, play_db[0])
    stack = play_server.build_play_stack()
    assert isinstance(stack, play_server.PlayPathGate)
    assert isinstance(stack.app, RequestIdMiddleware)
    assert isinstance(stack.app.app, RateLimitMiddleware)


# ── the seeded demo record over the play server (#1588) ──────────────────────


@pytest.fixture(scope="module")
def seeded_db(tmp_path_factory) -> Path:
    from oncofiles import demo_seed

    path = tmp_path_factory.mktemp("play-seed") / "play.db"
    asyncio.run(demo_seed.build(path))
    return path


@pytest.fixture
async def seeded_url(seeded_db, monkeypatch):
    from oncofiles import play_server

    _play_env(monkeypatch, seeded_db, PLAY_RATE_LIMIT_PER_MIN="6000", PLAY_RATE_LIMIT_BURST="1000")
    async with _serve(play_server.build_play_stack()) as url:
        yield url


async def _json_call(client, tool: str, args: dict | None = None) -> dict:
    result = await client.call_tool(tool, args or {}, raise_on_error=False)
    assert not result.is_error, _text(result)
    return json.loads(_text(result))


async def test_seeded_visit_brief_uses_the_pinned_today(seeded_url):
    """The record is dated 2027: with the pinned "today" the brief finds the last
    visit and shows the newest lab sheets as new since then, and what is planned."""
    from oncofiles import demo_data

    async with _anon_client(seeded_url) as c:
        brief = await _json_call(c, "visit_brief")
    assert brief["today"] == demo_data.DEMO_TODAY
    assert brief["since_source"] == "last_visit" and brief["last_visit"]["at"] == "2027-04-09"
    new_labs = next(g for g in brief["new_documents"]["by_category"] if g["category"] == "labs")
    assert {d["document_id"] for d in new_labs["documents"]} == {10, 11}
    hgb = next(c_ for c_ in brief["lab_values"]["codes"] if c_["code"] == "HGB")
    assert 127.0 in [v["value"] for v in hgb["values"]] and hgb["previous"]
    planned = brief["planned"]["items"]
    assert [p_["at"] for p_ in planned] == [demo_data.SEED_PLANNED["day"]]
    assert brief["imaging_conclusions"]["items"] == []  # the CT is older than the last visit
    assert "https://oncofiles.com/demo#doc=11" in json.dumps(brief)
    assert "oncofiles.com/dashboard" not in json.dumps(brief)


async def test_seeded_overview_imaging_and_the_probe_value(seeded_url):
    from oncofiles import demo_data

    async with _anon_client(seeded_url) as c:
        overview = await _json_call(c, "patient_overview")
        imaging = await _json_call(c, "imaging_overview")
        since_ct = await _json_call(c, "visit_brief", {"since": "2027-02-01"})
        timeline = await _json_call(c, "timeline")
        text = await _json_call(c, "document_text", {"document_id": 13})
        who = await _json_call(c, "whoami")
        rules = await _json_call(c, "agent_rules")
    # the hourly external probe (.github/workflows/play-probe.yml) checks exactly this
    assert [
        v
        for v in overview["latest_key_values"]
        if v["code"] == "HGB" and v["value"] == 127.0 and str(v["at"]).startswith("2027-04-13")
    ]
    dx = overview["diagnoses_and_markers"]
    assert [d["code"] for d in dx if d["kind"] == "condition"] == [demo_data.SEED_DIAGNOSIS["code"]]
    assert dx[0]["value"] == demo_data.SEED_DIAGNOSIS["stage"] and dx[0]["source_document_id"] == 13
    assert [u["at"] for u in overview["upcoming"]] == [demo_data.SEED_PLANNED["day"]]
    (exam,) = imaging["examinations"]
    assert exam["modality"] == "CT" and exam["date"] == demo_data.SEED_IMAGING["day"]
    assert exam["shown_from"] == "result" and not exam["flags"]["result_only_quoted"]
    (conclusion,) = exam["conclusion"]
    assert conclusion["text"] == demo_data.SEED_IMAGING["conclusion"]
    assert imaging["rows_without_examination"] == 0
    assert [i["conclusion"] for i in since_ct["imaging_conclusions"]["items"]] == [
        demo_data.SEED_IMAGING["conclusion"]
    ]
    kinds = {r["kind"] for r in timeline["rows"]}
    assert {"condition", "treatment", "medication", "imaging", "planned"} <= kinds
    page = text["pages"][0]["text"]
    for evidence in (
        demo_data.SEED_DIAGNOSIS["evidence"],
        demo_data.SEED_DIAGNOSIS["stage_evidence"],
        demo_data.SEED_COURSE["evidence"],
        demo_data.SEED_PLANNED["evidence"],
        *(m[3] for m in demo_data.SEED_MEDICATIONS),
    ):
        assert evidence in page  # every stored evidence is a printed line of the page
    assert who["bound_patient"]["slug"] == "jana-testova" and who["demo"] is True
    assert rules == {"rules": [], "count": 0}


# ── locks ────────────────────────────────────────────────────────────────────


def test_answered_tools_are_read_only_viewer_user_tools():
    assert cells.PLAY_READ_TOOLS <= USER_TOOLS
    # #1560: the health-facts preview and summary are answered on the demo record but
    # stay owner-only in production (an explicit, listed exception)
    assert cells.PLAY_READ_NOT_VIEWER_TOOLS <= cells.PLAY_READ_TOOLS
    assert not cells.PLAY_READ_NOT_VIEWER_TOOLS & VIEWER_TOOLS
    assert cells.PLAY_READ_TOOLS - cells.PLAY_READ_NOT_VIEWER_TOOLS <= VIEWER_TOOLS
    assert "select_patient" not in cells.PLAY_READ_TOOLS


async def test_answered_tools_carry_read_only_hint():
    from oncofiles import play_server

    play = play_server.build_play_mcp()
    tools = {t.name: t for t in await play.list_tools()}
    for name in cells.PLAY_READ_TOOLS:
        ann = tools[name].annotations
        assert name in READ_ONLY_TOOLS or (ann is not None and ann.read_only_hint), name


# Names and modules that reach Drive, the Files API, a model, mail or the
# network. An answered tool, and every function of its module or of
# tools/_helpers it calls (transitively), must name none of them.
_FORBIDDEN_NAMES = frozenset(
    {
        "_get_gdrive",
        "_get_files",
        "_get_gmail_client",
        "_get_calendar_client",
        "_get_patient_clients",
        "_create_patient_clients",
        "_try_download",
        "_ensure_ocr_text",
        "_extract_pdf_text",
        "extract_text_from_image",
        "GDriveClient",
        "FilesClient",
        "GmailClient",
        "CalendarClient",
        "send_mail",
        "_get_client",
        "local_only",
    }
)
_FORBIDDEN_MODULES = (
    "oncofiles.gdrive_client",
    "oncofiles.files_api",
    "oncofiles.curated.llm",
    "oncofiles.mailer",
    "oncofiles.enhance",
    "oncofiles.doc_analysis",
    "oncofiles.ocr",
    "oncofiles.oauth",
    "oncofiles.google_service",
    "oncofiles.gmail_client",
    "oncofiles.calendar_client",
    "oncofiles.chat.core",
    "anthropic",
    "httpx",
    "requests",
    "urllib.request",
)


def _forbidden_module(name: str) -> bool:
    return any(name == m or name.startswith(m + ".") for m in _FORBIDDEN_MODULES)


def _tool_defs() -> dict[str, dict[str, ast.AST]]:
    out = {}
    for f in (SRC / "tools").glob("*.py"):
        tree = ast.parse(f.read_text())
        out[f.stem] = {
            n.name: n for n in tree.body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
        }
    return out


def test_answered_tools_reach_no_drive_files_model_or_mail():
    mods = _tool_defs()
    helpers = mods["_helpers"]

    def reach(mod: str, name: str, seen: set) -> None:
        if (mod, name) in seen:
            return
        seen.add((mod, name))
        for sub in ast.walk(mods[mod][name]):
            if isinstance(sub, ast.Name):
                if sub.id in mods[mod] and sub.id != name:
                    reach(mod, sub.id, seen)
                elif sub.id in helpers:
                    reach("_helpers", sub.id, seen)

    problems = []
    for tool in sorted(cells.PLAY_READ_TOOLS):
        owners = [m for m, defs in mods.items() if m != "_helpers" and tool in defs]
        assert len(owners) == 1, tool
        seen: set = set()
        reach(owners[0], tool, seen)
        for mod, name in seen:
            for sub in ast.walk(mods[mod][name]):
                hit = None
                if isinstance(sub, ast.Name) and sub.id in _FORBIDDEN_NAMES:
                    hit = sub.id
                elif isinstance(sub, ast.Attribute) and sub.attr in _FORBIDDEN_NAMES:
                    hit = sub.attr
                elif isinstance(sub, ast.ImportFrom) and _forbidden_module(sub.module or ""):
                    hit = sub.module
                elif isinstance(sub, ast.Import):
                    hit = next((a.name for a in sub.names if _forbidden_module(a.name)), None)
                if hit:
                    problems.append(f"{tool}: {mod}.{name} -> {hit}")
    assert problems == []


def test_play_server_imports_no_background_or_external_client():
    tree = ast.parse((SRC / "play_server.py").read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported |= {f"{node.module}.{a.name}" for a in node.names} | {node.module or ""}
    forbidden = (
        "apscheduler",
        "oncofiles.scheduler_singleton",
        "oncofiles.interval_job",
        "oncofiles.audit_middleware",
        "oncofiles.patient_middleware.PatientResolutionMiddleware",
        "oncofiles.persistent_oauth",
        "oncofiles.server",
        "oncofiles.gdrive_client",
        "oncofiles.files_api",
        "oncofiles.curated.llm",
        "oncofiles.mailer",
        "oncofiles.tools.curated.curated_nightly_loop",
    )
    assert not [m for m in imported if m.startswith(forbidden)]


def test_play_registers_every_tool_module_production_registers():
    """A new production tool module must also be registered by the play
    server, or the play surface drifts from production's (CI caught it once)."""
    import ast
    from pathlib import Path

    from oncofiles import play_server

    tree = ast.parse((Path(play_server.__file__).parent / "server.py").read_text())
    registered = {
        node.func.value.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "register"
        and isinstance(node.func.value, ast.Name)
        and node.args
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id == "mcp"
    }
    # ``from oncofiles.tools import artifacts as artifact_tools``: the module name
    aliases = {
        a.asname: a.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "oncofiles.tools"
        for a in node.names
        if a.asname
    }
    registered = {aliases.get(name, name) for name in registered}
    assert registered <= set(play_server._TOOL_MODULES), sorted(
        registered - set(play_server._TOOL_MODULES)
    )

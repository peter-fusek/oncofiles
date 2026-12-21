"""#1556: AI-channel funnel counters, their daily flush, retention and
``/readiness.ai_channels``.

Counts and class codes only: never an id, slug, address, client name,
redirect URI or User-Agent string. Every client, host and account here is
synthetic.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from mcp.server.auth.provider import RegistrationError

from oncofiles import adoption_sql as q
from oncofiles import ai_channels, mcp_anon, scheduled_jobs
from oncofiles.database import Database
from tests import test_898_oauth_unbound_token as t898
from tests.test_898_oauth_unbound_token import (
    CLIENT_ID,
    _call,
    _client_info,
    _consent,
    _cookie,
    _FastMCPLike,
    _qs,
)

# The #898 fixtures, shared (synthetic provider + consent flow).
_default_fail_closed = t898._default_fail_closed
odb = t898.odb
provider = t898.provider

SRC = Path(__file__).resolve().parent.parent / "src" / "oncofiles"
LOOPBACK = "http://127.0.0.1:47123/callback"
SECRET_UA = "SyntheticBot/9.9 (+https://bot.example.test/contact-me@example.test)"


@pytest.fixture(autouse=True)
def _clean():
    ai_channels._reset_for_tests()
    yield
    ai_channels._reset_for_tests()


def _today_counts() -> dict:
    return ai_channels.today_status()["today"]


def _no_free_text(status: dict) -> None:
    text = json.dumps(status)
    for needle in ("example.test", "SyntheticBot", CLIENT_ID, "auth_callback", "@"):
        assert needle not in text, needle


# ── User-Agent classes (mcp_anon, stdlib only) ───────────────────────


def _scope(ua: str | None) -> dict:
    headers = [(b"host", b"oncofiles.example.test")]
    if ua is not None:
        headers.append((b"user-agent", ua.encode("latin-1")))
    return {"type": "http", "method": "POST", "headers": headers}


@pytest.mark.parametrize(
    ("ua", "cls"),
    [
        ("Claude-User/1.0 (+Claude-User@anthropic.com)", "claude"),
        ("python-httpx/0.27 anthropic-mcp-client", "claude"),
        ("Mozilla/5.0; ChatGPT-User/1.0", "openai"),
        ("OAI-SearchBot/1.0", "openai"),
        ("MistralAI-User/1.0", "mistral"),
        ("Perplexity-User/1.0", "perplexity"),
        ("smithery-scanner/2", "registry_checker"),
        ("glama-mcp-checker", "registry_checker"),
        ("mcp-registry-validator/0.1", "registry_checker"),
        ("curl/8.4.0", "other"),
        ("", "other"),
        (None, "other"),
    ],
)
def test_ua_class(ua, cls):
    assert mcp_anon.ua_class(_scope(ua)) == cls


def test_note_and_take_anon_hits():
    mcp_anon.note_anon_hit("claude")
    mcp_anon.note_anon_hit("claude")
    mcp_anon.note_anon_hit("free text")  # never a code of its own
    assert mcp_anon.take_anon_hits() == {"claude": 2, "other": 1}
    assert mcp_anon.take_anon_hits() == {}


async def _gate(body: bytes, ua: str | None, *, auth: bool = False) -> str:
    served: list[str] = []

    async def outer(scope, receive, send):
        served.append("auth")

    async def inner(scope, receive, send):
        served.append("anon")

    scope = _scope(ua)
    if auth:
        scope["headers"].append((b"authorization", b"Bearer synthetic"))

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(_msg):
        return None

    await mcp_anon.AnonCatalogGate(outer, inner)(scope, receive, send)
    return served[0]


async def test_gate_counts_only_served_anonymous_catalogue_requests():
    tools_list = b'{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}'
    init = b'{"jsonrpc": "2.0", "id": 1, "method": "initialize"}'
    assert await _gate(tools_list, "Perplexity-User/1.0") == "anon"
    assert await _gate(tools_list, SECRET_UA) == "anon"
    assert await _gate(init, "Claude-User/1.0") == "auth"  # 401 path: not counted
    assert await _gate(tools_list, "Claude-User/1.0", auth=True) == "auth"
    status = ai_channels.today_status()
    assert status["today"]["anon_tools_list"] == {"perplexity": 1, "other": 1}
    _no_free_text(status)


def test_mcp_anon_imports_stay_stdlib():
    """The #1004 import lock (``test_unauth_cost_lock``) keeps its allowlist."""
    import ast

    tree = ast.parse((SRC / "mcp_anon.py").read_text())
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
    assert roots <= {"__future__", "json", "os", "collections", "typing", "starlette", "fastmcp"}


# ── record / classes ─────────────────────────────────────────────────


def test_record_cleans_codes():
    ai_channels.record("grant_issued", "claude")
    ai_channels.record("grant_issued", "perplexity")  # a UA class, not a client kind
    ai_channels.record("anon_tools_list", "loopback")  # a client kind, not a UA class
    ai_channels.record("not_a_signal", "claude")
    st = ai_channels.today_status()
    assert st["today"]["grant_issued"] == {"claude": 1, "other": 1}
    assert st["today"]["anon_tools_list"] == {"other": 1}
    assert st["record_errors"] == 1 and st["recorded"] == 3


def test_record_never_raises(monkeypatch):
    monkeypatch.setattr(ai_channels, "_clean", lambda *a: 1 / 0)
    ai_channels.record("grant_issued", "claude")
    assert ai_channels.today_status()["record_errors"] == 1


@pytest.mark.parametrize(
    ("uris", "kind"),
    [
        (["https://claude.ai/api/mcp/auth_callback"], "claude"),
        (["https://chatgpt.com/connector_platform_oauth_redirect"], "chatgpt"),
        ([LOOPBACK], "loopback"),
        (["https://evil.example.test/cb"], "other"),
        ([LOOPBACK, "https://claude.ai/api/mcp/auth_callback"], "other"),
    ],
)
def test_record_client_classes_by_redirect_uris(uris, kind):
    ai_channels.record_client("consent_shown", uris)
    assert _today_counts()["consent_shown"] == {kind: 1}


def test_classes_are_vocab_domains():
    from oncofiles import vocab

    assert set(vocab.codes("discovery_signal")) == set(ai_channels.SIGNALS)
    assert set(vocab.codes("discovery_class")) == set(ai_channels.CLASSES)


# ── DCR, consent, grants ─────────────────────────────────────────────


async def test_dcr_registered_and_refused_by_client_kind(odb):
    from oncofiles.persistent_oauth import PersistentOAuthProvider

    p = PersistentOAuthProvider(db=odb)
    await p.register_client(_client_info())
    await p.register_client(_client_info(client_id="synthetic-cli", redirect=LOOPBACK))
    with pytest.raises(RegistrationError):
        await p.register_client(
            _client_info(client_id="synthetic-off", redirect="https://evil.example.test/cb")
        )
    with pytest.raises(RegistrationError):  # reserved name with a web callback
        await p.register_client(_client_info(client_id="synthetic-imp", name="Oncofiles"))
    st = ai_channels.today_status()
    assert st["today"]["dcr_registered"] == {"claude": 1, "loopback": 1}
    assert st["today"]["dcr_refused"] == {"other": 1, "claude": 1}
    _no_free_text(st)


async def test_consent_shown_accepted_abandoned_and_grant(odb, provider):
    app = _FastMCPLike(provider)
    cookie = _cookie()
    _, page = await _call(app, qs=_qs("chal-a"), cookie=cookie)
    _, _abandoned = await _call(app, qs=_qs("chal-b"), cookie=cookie)
    await _consent(app, page, cookie)
    client = await provider.get_client(CLIENT_ID)
    code = await provider.load_authorization_code(client, app.codes[0])
    await provider.exchange_authorization_code(client, code)
    st = ai_channels.today_status()
    assert st["today"]["consent_shown"] == {"claude": 2}
    assert st["today"]["consent_accepted"] == {"claude": 1}
    assert st["consent_abandoned_today"] == {"claude": 1}
    assert st["today"]["grant_issued"] == {"claude": 1}
    _no_free_text(st)


async def test_refused_consent_post_is_not_accepted(provider):
    app = _FastMCPLike(provider)
    cookie = _cookie()
    _, page = await _call(app, qs=_qs(), cookie=cookie)
    await _consent(app, page, cookie, nonce="1.2.3")
    assert _today_counts()["consent_accepted"] == {}
    assert ai_channels.today_status()["consent_abandoned_today"] == {"claude": 1}


async def test_session_less_authorize_shows_no_consent(provider):
    await _call(_FastMCPLike(provider), qs=_qs())
    assert _today_counts()["consent_shown"] == {}


# ── flush ────────────────────────────────────────────────────────────


@pytest.fixture
async def db():
    database = Database(":memory:")
    await database.connect()
    await database.migrate()
    yield database
    await database.close()


async def _rows(db) -> list[dict]:
    async with db.db.execute(
        "SELECT usage_date, signal, class_code, event_count FROM discovery_daily "
        "ORDER BY signal, class_code"
    ) as cur:
        return [dict(r) for r in await cur.fetchall()]


async def test_flush_upserts_and_adds(db):
    mcp_anon.note_anon_hit("claude")
    ai_channels.record("grant_issued", "chatgpt")
    assert await ai_channels.flush(db) == {"rows_written": 2}
    mcp_anon.note_anon_hit("claude")
    await ai_channels.flush(db)
    day = datetime.now(UTC).date().isoformat()
    assert await _rows(db) == [
        {"usage_date": day, "signal": "anon_tools_list", "class_code": "claude", "event_count": 2},
        {"usage_date": day, "signal": "grant_issued", "class_code": "chatgpt", "event_count": 1},
    ]
    assert await ai_channels.flush(db) == {"rows_written": 0}
    # today's counts since start are kept for /readiness across flushes
    assert _today_counts()["anon_tools_list"] == {"claude": 2}
    assert (await db.discovery_daily_rows(since=day))[0]["event_count"] == 2


async def test_failed_flush_puts_counters_back(db):
    ai_channels.record("dcr_registered", "claude")
    with (
        patch.object(type(db), "flush_discovery_daily", side_effect=sqlite3.OperationalError("x")),
        pytest.raises(sqlite3.OperationalError),
    ):
        await ai_channels.flush(db)
    st = ai_channels.today_status()
    assert st["pending_keys"] == 1 and st["flush_errors"] == 1
    await ai_channels.flush(db)
    assert [r["event_count"] for r in await _rows(db)] == [1]


async def test_flush_loop_registered_and_local_only():
    assert scheduled_jobs.INTERVAL_LOOPS[ai_channels.JOB_ID] is ai_channels.DISCOVERY_FLUSH
    assert ai_channels.JOB_ID in scheduled_jobs.CATALOGUE
    src = (SRC / "server.py").read_text()
    assert 'local_only_task("discovery_flush", discovery_flush_loop)(db, _sync_semaphore)' in src
    assert "await ai_channels.flush(db)" in src  # shutdown flush
    assert ai_channels.JOB_ID == "discovery_flush"


async def test_flush_loop_runs_under_the_semaphore(db):
    import asyncio

    sem = asyncio.Semaphore(1)
    ai_channels.record("grant_issued", "claude")

    async def fake_loop(fn, grace_s=None):
        await sem.acquire()  # held: the flush must wait
        task = asyncio.create_task(fn())
        await asyncio.sleep(0)
        assert not task.done()
        sem.release()
        await task

    with patch.object(ai_channels.DISCOVERY_FLUSH, "loop", fake_loop):
        await ai_channels.discovery_flush_loop(db, sem, grace_s=0)
    assert len(await _rows(db)) == 1


# ── retention (the #709 13-month rule) ───────────────────────────────


async def test_retention_counts_and_deletes_old_rows(db):
    now = datetime(2028, 6, 15, tzinfo=UTC)
    old, recent = "2027-01-03", "2028-06-01"
    for day in (old, recent):
        await db.flush_discovery_daily(
            [{"usage_date": day, "signal": "grant_issued", "class_code": "claude",
              "event_count": 3}]
        )  # fmt: skip
    cut = q.usage_cutoff(now)
    counts = await db.count_adoption_retention(activity_cutoff=q.activity_cutoff(now),
                                               usage_cutoff=cut)  # fmt: skip
    assert counts["would_delete_discovery"] == 1
    assert await db.delete_expired_llm_usage(usage_cutoff=cut) == 1
    assert [r["usage_date"] for r in await _rows(db)] == [recent]


def test_retention_predicate_is_shared():
    assert q.DISCOVERY_TABLES == ("discovery_daily",)
    assert q.DISCOVERY_WHERE == "usage_date < ?"
    assert "DELETE FROM discovery_daily" in q.delete_discovery_sql()
    assert q.DISCOVERY_WHERE in q.delete_discovery_sql()


def test_dry_run_counts_discovery(tmp_path):
    from oncofiles import job_dryrun

    path = tmp_path / "copy.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE activity_log (id INTEGER PRIMARY KEY, created_at TEXT)")
    conn.execute(
        "CREATE TABLE discovery_daily (id INTEGER PRIMARY KEY, usage_date TEXT, "
        "signal TEXT, class_code TEXT, event_count INTEGER)"
    )
    conn.execute(
        "INSERT INTO discovery_daily (usage_date, signal, class_code, event_count) "
        "VALUES ('2027-01-03', 'grant_issued', 'claude', 1)"
    )
    conn.commit()
    conn.close()
    conn = job_dryrun.open_snapshot(path)
    out = job_dryrun.dry_adoption_retention(conn, now=datetime(2028, 6, 15, tzinfo=UTC))
    conn.close()
    assert out["would_delete_discovery"] == 1


# ── classification + readiness ───────────────────────────────────────


def test_table_is_operational_and_not_patient_data():
    from oncofiles import data_rights, store_map

    assert "discovery_daily" in data_rights.NOT_PATIENT_DATA
    assert store_map.TABLES["discovery_daily"][0] == store_map.OPERATIONAL


def test_readiness_shape_and_never_health():
    ai_channels.record("consent_shown", "loopback")
    st = ai_channels.today_status()
    assert set(st["today"]) == set(ai_channels.SIGNALS)
    for key in ("day", "consent_abandoned_today", "pending_keys", "flush", "flushes"):
        assert key in st
    assert "schedule" in st["flush"]
    src = (SRC / "server.py").read_text()
    assert 'result["ai_channels"] = _ai_channels.today_status()' in src
    _before, _sep, rest = src.partition("async def health")
    health_body, _sep, _after = rest.partition("\nasync def ")
    assert "ai_channels" not in health_body

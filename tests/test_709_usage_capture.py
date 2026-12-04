"""#709 phase A: adoption signals captured server-side, counts only.

* ``activity_log.client_kind`` from the OAuth client's registered redirect URIs;
* ``chat_turn`` rows with ``auth_method`` / ``caller_email_hash`` / ``result``
  / ``channel``;
* ``usage_daily`` counters (upsert), incremented only for the patient's own
  caregiver on the dashboard.

Synthetic values only (invented names and addresses, dates 2031+).
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from oncofiles import server, usage, vocab
from oncofiles.audit_middleware import _write_audit_log
from oncofiles.chat import core as chat_core
from oncofiles.constants import NO_PATIENT_ACCESS_SENTINEL
from oncofiles.database import Database
from oncofiles.persistent_oauth import (
    _verified_client_kind,
    caller_client_kind,
    client_kind_for_redirects,
)
from tests.helpers import PRIMARY_TEST_UUID

CARER = "carer.synthetic@example.invalid"
OTHER = "admin.synthetic@example.invalid"
SECRET = "test-secret-709"


@pytest.fixture(autouse=True)
def _fresh():
    usage._reset_for_tests()
    with patch("oncofiles.config.MCP_BEARER_TOKEN", SECRET):
        yield
    usage._reset_for_tests()


async def _counts(db: Database) -> dict[tuple[str, str], int]:
    async with db.db.execute(
        "SELECT usage_date, signal, event_count FROM usage_daily WHERE patient_id = ?",
        (PRIMARY_TEST_UUID,),
    ) as cur:
        return {(r["usage_date"], r["signal"]): r["event_count"] for r in await cur.fetchall()}


# ── client kind ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("uris", "kind"),
    [
        (["https://claude.ai/api/mcp/auth_callback"], "claude"),
        (["https://claude.com/api/mcp/auth_callback"], "claude"),
        (["https://chatgpt.com/connector_platform_oauth_redirect"], "chatgpt"),
        (["https://chat.openai.com/connector_platform_oauth_redirect"], "chatgpt"),
        (["http://127.0.0.1:33418/callback", "http://localhost:9/cb"], "loopback"),
        (["https://chatgpt.com/aip/g-synthetic/oauth/callback"], "other"),  # custom GPT
        (["https://claude.ai.example.invalid/api/mcp/auth_callback"], "other"),
        (
            ["https://claude.ai/api/mcp/auth_callback", "http://localhost:9/cb"],
            "other",
        ),  # mixed kinds
        ([], "other"),
        (None, "other"),
    ],
)
def test_client_kind_from_registered_redirects(uris, kind):
    assert client_kind_for_redirects(uris) == kind


def test_client_kind_never_reads_the_client_name():
    import inspect

    src = inspect.getsource(client_kind_for_redirects)
    assert "client_name" not in src


def test_caller_client_kind_fills_stdio_only_without_a_token():
    token = _verified_client_kind.set("")
    try:
        assert caller_client_kind("stdio") == "stdio"
        assert caller_client_kind("streamable-http") == ""
        _verified_client_kind.set("claude")
        assert caller_client_kind("stdio") == "claude"
    finally:
        _verified_client_kind.reset(token)


async def test_verify_token_sets_client_kind_for_the_static_bearer(db: Database):
    from oncofiles.persistent_oauth import PersistentOAuthProvider

    provider = PersistentOAuthProvider(base_url="https://oncofiles.example.invalid")
    provider._bearer_token = "static-709"
    provider._db = db
    assert await provider.verify_token("static-709") is not None
    assert _verified_client_kind.get() == "bearer"


async def test_audit_row_stores_client_kind(db: Database):
    await _write_audit_log(
        db, "s", "search_documents", "", 3, "ok", None, PRIMARY_TEST_UUID,
        "oauth", "hash709", "chatgpt",
    )  # fmt: skip
    async with db.db.execute(
        "SELECT auth_method, caller_email_hash, client_kind FROM activity_log "
        "WHERE tool_name = 'search_documents'"
    ) as cur:
        row = dict(await cur.fetchone())
    assert row == {"auth_method": "oauth", "caller_email_hash": "hash709", "client_kind": "chatgpt"}


# ── chat turn identity ───────────────────────────────────────────────────


def test_turn_identity_per_channel():
    channel, method, caller = chat_core.turn_identity(CARER)
    assert (channel, method) == ("dashboard", "dashboard_session")
    assert caller and CARER not in caller
    assert chat_core.turn_identity("signal:abcdef012345") == ("signal", "signal", "abcdef012345")
    assert chat_core.turn_identity("chat-scorecard:42") == ("scorecard", "scorecard", None)


@pytest.mark.parametrize(
    ("result", "error", "code"),
    [
        ("answered", None, "answered"),
        ("refused", None, "refused"),
        ("not_found", None, "not_found"),
        ("grounding_replaced", None, "not_found"),
        ("answered", "model_busy", "error"),
    ],
)
def test_turn_result_codes(result, error, code):
    stats = chat_core.Stats()
    stats.result = result
    assert chat_core.turn_result(stats, error) == code
    assert code in usage.CHAT_TURN_RESULTS


async def test_chat_audit_row_carries_identity_and_result(db: Database):
    stats = chat_core.Stats()
    stats.result = "grounding_replaced"
    await chat_core._audit(db, PRIMARY_TEST_UUID, "signal:0123456789ab", stats, 1.5, None, "sk")
    async with db.db.execute(
        "SELECT auth_method, caller_email_hash, result, channel, output_summary "
        "FROM activity_log WHERE tool_name = 'chat_turn'"
    ) as cur:
        row = dict(await cur.fetchone())
    assert row["auth_method"] == "signal"
    assert row["caller_email_hash"] == "0123456789ab"
    assert (row["result"], row["channel"]) == ("not_found", "signal")
    assert json.loads(row["output_summary"])["result"] == "grounding_replaced"  # unchanged


# ── usage_daily ──────────────────────────────────────────────────────────


async def test_record_upserts_one_row_per_day_and_signal(db: Database):
    assert await usage.record(db, PRIMARY_TEST_UUID, "export", day="2031-03-04")
    assert await usage.record(db, PRIMARY_TEST_UUID, "export", day="2031-03-04", n=2)
    assert await usage.record(db, PRIMARY_TEST_UUID, "export", day="2031-03-05")
    assert await _counts(db) == {("2031-03-04", "export"): 3, ("2031-03-05", "export"): 1}
    assert usage.counters()["recorded"] == 3


async def test_record_refuses_unknown_signals_and_never_raises(db: Database):
    assert not await usage.record(db, PRIMARY_TEST_UUID, "filename.pdf")
    broken = MagicMock()

    async def boom(**_kw):
        raise RuntimeError("disk")

    broken.bump_usage_daily = boom
    assert not await usage.record(broken, PRIMARY_TEST_UUID, "export")
    got = usage.counters()
    assert not got["recorded"]
    assert got["write_failures"] == got["unknown_signal"] == 1
    assert await _counts(db) == {}


async def test_record_refuses_a_legacy_patient_id(db: Database):
    assert not await usage.record(db, "", "export")
    assert usage.counters()["write_failures"] == 1


def test_session_dedupe_per_tid_patient_and_day():
    assert usage.note_session("tid:a", "p1", "2031-01-01")
    assert not usage.note_session("tid:a", "p1", "2031-01-01")
    assert usage.note_session("tid:a", "p2", "2031-01-01")
    assert usage.note_session("tid:a", "p1", "2031-01-02")
    assert usage.note_session("tid:b", "p1", "2031-01-01")


def test_session_dedupe_is_bounded(monkeypatch):
    monkeypatch.setattr(usage, "SESSION_KEYS_MAX", 3)
    for i in range(10):
        usage.note_session(f"tid:{i}", "p", "2031-01-01")
    assert len(usage._sessions) == 3


def test_signals_are_a_vocab_domain():
    assert vocab.codes("usage_signal") == frozenset(usage.SIGNALS)
    assert vocab.codes("mcp_client_kind") == frozenset(usage.CLIENT_KINDS)
    for code in ("dashboard_session", "signal", "scorecard"):
        assert code in vocab.codes("auth_method")


# ── dashboard hook ───────────────────────────────────────────────────────


def _request(tid: str = "0123456789abcdef"):
    request = MagicMock()
    request.headers = {"authorization": f"Bearer session:someone|9999999999|{tid}|{'0' * 32}"}
    request.query_params = {}
    return request


async def _set_caregiver(db: Database, who: str) -> None:
    await db.db.execute(
        "UPDATE patients SET caregiver_email = ? WHERE patient_id = ?", (who, PRIMARY_TEST_UUID)
    )
    await db.db.commit()


async def test_caregiver_usage_is_counted(db: Database):
    await _set_caregiver(db, CARER)
    with patch.object(server, "_get_dashboard_email", return_value=CARER):
        await server._note_dashboard_usage(_request(), db, PRIMARY_TEST_UUID, "doc_detail_open")
        await server._note_dashboard_usage(_request(), db, PRIMARY_TEST_UUID, "upload_file", n=2)
    counts = await _counts(db)
    assert sorted((s, c) for (_d, s), c in counts.items()) == [
        ("doc_detail_open", 1),
        ("upload_file", 2),
    ]


async def test_session_counts_once_per_tid_and_day(db: Database):
    await _set_caregiver(db, CARER)
    with patch.object(server, "_get_dashboard_email", return_value=CARER):
        for _ in range(3):
            await server._note_dashboard_usage(_request("aaaa"), db, PRIMARY_TEST_UUID, "session")
        await server._note_dashboard_usage(_request("bbbb"), db, PRIMARY_TEST_UUID, "session")
    assert list((await _counts(db)).values()) == [2]


async def test_admin_read_only_view_bearer_and_sentinel_count_nothing(db: Database):
    await _set_caregiver(db, CARER)
    with patch.object(server, "_get_dashboard_email", return_value=OTHER):
        await server._note_dashboard_usage(_request(), db, PRIMARY_TEST_UUID, "export")
    with patch.object(server, "_get_dashboard_email", return_value=None):  # operator bearer
        await server._note_dashboard_usage(_request(), db, PRIMARY_TEST_UUID, "export")
    with patch.object(server, "_get_dashboard_email", return_value=CARER):
        await server._note_dashboard_usage(_request(), db, NO_PATIENT_ACCESS_SENTINEL, "export")
        await server._note_dashboard_usage(_request(), db, None, "export")
    assert await _counts(db) == {}


async def test_dashboard_hook_never_raises(db: Database):
    with patch.object(server, "_get_dashboard_email", side_effect=RuntimeError("x")):
        await server._note_dashboard_usage(_request(), db, PRIMARY_TEST_UUID, "export")


def test_hooks_sit_in_the_routes():
    """Every dashboard signal is counted by its route (server side, no beacon)."""
    import inspect

    expected = {
        "api_documents": '"session"',
        "api_doc_detail": '"doc_detail_open"',
        "api_doc_thumbnails": '"quicklook_open"',
        "api_upload": '"upload_file"',
        "api_patient_export": '"export"',
        "api_chat": '"chat_turn"',
    }
    for fn, signal in expected.items():
        src = inspect.getsource(getattr(server, fn))
        assert "_note_dashboard_usage" in src and signal in src, fn
    assert set(usage.DASHBOARD_SIGNALS) == {s.strip('"') for s in expected.values()}


def test_inbound_filing_counts_a_filed_mail():
    import inspect

    from oncofiles import inbound_email

    assert '"inbound_mail_filed"' in inspect.getsource(inbound_email._process_message)

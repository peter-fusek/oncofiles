"""#709 / #1164: usage_daily edge cases — session dedupe, admin refusal, idempotent upsert.

Synthetic values only (invented names and addresses, dates 2031+).
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from oncofiles import server, usage
from oncofiles.constants import NO_PATIENT_ACCESS_SENTINEL
from oncofiles.database import Database
from tests.helpers import PRIMARY_TEST_UUID

CARER = "carer.synthetic@example.invalid"
ADMIN = "admin.synthetic@example.invalid"
SECRET = "test-secret-1164"


@pytest.fixture(autouse=True)
def _fresh():
    usage._reset_for_tests()
    with patch("oncofiles.config.MCP_BEARER_TOKEN", SECRET):
        yield
    usage._reset_for_tests()


# ── helpers ──────────────────────────────────────────────────────────────


def _request(tid: str = "0123456789abcdef"):
    request = MagicMock()
    request.headers = {"authorization": f"Bearer session:someone|9999999999|{tid}|{'0' * 32}"}
    request.query_params = {}
    return request


async def _set_caregiver(db, who: str) -> None:
    await db.db.execute(
        "UPDATE patients SET caregiver_email = ? WHERE patient_id = ?", (who, PRIMARY_TEST_UUID)
    )
    await db.db.commit()


async def _counts(db):
    async with db.db.execute(
        "SELECT usage_date, signal, event_count FROM usage_daily WHERE patient_id = ?",
        (PRIMARY_TEST_UUID,),
    ) as cur:
        return {(r["usage_date"], r["signal"]): r["event_count"] for r in await cur.fetchall()}


# ── one session per tid per day ───────────────────────────────────────────


async def test_session_counts_once_per_tid_patient_and_day(db: Database):
    """Repeated calls with the same tid/patient/day count once (note_session dedupe)."""
    await _set_caregiver(db, CARER)
    with patch.object(server, "_get_dashboard_email", return_value=CARER):
        for _ in range(5):
            req = _request("same-tid")
            await server._note_dashboard_usage(req, db, PRIMARY_TEST_UUID, "session")
    counts = await _counts(db)
    assert counts == {("2026-12-06", "session"): 1}


async def test_different_tids_count_separately(db: Database):
    """Different session tids on the same day count independently."""
    await _set_caregiver(db, CARER)
    with patch.object(server, "_get_dashboard_email", return_value=CARER):
        await server._note_dashboard_usage(_request("tid-a"), db, PRIMARY_TEST_UUID, "session")
        await server._note_dashboard_usage(_request("tid-b"), db, PRIMARY_TEST_UUID, "session")
        await server._note_dashboard_usage(_request("tid-a"), db, PRIMARY_TEST_UUID, "session")
    counts = await _counts(db)
    assert counts == {("2026-12-06", "session"): 2}


async def test_same_tid_different_days_count_separately(db: Database):
    """The same tid on different UTC days counts once per day."""
    await _set_caregiver(db, CARER)
    with patch.object(server, "_get_dashboard_email", return_value=CARER):
        await server._note_dashboard_usage(_request("tid-x"), db, PRIMARY_TEST_UUID, "session")
        await server._note_dashboard_usage(_request("tid-x"), db, PRIMARY_TEST_UUID, "session")
    # Second day: usage.record with explicit day bypasses note_session dedupe
    assert await usage.record(db, PRIMARY_TEST_UUID, "session", day="2031-06-02")
    counts = await _counts(db)
    assert len(counts) == 2


# ── admin read-only view counts nothing ───────────────────────────────────


async def test_admin_read_only_view_counts_nothing(db: Database):
    """An admin browsing a patient's data does not increment usage counters."""
    await _set_caregiver(db, CARER)
    with patch.object(server, "_get_dashboard_email", return_value=ADMIN):
        await server._note_dashboard_usage(_request(), db, PRIMARY_TEST_UUID, "doc_detail_open")
        await server._note_dashboard_usage(_request(), db, PRIMARY_TEST_UUID, "upload_file", n=3)
        await server._note_dashboard_usage(_request(), db, PRIMARY_TEST_UUID, "session")
    assert await _counts(db) == {}


async def test_operator_bearer_counts_nothing(db: Database):
    """The operator bearer (no dashboard session) does not increment counters."""
    await _set_caregiver(db, CARER)
    with patch.object(server, "_get_dashboard_email", return_value=None):
        await server._note_dashboard_usage(_request(), db, PRIMARY_TEST_UUID, "export")
    assert await _counts(db) == {}


async def test_no_patient_access_sentinel_counts_nothing(db: Database):
    """Cross-patient access sentinel does not increment counters."""
    await _set_caregiver(db, CARER)
    with patch.object(server, "_get_dashboard_email", return_value=CARER):
        await server._note_dashboard_usage(_request(), db, NO_PATIENT_ACCESS_SENTINEL, "export")
        await server._note_dashboard_usage(_request(), db, None, "session")
    assert await _counts(db) == {}


# ── idempotent upsert ────────────────────────────────────────────────────


async def test_upsert_is_idempotent(db: Database):
    """Running bump_usage_daily twice for the same (patient, day, signal) gives one row."""
    assert await usage.record(db, PRIMARY_TEST_UUID, "export", day="2031-09-15")
    assert await usage.record(db, PRIMARY_TEST_UUID, "export", day="2031-09-15")
    counts = await _counts(db)
    assert len(counts) == 1
    # The row exists with event_count = 2 (two calls summed), but only one row
    assert counts[("2031-09-15", "export")] == 2


async def test_upsert_idempotent_across_signals(db: Database):
    """Different signals on the same day/patient create separate rows; each upsert is idempotent."""
    assert await usage.record(db, PRIMARY_TEST_UUID, "session", day="2031-11-20")
    assert await usage.record(db, PRIMARY_TEST_UUID, "session", day="2031-11-20")
    assert await usage.record(db, PRIMARY_TEST_UUID, "doc_detail_open", day="2031-11-20")
    assert await usage.record(db, PRIMARY_TEST_UUID, "doc_detail_open", day="2031-11-20")
    counts = await _counts(db)
    assert len(counts) == 2
    assert counts[("2031-11-20", "session")] == 2
    assert counts[("2031-11-20", "doc_detail_open")] == 2


# ── pure note_session dedupe (no DB) ─────────────────────────────────────


def test_note_session_returns_false_on_duplicate():
    """note_session returns False when the same tid/patient/day is repeated."""
    assert usage.note_session("tid:1", "patient-a", "2031-05-10") is True
    assert usage.note_session("tid:1", "patient-a", "2031-05-10") is False
    assert usage.note_session("tid:1", "patient-a", "2031-05-10") is False


def test_note_session_returns_true_for_new_combinations():
    """note_session returns True for each unique (tid, patient, day) triple."""
    assert usage.note_session("t1", "p1", "2031-01-01") is True
    assert usage.note_session("t2", "p1", "2031-01-01") is True
    assert usage.note_session("t1", "p2", "2031-01-01") is True
    assert usage.note_session("t1", "p1", "2031-01-02") is True

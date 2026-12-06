"""Edge cases of the #709 / #1164 ``usage_daily`` counters (#1186).

Complements ``tests/test_709_usage_capture.py``:

* one ``session`` per session tid per patient per UTC day through the real
  dashboard hook (repeated calls count once, a new UTC day counts again, a
  tid-less token falls back to the caller hash);
* an admin's read-only view counts nothing for ANY dashboard signal, and does
  not use up the caregiver's own session slot;
* the upsert keeps one row per (patient, day, signal): running it again
  updates that same row (same id and ``created_at``), ``n=0`` leaves it as it
  was, and two patients never share a row;
* the DB writer refuses non-tenant ids itself.

Synthetic values only (invented addresses on example.test, dates 2031+).
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from oncofiles import server, usage
from oncofiles.constants import NO_PATIENT_ACCESS_SENTINEL, SYSTEM_NO_PATIENT
from oncofiles.database import Database
from tests.helpers import PRIMARY_TEST_UUID

CARER = "carer.edge@example.test"
ADMIN = "admin.edge@example.test"
SECRET = "test-secret-1186"
DAY_1 = "2031-05-06"
DAY_2 = "2031-05-07"
EARLY_DAY = "2031-04-23"
REPEATS = 3
OTHER_PID = "00000000-0000-4000-8000-0000000011b6"


@pytest.fixture(autouse=True)
def _fresh():
    usage._reset_for_tests()
    with patch("oncofiles.config.MCP_BEARER_TOKEN", SECRET):
        yield
    usage._reset_for_tests()


def _request(tid: str | None = "0123456789abcdef"):
    request = MagicMock()
    if tid is None:  # a legacy three-part token: no tid
        token = f"session:someone|9999999999|{'0' * 32}"
    else:
        token = f"session:someone|9999999999|{tid}|{'0' * 32}"
    request.headers = {"authorization": f"Bearer {token}"}
    request.query_params = {}
    return request


async def _set_caregiver(db: Database, who: str, pid: str = PRIMARY_TEST_UUID) -> None:
    await db.db.execute("UPDATE patients SET caregiver_email = ? WHERE patient_id = ?", (who, pid))
    await db.db.commit()


async def _rows(db: Database) -> list[dict]:
    async with db.db.execute(
        "SELECT id, patient_id, usage_date, signal, event_count, created_at "
        "FROM usage_daily ORDER BY id"
    ) as cur:
        return [dict(r) for r in await cur.fetchall()]


async def _add_other_patient(db: Database) -> None:
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name) VALUES (?, ?, ?)",
        (OTHER_PID, "edge-other-1186", "Edge Other"),
    )
    await db.db.commit()


# ── one session per tid per day ──────────────────────────────────────────


async def test_repeated_session_calls_on_one_day_count_once(db: Database, monkeypatch):
    await _set_caregiver(db, CARER)
    monkeypatch.setattr(usage, "today", lambda now=None: DAY_1)
    with patch.object(server, "_get_dashboard_email", return_value=CARER):
        for _ in range(5):
            await server._note_dashboard_usage(_request("aaaa"), db, PRIMARY_TEST_UUID, "session")
    rows = await _rows(db)
    assert [(r["usage_date"], r["signal"], r["event_count"]) for r in rows] == [
        (DAY_1, "session", 1)
    ]


async def test_same_tid_counts_again_on_the_next_utc_day(db: Database, monkeypatch):
    await _set_caregiver(db, CARER)
    with patch.object(server, "_get_dashboard_email", return_value=CARER):
        for day in (DAY_1, DAY_2):
            monkeypatch.setattr(usage, "today", lambda now=None, d=day: d)
            for _ in range(REPEATS):
                await server._note_dashboard_usage(
                    _request("aaaa"), db, PRIMARY_TEST_UUID, "session"
                )
    got = {(r["usage_date"], r["signal"]): r["event_count"] for r in await _rows(db)}
    assert sorted(got) == sorted([(DAY_1, "session"), (DAY_2, "session")])
    assert set(got.values()) == {1}


async def test_session_dedupe_does_not_swallow_other_signals(db: Database, monkeypatch):
    await _set_caregiver(db, CARER)
    monkeypatch.setattr(usage, "today", lambda now=None: DAY_1)
    with patch.object(server, "_get_dashboard_email", return_value=CARER):
        for _ in range(3):
            await server._note_dashboard_usage(_request("aaaa"), db, PRIMARY_TEST_UUID, "session")
            await server._note_dashboard_usage(
                _request("aaaa"), db, PRIMARY_TEST_UUID, "doc_detail_open"
            )
    got = {r["signal"]: r["event_count"] for r in await _rows(db)}
    assert got == {"session": 1, "doc_detail_open": 3}


async def test_tidless_token_dedupes_on_the_caller(db: Database, monkeypatch):
    await _set_caregiver(db, CARER)
    monkeypatch.setattr(usage, "today", lambda now=None: DAY_1)
    with patch.object(server, "_get_dashboard_email", return_value=CARER):
        for _ in range(3):
            await server._note_dashboard_usage(_request(None), db, PRIMARY_TEST_UUID, "session")
    assert [r["event_count"] for r in await _rows(db)] == [1]
    assert all(k[0].startswith("caller:") for k in usage._sessions)
    assert not any(CARER in k[0] for k in usage._sessions)  # a hash, never the address


def test_session_key_uses_the_tid_when_present():
    assert server._dashboard_session_key(_request("beef"), CARER) == "tid:beef"
    assert server._dashboard_session_key(_request(None), CARER).startswith("caller:")


# ── admin read-only view counts nothing ──────────────────────────────────


@pytest.mark.parametrize("signal", usage.DASHBOARD_SIGNALS)
async def test_admin_read_only_view_counts_no_dashboard_signal(db: Database, signal):
    await _set_caregiver(db, CARER)
    with patch.object(server, "_get_dashboard_email", return_value=ADMIN):
        await server._note_dashboard_usage(_request("adm1"), db, PRIMARY_TEST_UUID, signal)
        await server._note_dashboard_usage(_request("adm1"), db, PRIMARY_TEST_UUID, signal, n=3)
    assert await _rows(db) == []
    assert usage.counters()["recorded"] == 0


async def test_admin_view_leaves_the_caregivers_session_slot(db: Database, monkeypatch):
    await _set_caregiver(db, CARER)
    monkeypatch.setattr(usage, "today", lambda now=None: DAY_1)
    with patch.object(server, "_get_dashboard_email", return_value=ADMIN):
        await server._note_dashboard_usage(_request("adm1"), db, PRIMARY_TEST_UUID, "session")
    with patch.object(server, "_get_dashboard_email", return_value=CARER):
        await server._note_dashboard_usage(_request("car1"), db, PRIMARY_TEST_UUID, "session")
    assert [(r["signal"], r["event_count"]) for r in await _rows(db)] == [("session", 1)]


async def test_patient_without_a_caregiver_counts_nothing(db: Database):
    await _set_caregiver(db, "")
    with patch.object(server, "_get_dashboard_email", return_value=CARER):
        await server._note_dashboard_usage(_request(), db, PRIMARY_TEST_UUID, "export")
    assert await _rows(db) == []


async def test_unknown_patient_counts_nothing(db: Database):
    with patch.object(server, "_get_dashboard_email", return_value=CARER):
        await server._note_dashboard_usage(
            _request(), db, "00000000-0000-4000-8000-0000000011ff", "export"
        )
    assert await _rows(db) == []


async def test_caregiver_match_is_case_insensitive_and_list_aware(db: Database):
    await _set_caregiver(db, f"other.edge@example.test, {CARER}")
    with patch.object(server, "_get_dashboard_email", return_value=CARER.upper()):
        await server._note_dashboard_usage(_request(), db, PRIMARY_TEST_UUID, "export")
    assert [(r["signal"], r["event_count"]) for r in await _rows(db)] == [("export", 1)]


async def test_sentinel_never_reaches_the_db(db: Database):
    calls: list = []

    async def spy(**kw):
        calls.append(kw)

    with (
        patch.object(server, "_get_dashboard_email", return_value=CARER),
        patch.object(db, "bump_usage_daily", spy),
    ):
        await server._note_dashboard_usage(_request(), db, NO_PATIENT_ACCESS_SENTINEL, "session")
    assert calls == []
    assert len(usage._sessions) == 0  # checked before the dedupe, too


# ── the upsert ───────────────────────────────────────────────────────────


async def test_upsert_twice_updates_the_same_row(db: Database):
    await db.bump_usage_daily(patient_id=PRIMARY_TEST_UUID, day=DAY_1, signal="export")
    (before,) = await _rows(db)
    await db.bump_usage_daily(patient_id=PRIMARY_TEST_UUID, day=DAY_1, signal="export")
    (after,) = await _rows(db)
    assert after["id"] == before["id"]
    assert after["created_at"] == before["created_at"]
    assert before["event_count"] == 1
    assert after["event_count"] == before["event_count"] + 1


async def test_upsert_with_zero_leaves_the_row_unchanged(db: Database):
    await db.bump_usage_daily(patient_id=PRIMARY_TEST_UUID, day=DAY_1, signal="upload_file", n=4)
    before = await _rows(db)
    for _ in range(2):
        await db.bump_usage_daily(
            patient_id=PRIMARY_TEST_UUID, day=DAY_1, signal="upload_file", n=0
        )
    assert await _rows(db) == before


async def test_upsert_keys_on_patient_day_and_signal(db: Database):
    await _add_other_patient(db)
    for pid in (PRIMARY_TEST_UUID, OTHER_PID):
        await db.bump_usage_daily(patient_id=pid, day=DAY_1, signal="export")
    await db.bump_usage_daily(patient_id=PRIMARY_TEST_UUID, day=DAY_2, signal="export")
    await db.bump_usage_daily(patient_id=PRIMARY_TEST_UUID, day=DAY_1, signal="chat_turn")
    got = {
        (r["patient_id"], r["usage_date"], r["signal"]): r["event_count"] for r in await _rows(db)
    }
    assert got == {
        (PRIMARY_TEST_UUID, DAY_1, "export"): 1,
        (OTHER_PID, DAY_1, "export"): 1,
        (PRIMARY_TEST_UUID, DAY_2, "export"): 1,
        (PRIMARY_TEST_UUID, DAY_1, "chat_turn"): 1,
    }


async def test_usage_daily_rows_filters_by_window_and_patient(db: Database):
    await _add_other_patient(db)
    await db.bump_usage_daily(patient_id=PRIMARY_TEST_UUID, day=EARLY_DAY, signal="export")
    await db.bump_usage_daily(patient_id=PRIMARY_TEST_UUID, day=DAY_1, signal="export", n=2)
    await db.bump_usage_daily(patient_id=OTHER_PID, day=DAY_2, signal="session")
    every = await db.usage_daily_rows(since=DAY_1)
    assert every == [
        {
            "patient_id": PRIMARY_TEST_UUID,
            "usage_date": DAY_1,
            "signal": "export",
            "event_count": 2,
        },
        {
            "patient_id": OTHER_PID,
            "usage_date": DAY_2,
            "signal": "session",
            "event_count": 1,
        },
    ]
    own = await db.usage_daily_rows(since="2031-01-01", patient_id=PRIMARY_TEST_UUID)
    assert [r["usage_date"] for r in own] == [EARLY_DAY, DAY_1]
    assert [r["event_count"] for r in own] == [1, 2]


@pytest.mark.parametrize(
    "bad", ["", "   ", "default", NO_PATIENT_ACCESS_SENTINEL, SYSTEM_NO_PATIENT, None]
)
async def test_writer_refuses_non_tenant_ids(db: Database, bad):
    with pytest.raises(ValueError):
        await db.bump_usage_daily(patient_id=bad, day=DAY_1, signal="export")
    assert await _rows(db) == []

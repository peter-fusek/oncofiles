"""#709 adoption overview edge cases: POLL_TOOLS, static_bearer, week-2 boundaries.

Synthetic values only (invented names, slugs and dates 2031+).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

from oncofiles import adoption
from oncofiles.database import Database
from tests.helpers import PRIMARY_TEST_UUID


def ts(day: str, clock: str = "11:00:00") -> str:
    """An ISO UTC instant from a date and a clock (synthetic)."""
    return day + "T" + clock + "Z"


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


NOW = utc("2031-03-17 09:00")  # a Tuesday morning


async def _log(db: Database, *, at: str, tool="search_documents", agent="auto",
               auth="oauth", kind="claude", result="", channel="", status="ok",
               caller="h1", pid=PRIMARY_TEST_UUID) -> None:  # fmt: skip
    await db.db.execute(
        "INSERT INTO activity_log (session_id, agent_id, tool_name, status, patient_id, "
        "auth_method, caller_email_hash, client_kind, result, channel, created_at) "
        "VALUES ('s', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (agent, tool, status, pid, auth, caller, kind, result, channel, at),
    )
    await db.db.commit()


async def _set_patient(db: Database, created_at: str | None = None) -> None:
    if created_at is None:
        created_at = ts("2031-03-10", "08:00:00")
    await db.db.execute(
        "UPDATE patients SET slug = 'nova-synthetic', display_name = 'Nora Synthetic', "
        "created_at = ? WHERE patient_id = ?",
        (created_at, PRIMARY_TEST_UUID),
    )
    await db.db.commit()


# ── POLL_TOOLS filter ────────────────────────────────────────────────────


async def test_poll_tools_are_excluded_from_mcp_counts(db: Database):
    """Polling tools (curated_reocr_status, curated_folder_status) must not appear in
    the overview's MCP counts even when they are present in activity_log."""
    await _set_patient(db)
    # A real OAuth call (counts).
    await _log(db, at=ts("2031-03-16", "10:00:00"), kind="claude")
    # Poll tools (must be excluded).
    await _log(db, at=ts("2031-03-16", "11:00:00"), tool="curated_reocr_status")
    await _log(db, at=ts("2031-03-16", "12:00:00"), tool="curated_folder_status")
    await _log(db, at=ts("2031-03-16", "13:00:00"), tool="curated_reocr_status")
    data = await adoption.overview(db, weeks=2, now=NOW)
    (p,) = [x for x in data["patients"] if x["patient_id"] == PRIMARY_TEST_UUID]
    # Only the real call counts; poll tools are filtered out.
    assert p["mcp_by_client"] == {"claude": 1}
    # The poll tools are listed in the response metadata.
    assert set(data["poll_tools_excluded"]) == {"curated_reocr_status", "curated_folder_status"}


# ── static_bearer excluded ───────────────────────────────────────────────


async def test_static_bearer_calls_are_excluded(db: Database):
    """Operator traffic (auth_method='static_bearer') must not appear in adoption counts."""
    await _set_patient(db)
    # A real OAuth call (counts).
    await _log(db, at=ts("2031-03-16", "10:00:00"), kind="claude")
    # static_bearer calls (must be excluded).
    await _log(db, at=ts("2031-03-16", "11:00:00"), auth="static_bearer", kind="bearer")
    await _log(db, at=ts("2031-03-16", "12:00:00"), auth="static_bearer", kind="bearer")
    data = await adoption.overview(db, weeks=2, now=NOW)
    (p,) = [x for x in data["patients"] if x["patient_id"] == PRIMARY_TEST_UUID]
    assert p["mcp_by_client"] == {"claude": 1}
    t = data["totals"]
    assert t["mcp_calls"] == 1


# ── week-2 retention boundaries ──────────────────────────────────────────

# The SQL window is: created_at >= +7 days AND created_at < +14 days.
# Day 7 is inclusive, day 14 is exclusive (strictly less than).


async def test_week2_boundary_day_7_is_included(db: Database):
    """Activity exactly 7 days after creation falls inside the week-2 window."""
    await _set_patient(db, created_at=ts("2031-03-10", "08:00:00"))
    # 7 days after creation = 2031-03-17 (same day as NOW).
    await _log(db, at=ts("2031-03-17", "08:00:00"))
    data = await adoption.overview(db, weeks=2, now=NOW)
    (p,) = [x for x in data["patients"] if x["patient_id"] == PRIMARY_TEST_UUID]
    assert p["funnel"]["active_week2"] is True


async def test_week2_boundary_day_8_is_included(db: Database):
    """Activity on day 8 (one past the boundary) is still inside week-2."""
    await _set_patient(db, created_at=ts("2031-03-09", "08:00:00"))
    # 8 days after creation = 2031-03-17.
    await _log(db, at=ts("2031-03-17", "08:00:00"))
    data = await adoption.overview(db, weeks=2, now=NOW)
    (p,) = [x for x in data["patients"] if x["patient_id"] == PRIMARY_TEST_UUID]
    assert p["funnel"]["active_week2"] is True


async def test_week2_boundary_day_14_is_excluded(db: Database):
    """Activity exactly 14 days after creation falls OUTSIDE the week-2 window.

    The SQL uses ``< +14 days`` (strictly less than), so day 14 is excluded.
    """
    await _set_patient(db, created_at=ts("2031-03-03", "08:00:00"))
    # 14 days after creation = 2031-03-17 (exactly the NOW date).
    await _log(db, at=ts("2031-03-17", "08:00:00"))
    data = await adoption.overview(db, weeks=2, now=NOW)
    (p,) = [x for x in data["patients"] if x["patient_id"] == PRIMARY_TEST_UUID]
    # Day 14 is NOT in the window, and today equals day 14 so w2=False.
    assert p["funnel"]["active_week2"] is False


async def test_week2_boundary_day_15_is_excluded(db: Database):
    """Activity 15 days after creation is clearly outside the week-2 window."""
    await _set_patient(db, created_at=ts("2031-03-02", "08:00:00"))
    # 15 days after creation = 2031-03-17.
    await _log(db, at=ts("2031-03-17", "08:00:00"))
    data = await adoption.overview(db, weeks=2, now=NOW)
    (p,) = [x for x in data["patients"] if x["patient_id"] == PRIMARY_TEST_UUID]
    assert p["funnel"]["active_week2"] is False


async def test_week2_boundary_day_6_is_not_yet_over(db: Database):
    """Activity on day 6 (before the week-2 window starts) does not count,
    and because today is still within 14 days of creation the result is None."""
    await _set_patient(db, created_at=ts("2031-03-11", "08:00:00"))
    # 6 days after creation = 2031-03-17 (NOW).
    await _log(db, at=ts("2031-03-17", "08:00:00"))
    data = await adoption.overview(db, weeks=2, now=NOW)
    (p,) = [x for x in data["patients"] if x["patient_id"] == PRIMARY_TEST_UUID]
    # Day 6 is before the +7 day window; today = day 6 so w2=None.
    assert p["funnel"]["active_week2"] is None


# ── empty DB returns zeros ───────────────────────────────────────────────


async def test_empty_db_returns_zeros(db: Database):
    """Calling overview with no patients and no activity returns zeros without errors.

    The migration seed inserts one patient ('erika' → PRIMARY_TEST_UUID); we
    delete it so the view truly sees an empty DB.
    """
    await db.db.execute(
        "DELETE FROM patients WHERE patient_id = ?",
        (PRIMARY_TEST_UUID,),
    )
    await db.db.commit()
    data = await adoption.overview(db, weeks=2, now=NOW)
    assert isinstance(data["patients"], list) and len(data["patients"]) == 0
    t = data["totals"]
    assert t["mcp_calls"] == 0
    assert t["mcp_errors"] == 0
    assert t["error_rate"] is None
    assert t["wau"] == 0 and t["mau"] == 0
    assert t["chat_turns"] == 0
    json.dumps(data)  # must serialise without error


async def test_empty_db_with_patient_but_no_activity(db: Database):
    """A patient with no activity returns zeros for all counts."""
    await _set_patient(db)
    data = await adoption.overview(db, weeks=2, now=NOW)
    (p,) = [x for x in data["patients"] if x["patient_id"] == PRIMARY_TEST_UUID]
    assert p["mcp_by_client"] == {}
    assert p["chat_by_result"] == {}
    assert p["usage"] == {}
    assert p["weekly_active_days"] == [0, 0]
    f = p["funnel"]
    assert f["active_week2"] is None  # not enough time passed

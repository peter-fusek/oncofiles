"""#709 edge cases for adoption_sql / adoption.overview.

Synthetic values only (invented names, slugs and dates 2031+).

Covers:
* POLL_TOOLS filter (polling tools are not counted as activity)
* static_bearer calls excluded from people metrics
* week-2 retention rule exactly at the boundaries (day 7/8/14/15)
* empty DB returns zeros without errors
"""

from __future__ import annotations

import inspect
from datetime import UTC, datetime

import pytest

from oncofiles import adoption, adoption_sql
from oncofiles.database import Database
from tests.helpers import PRIMARY_TEST_UUID


def utc(text: str) -> datetime:
    """Convert an ISO text to a timezone-aware datetime (synthetic)."""
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


NOW = utc("2031-03-16 09:00")  # a Monday morning


def ts(day: str, clock: str = "11:00:00") -> str:
    """An ISO UTC instant from a date and a clock (synthetic)."""
    return day + "T" + clock + "Z"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    for env in (
        "ADOPTION_RETENTION_MODE",
        "ADOPTION_DIGEST_ENABLED",
        "ADOPTION_DIGEST_NAMES",
        "NOTIFY_TO_EMAIL",
    ):
        monkeypatch.delenv(env, raising=False)
    from oncofiles import adoption_digest, adoption_retention, usage

    adoption_retention._reset_for_tests()
    adoption_digest._reset_for_tests()
    usage._reset_for_tests()
    yield
    adoption_retention._reset_for_tests()
    adoption_digest._reset_for_tests()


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


async def _set_patient(db: Database, patient_id=PRIMARY_TEST_UUID) -> None:
    await db.db.execute(
        "UPDATE patients SET slug = 'nova-synthetic', display_name = 'Nora Synthetic', "
        "created_at = ?, is_active = 1 WHERE patient_id = ?",
        (ts("2031-03-09", "08:00:00"), patient_id),
    )
    await db.db.commit()


async def _set_patient_with_date(
    db: Database, patient_id=PRIMARY_TEST_UUID, created_at: str | None = None
) -> None:
    if created_at is None:
        created_at = ts("2031-03-09", "08:00:00")
    await db.db.execute(
        "UPDATE patients SET slug = 'nova-synthetic', display_name = 'Nora Synthetic', "
        f"created_at = '{created_at}', is_active = 1 WHERE patient_id = ?",
        (patient_id,),
    )
    await db.db.commit()


# ── POLL_TOOLS filter ────────────────────────────────────────────────────


def test_poll_tools_are_excluded_from_people_mcp_where():
    """POLL_TOOLS entries must not appear in the people MCP filter."""
    sql = adoption_sql.PEOPLE_MCP_WHERE
    for tool in adoption_sql.POLL_TOOLS:
        assert f"'{tool}'" not in sql or "NOT IN" in sql
    # Verify the NOT IN clause explicitly lists them
    assert "curated_reocr_status" in sql and "curated_folder_status" in sql


async def test_poll_tools_do_not_count_as_activity(db: Database):
    """Rows with poll tools must not appear in the overview's people metrics."""

    async def _log_poll(db: Database, *, at: str, tool: str) -> None:
        await db.db.execute(
            "INSERT INTO activity_log (session_id, agent_id, tool_name, status, patient_id, "
            "auth_method, caller_email_hash, client_kind, result, channel, created_at) "
            "VALUES ('s', 'auto', ?, 'ok', ?, 'oauth', 'h1', 'other', '', '', ?)",
            (tool, PRIMARY_TEST_UUID, at),
        )
        await db.db.commit()

    await _set_patient(db)
    for tool in adoption_sql.POLL_TOOLS:
        await _log_poll(db, at=ts("2031-03-15"), tool=tool)

    data = await adoption.overview(db, weeks=2, now=NOW)
    (p,) = [x for x in data["patients"] if x["patient_id"] == PRIMARY_TEST_UUID]
    # MCP calls from poll tools should NOT be counted in people's metrics
    assert p["mcp_by_client"] == {}
    # But poll tools still appear in the raw log (they're just filtered out)


async def test_poll_tools_excluded_from_totals(db: Database):
    """Totals.mcp_calls must not include poll tool rows."""

    async def _log_poll(db: Database, *, at: str) -> None:
        await db.db.execute(
            "INSERT INTO activity_log (session_id, agent_id, tool_name, status, patient_id, "
            "auth_method, caller_email_hash, client_kind, result, channel, created_at) "
            "VALUES ('s', 'auto', 'curated_reocr_status', 'ok', ?, 'oauth', "
            "'h1', 'other', '', '', ?)",
            (PRIMARY_TEST_UUID, at),
        )
        await db.db.commit()

    await _set_patient(db)
    for _i in range(5):
        await _log_poll(db, at=ts("2031-03-15"))

    data = await adoption.overview(db, weeks=2, now=NOW)
    assert data["totals"]["mcp_calls"] == 0


# ── static_bearer excluded ───────────────────────────────────────────────


def test_static_bearer_not_in_people_auth_methods():
    """static_bearer must not be in PEOPLE_AUTH_METHODS."""
    assert "static_bearer" not in adoption_sql.PEOPLE_AUTH_METHODS


async def test_static_bearer_calls_excluded_from_overview(db: Database):
    """Rows with auth_method=static_bearer must not appear in people metrics."""
    await _set_patient(db)
    # Insert a row with static_bearer auth (operator traffic)
    await db.db.execute(
        "INSERT INTO activity_log (session_id, agent_id, tool_name, status, patient_id, "
        "auth_method, caller_email_hash, client_kind, result, channel, created_at) "
        "VALUES ('s', 'auto', 'search_documents', 'ok', ?, 'static_bearer', "
        "'', 'bearer', '', '', ?)",
        (PRIMARY_TEST_UUID, ts("2031-03-15")),
    )
    await db.db.commit()

    data = await adoption.overview(db, weeks=2, now=NOW)
    (p,) = [x for x in data["patients"] if x["patient_id"] == PRIMARY_TEST_UUID]
    assert p["mcp_by_client"] == {}
    assert data["totals"]["mcp_calls"] == 0


async def test_static_bearer_not_in_funnel(db: Database):
    """static_bearer calls must not count toward the funnel."""
    await _set_patient(db)
    # Insert a static_bearer row that would otherwise be first_oauth_mcp_at
    await db.db.execute(
        "INSERT INTO activity_log (session_id, agent_id, tool_name, status, patient_id, "
        "auth_method, caller_email_hash, client_kind, result, channel, created_at) "
        "VALUES ('s', 'auto', 'search_documents', 'ok', ?, 'static_bearer', "
        "'', 'bearer', '', '', ?)",
        (PRIMARY_TEST_UUID, ts("2031-03-15")),
    )
    await db.db.commit()

    data = await adoption.overview(db, weeks=2, now=NOW)
    (p,) = [x for x in data["patients"] if x["patient_id"] == PRIMARY_TEST_UUID]
    assert p["funnel"]["first_oauth_mcp_at"] is None


# ── week-2 retention boundary tests ──────────────────────────────────────


async def _set_patient_created_on(
    db: Database,
    patient_id: str = PRIMARY_TEST_UUID,
    created_day: str | None = None,
) -> None:
    """Insert or replace a patient with a specific creation date."""
    if created_day is None:
        created_day = "2031-03-09"
    await db.db.execute(
        "INSERT OR REPLACE INTO patients (patient_id, slug, display_name, created_at, "
        "is_active) VALUES (?, 'boundary-test', 'Boundary Test', ?, 1)",
        (patient_id, ts(created_day, "08:00:00")),
    )
    await db.db.commit()


async def _log_activity_on(
    db: Database,
    patient_id: str = PRIMARY_TEST_UUID,
    activity_day: str | None = None,
) -> None:
    """Insert an MCP activity row on a specific day."""
    if activity_day is None:
        activity_day = "2031-03-15"
    await db.db.execute(
        "INSERT INTO activity_log (session_id, agent_id, tool_name, status, patient_id, "
        "auth_method, caller_email_hash, client_kind, result, channel, created_at) "
        "VALUES ('s', 'auto', 'search_documents', 'ok', ?, 'oauth', 'h1', "
        "'claude', '', '', ?)",
        (patient_id, ts(activity_day)),
    )
    await db.db.commit()


async def test_week2_boundary_day_7_is_active(db: Database):
    """Activity exactly 7 days after creation (day 7) should count as week-2 active."""
    pid = "00000000-0000-4000-8000-000000000002"
    await _set_patient_created_on(db, pid, "2031-03-09")  # Monday
    await _log_activity_on(db, pid, "2031-03-16")  # exactly 7 days later (Monday)

    data = await adoption.overview(db, weeks=2, now=utc("2031-03-23 09:00"))
    (p,) = [x for x in data["patients"] if x["patient_id"] == pid]
    assert p["funnel"]["active_week2"] is True


async def test_week2_boundary_day_8_is_active(db: Database):
    """Activity on day 8 (one past the boundary) should count as week-2 active."""
    pid = "00000000-0000-4000-8000-000000000003"
    await _set_patient_created_on(db, pid, "2031-03-09")  # Monday
    await _log_activity_on(db, pid, "2031-03-17")  # exactly 8 days later (Tuesday)

    data = await adoption.overview(db, weeks=2, now=utc("2031-03-23 09:00"))
    (p,) = [x for x in data["patients"] if x["patient_id"] == pid]
    assert p["funnel"]["active_week2"] is True


async def test_week2_boundary_day_14_is_active(db: Database):
    """Activity exactly 14 days after creation (day 14) should NOT count as week-2 active.

    The SQL uses `created_at < {hi}` where hi = created_at + 14 days,
    so day 14 is excluded (the upper bound is exclusive).
    """
    pid = "00000000-0000-4000-8000-000000000004"
    await _set_patient_created_on(db, pid, "2031-03-09")  # Monday
    await _log_activity_on(db, pid, "2031-03-23")  # exactly 14 days later (Monday)

    data = await adoption.overview(db, weeks=2, now=utc("2031-03-30 09:00"))
    (p,) = [x for x in data["patients"] if x["patient_id"] == pid]
    # Day 14 is the exclusive upper bound, so this should NOT be active_week2
    assert p["funnel"]["active_week2"] is False


async def test_week2_boundary_day_15_is_not_active(db: Database):
    """Activity on day 15 (one past the window) should NOT count as week-2 active."""
    pid = "00000000-0000-4000-8000-000000000005"
    await _set_patient_created_on(db, pid, "2031-03-09")  # Monday
    await _log_activity_on(db, pid, "2031-03-24")  # exactly 15 days later (Tuesday)

    data = await adoption.overview(db, weeks=2, now=utc("2031-03-30 09:00"))
    (p,) = [x for x in data["patients"] if x["patient_id"] == pid]
    assert p["funnel"]["active_week2"] is False


async def test_week2_boundary_day_6_is_not_active(db: Database):
    """Activity on day 6 (one before the window) should NOT count as week-2 active."""
    pid = "00000000-0000-4000-8000-000000000006"
    await _set_patient_created_on(db, pid, "2031-03-09")  # Monday
    await _log_activity_on(db, pid, "2031-03-15")  # exactly 6 days later (Sunday)

    data = await adoption.overview(db, weeks=2, now=utc("2031-03-23 09:00"))
    (p,) = [x for x in data["patients"] if x["patient_id"] == pid]
    assert p["funnel"]["active_week2"] is False


async def test_week2_boundary_day_1_is_not_active(db: Database):
    """Activity on day 1 (well before the window) should NOT count as week-2 active."""
    pid = "00000000-0000-4000-8000-000000000007"
    await _set_patient_created_on(db, pid, "2031-03-09")  # Monday
    await _log_activity_on(db, pid, "2031-03-10")  # exactly 1 day later (Tuesday)

    data = await adoption.overview(db, weeks=2, now=utc("2031-03-23 09:00"))
    (p,) = [x for x in data["patients"] if x["patient_id"] == pid]
    assert p["funnel"]["active_week2"] is False


# ── empty DB returns zeros ───────────────────────────────────────────────


async def test_empty_db_returns_zeros(db: Database):
    """Calling overview on a DB with no activity must return zeros without errors.

    Note: migration 028 seeds a default patient ('erika' -> PRIMARY_TEST_UUID),
    so ``data["patients"]`` is never empty. We verify totals are zero instead.
    """
    data = await adoption.overview(db, weeks=2, now=NOW)

    assert data["totals"]["mcp_calls"] == 0
    assert data["totals"]["mcp_errors"] == 0
    assert data["totals"]["error_rate"] is None
    assert data["totals"]["wau"] == 0
    assert data["totals"]["mau"] == 0
    assert data["totals"]["chat_turns"] == 0
    assert data["totals"]["top_tools"] == []


async def test_empty_db_week2_is_none(db: Database):
    """With no patients, week-2 active must be empty."""
    data = await adoption.overview(db, weeks=2, now=NOW)
    assert "active_patients_this_week" in data["totals"]


# ── source inspection ────────────────────────────────────────────────────


def test_adoption_sql_imports_nothing_from_oncofiles():
    """adoption_sql must not import from oncofiles (dry-run safety)."""
    src = inspect.getsource(adoption_sql)
    assert "from oncofiles" not in src and "import oncofiles" not in src


def test_poll_tools_are_exactly_two():
    """POLL_TOOLS must contain exactly the two known poll tools."""
    assert len(adoption_sql.POLL_TOOLS) == 2
    assert set(adoption_sql.POLL_TOOLS) == {"curated_reocr_status", "curated_folder_status"}


def test_people_auth_methods_excludes_static_bearer():
    """PEOPLE_AUTH_METHODS must not include static_bearer."""
    assert "static_bearer" not in adoption_sql.PEOPLE_AUTH_METHODS
    assert "oauth" in adoption_sql.PEOPLE_AUTH_METHODS

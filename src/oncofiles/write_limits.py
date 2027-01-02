"""How much one record can be made to grow through the assistant tools.

Every write tool is useful in tens or hundreds of calls. Without a limit one
connected account could add rows without end: nothing is deleted automatically,
so the database and every backup would keep them. Three bounds, counted in the
database, so a restart changes nothing:

* ``rows``: how many rows of a kind one record may hold at all;
* ``day``: how many changes of a kind one record takes in a rolling day
  (imports count every item);
* ``too_long``: how much text one call may carry, for the tools whose own
  rules set no length.

A refusal is a code (``record_limit`` | ``daily_limit`` | ``too_long``) and
nothing is written. Deleting is never refused. The access log of calls that
belong to no record is bounded per caller and day (``log_row``).
"""

from __future__ import annotations

import logging
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TEXT_MAX_BYTES = 32 * 1024  # all texts of one call together

_DAY = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-1 day')"


def _calls(*tools: str) -> str:
    """Calls of these tools for one record in a day, from the access log the
    server writes itself: nothing the caller sends (``source``, ``changed_by``,
    …) decides whether a change counts, and the document pipeline writes no
    such rows."""
    names = ", ".join(f"'{t}'" for t in tools)
    return (
        "SELECT COUNT(*) FROM activity_log WHERE patient_id = ? "
        f"AND created_at >= {_DAY} AND agent_id = 'auto' AND tool_name IN ({names})"
    )


_RECORD_CHANGES = _calls(
    "add_clinical_record", "update_clinical_record", "delete_clinical_record",
    "restore_clinical_record", "verify_fact", "unverify_fact", "correct_fact",
)  # fmt: skip
_EVENT_CHANGES = _calls(
    "add_treatment_event",
    "update_treatment_event",
    "delete_treatment_event",
    "restore_treatment_event",
)
_NOTES = (
    "SELECT COUNT(*) FROM clinical_records r JOIN clinical_record_notes n ON n.record_id = r.id "
    "WHERE r.patient_id = ?"
)
_CARE_EVENTS = f"SELECT COUNT(*) FROM care_events WHERE patient_id = ? AND created_at >= {_DAY}"
_OUTREACH_EVENTS = (
    f"SELECT COUNT(*) FROM outreach_events WHERE patient_id = ? AND created_at >= {_DAY}"
)


@dataclass(frozen=True)
class Limit:
    rows_sql: str | None
    rows: int
    day_sql: str
    day: int


def _care(table: str) -> Limit:
    return Limit(
        f"SELECT COUNT(*) FROM {table} WHERE patient_id = ?", 2_000, _CARE_EVENTS, 3_000
    )  # fmt: skip


LIMITS: dict[str, Limit] = {
    **{
        area: _care(area)
        for area in (
            "agent_rules", "doctor_questions", "care_runs", "care_options", "care_sources",
            "care_signals",
        )
    },
    "outreach_leads": Limit(
        "SELECT COUNT(*) FROM outreach_leads WHERE patient_id = ?", 2_000,
        _OUTREACH_EVENTS, 3_000,
    ),
    "outreach_messages": Limit(
        "SELECT COUNT(*) FROM outreach_messages WHERE patient_id = ?", 10_000,
        _OUTREACH_EVENTS, 3_000,
    ),
    "clinical_records": Limit(
        "SELECT COUNT(*) FROM clinical_records WHERE patient_id = ? "
        "AND extracted_by LIKE 'assistant:%'", 10_000,
        _RECORD_CHANGES, 1_000,
    ),
    "clinical_record_notes": Limit(
        _NOTES, 5_000, f"{_NOTES} AND n.created_at >= {_DAY}", 500
    ),
    "treatment_events": Limit(
        "SELECT COUNT(*) FROM treatment_events WHERE patient_id = ?", 5_000,
        _EVENT_CHANGES, 500,
    ),
    "lesion_link_reviews": Limit(
        None, 0,
        "SELECT COUNT(*) FROM lesion_link_reviews WHERE patient_id = ? "
        f"AND created_at >= {_DAY}", 500,
    ),
}  # fmt: skip


async def _count(db, sql: str, patient_id: str) -> int:
    async with db.db.execute(sql, (patient_id,)) as cur:
        return int((await cur.fetchone())[0])


def too_long(*texts) -> dict[str, Any] | None:
    """The refusal of a call whose texts are together over the limit, or None
    (also for the delete tools, which no count ever refuses)."""
    size = sum(len(str(t).encode("utf-8", "replace")) for t in texts if t)
    if size > TEXT_MAX_BYTES:
        return {"error": "too_long", "detail": f"at most {TEXT_MAX_BYTES} bytes of text"}
    return None


async def refusal(
    db, patient_id: str, kind: str, *, adding: int = 1, texts: tuple = ()
) -> dict[str, Any] | None:
    """Why this write is refused, or None. ``adding`` = new rows (0 = a change
    of a stored row, which counts only toward the day)."""
    if over := too_long(*texts):
        return over
    limit = LIMITS[kind]
    if (
        adding
        and limit.rows_sql
        and await _count(db, limit.rows_sql, patient_id) + adding > limit.rows
    ):
        return {"error": "record_limit", "detail": f"at most {limit.rows} in one record"}
    if await _count(db, limit.day_sql, patient_id) + max(1, adding) > limit.day:
        return {"error": "daily_limit", "detail": f"at most {limit.day} changes a day"}
    return None


# ── access log rows that belong to no record ────────────────────────────────

LOG_ROWS_PER_CALLER_DAY = 1_000
# on every LOG_ROWS_PER_CALLER_DAY-th row: how many calls there were so far
LOG_CUT_NOTE = " [{count} calls of this caller today; only every {step}. further one is stored]"
_MAX_CALLERS = 5_000  # above it all further callers share one count
_log_day = ""
_log_counts: dict[tuple[str, bool], int] = {}
_log_dropped = 0
_log_failed_callers = 0


def log_row(caller: str, *, failed: bool, now: float | None = None) -> tuple[bool, str]:
    """``(store it, note for the row)`` for the access-log row of a call without
    a record. Failed and refused calls have a count of their own, so ordinary
    calls can never push them out. Past the limit every
    ``LOG_ROWS_PER_CALLER_DAY``-th call still gets a row with the count, so a
    long series stays visible, and failed calls also log one warning a day and
    show on readiness. In memory: a restart allows one more day's worth at most."""
    global _log_day, _log_dropped, _log_failed_callers
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    if day != _log_day:
        _log_day, _log_dropped, _log_failed_callers = day, 0, 0
        _log_counts.clear()
    key = (caller, failed)
    if key not in _log_counts and len(_log_counts) >= _MAX_CALLERS:
        key = ("", failed)
    count = _log_counts[key] = _log_counts.get(key, 0) + 1
    step = LOG_ROWS_PER_CALLER_DAY
    if count == step and failed:
        _log_failed_callers += 1
        logger.warning("access log: %d failed calls without a record by one caller today", count)
    if count % step == 0:
        return True, LOG_CUT_NOTE.format(count=count, step=step)
    if count > step:
        _log_dropped += 1
        return False, ""
    return True, ""


# ── operator readiness ──────────────────────────────────────────────────────

DB_ALERT_BYTES = 4 * 1024 * 1024 * 1024
FREE_ALERT_BYTES = 10 * 1024 * 1024 * 1024


def storage_status(db_path: str) -> dict[str, Any]:
    """Size of the database file (with its write-ahead log) and the free space
    next to it; sizes only."""
    path = Path(db_path)
    size = free = None
    try:
        size = sum(
            os.path.getsize(p) for p in (path, Path(f"{path}-wal")) if p.exists()
        )  # fmt: skip
        free = shutil.disk_usage(path.parent).free
    except OSError:
        pass
    return {
        "db_mb": None if size is None else round(size / 1024 / 1024),
        "free_mb": None if free is None else round(free / 1024 / 1024),
        "alerting": size is None or free is None
        or size > DB_ALERT_BYTES or free < FREE_ALERT_BYTES,
        "log_rows_not_written_today": _log_dropped,
        "callers_with_many_failed_calls_today": _log_failed_callers,
    }  # fmt: skip


def _reset_for_tests() -> None:
    global _log_day, _log_dropped, _log_failed_callers
    _log_day, _log_dropped, _log_failed_callers = "", 0, 0
    _log_counts.clear()

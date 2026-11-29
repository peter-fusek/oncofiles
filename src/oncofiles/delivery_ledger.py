"""Delivery ledger: where a patient's incoming documents are right now (#1052).

Operator ``/readiness.delivery_ledger`` only (never ``/health``, never a public
or patient-facing answer). Per patient, keyed by a patient id PREFIX
(:data:`PID_PREFIX_LEN` characters), counts and the oldest age per stage:

* ``received``: inbound mail jobs ``pending`` / ``processing`` (#952 queue);
* ``stored_locally``: ``holding`` = held documents not yet copied to Drive
  (#950 holding store), ``holding_awaiting_move`` = the subset whose trial has
  connected Drive (the mover should take them; its age counts from the later
  of the row and the connection), ``quarantine_pending`` = quarantined mails
  waiting for the caregiver (#950 quarantine; waiting is expected, no alert);
* ``drive_inbox``: the curated probe's ``pending_inbox_count`` and, from the
  probe's in-memory inbox snapshot, the files held for review and the oldest
  Drive ``modifiedTime`` of a file not held for review (an approximation of
  its arrival; in memory, gone on restart, unknown while the snapshot is stale);
* ``failed``: inbound jobs ``failed`` in the last :data:`FAILED_WINDOW_DAYS`
  days and held documents with a ``move_error``.

"Filed but not indexed" is not reported: the read model has no cheap signal
for a filed Drive file the indexer has not mirrored yet (it would need a Drive
listing per patient); see ``notes``.

``alerts``: one entry per patient and stage whose oldest item is older than its
bound (runtime env, seconds): ``LEDGER_ALERT_RECEIVED_S`` (2 h),
``LEDGER_ALERT_HOLDING_S`` (24 h, holding awaiting the move only: a trial
without Drive keeps its files in holding on purpose), ``LEDGER_ALERT_INBOX_S``
(24 h). Unset, empty or invalid → the default.

Cost: three bounded aggregate queries, one after the other on the single DB
connection (never ``asyncio.gather``), plus in-memory curated counters; the
result is cached for :data:`CACHE_TTL_S` seconds behind a lock, so readiness
polling costs at most three queries a minute. A failing source is listed in
``errors`` (a code) and never fails readiness. Codes and counts only: never a
name, file name, address, token or full patient id.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import UTC, datetime, timedelta

logger = logging.getLogger(__name__)

CACHE_TTL_S = 60
PID_PREFIX_LEN = 8
FAILED_WINDOW_DAYS = 7

DEFAULT_BOUNDS_S = {
    "received": 2 * 3600,
    "holding_awaiting_move": 24 * 3600,
    "drive_inbox": 24 * 3600,
}
_BOUND_ENV = {
    "received": "LEDGER_ALERT_RECEIVED_S",
    "holding_awaiting_move": "LEDGER_ALERT_HOLDING_S",
    "drive_inbox": "LEDGER_ALERT_INBOX_S",
}

NOTES = {
    "filed_not_indexed": "not reported: no cheap signal without a Drive listing per patient",
    "drive_inbox_age": "oldest Drive modifiedTime of a non-review inbox file, from memory",
}

_INBOUND_SQL = (
    "SELECT patient_id, state, COUNT(*) AS n, MIN(created_at) AS oldest "
    "FROM inbound_jobs "
    "WHERE state IN ('pending', 'processing') OR (state = 'failed' AND updated_at >= ?) "
    "GROUP BY patient_id, state"
)
_NOT_MOVED = (
    "d.file_id LIKE 'holding:%' AND d.deleted_at IS NULL AND json_valid(d.structured_metadata) "
    "AND json_extract(d.structured_metadata, '$.holding.moved_to_drive') IS NULL"
)
_HOLDING_SQL = (
    "SELECT d.patient_id, COUNT(*) AS n, MIN(d.created_at) AS oldest, "
    "SUM(CASE WHEN json_extract(d.structured_metadata, '$.holding.move_error') IS NOT NULL "
    "THEN 1 ELSE 0 END) AS move_errors, "
    "(SELECT MAX(t.drive_connected_at) FROM trial_accounts t "
    " WHERE t.patient_id = d.patient_id AND t.converted_at IS NULL) AS drive_connected_at "
    f"FROM documents d WHERE {_NOT_MOVED} GROUP BY d.patient_id"
)
_QUARANTINE_SQL = (
    "SELECT patient_id, COUNT(*) AS n, MIN(COALESCE(restored_at, received_at)) AS oldest "
    "FROM inbound_quarantine WHERE state = 'pending' GROUP BY patient_id"
)

_cache: dict = {"at": None, "value": None}
_lock = asyncio.Lock()


def bounds() -> dict[str, int]:
    """Alert bounds in seconds, read from the env at call time."""
    out = {}
    for stage, default in DEFAULT_BOUNDS_S.items():
        raw = (os.environ.get(_BOUND_ENV[stage]) or "").strip()
        try:
            value = int(raw)
        except ValueError:
            value = default
        out[stage] = value if value > 0 else default
    return out


def parse_ts(value) -> datetime | None:
    """ISO-8601 (``Z`` or offset) or ``YYYY-MM-DD HH:MM:SS`` as UTC; None if unreadable."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip().replace(" ", "T", 1)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _age(oldest, now: datetime) -> int | None:
    dt = oldest if isinstance(oldest, datetime) else parse_ts(oldest)
    if dt is None:
        return None
    return max(0, int((now - dt).total_seconds()))


def _prefix(pid) -> str:
    return str(pid or "")[:PID_PREFIX_LEN] or "unknown"


def _stage(count: int = 0, oldest_age_s: int | None = None) -> dict:
    return {"count": count, "oldest_age_s": oldest_age_s}


def _empty_patient() -> dict:
    return {
        "received": _stage(),
        "stored_locally": {
            "holding": _stage(),
            "holding_awaiting_move": _stage(),
            "quarantine_pending": _stage(),
        },
        "drive_inbox": {"count": None, "awaiting_review": 0, "oldest_age_s": None},
        "failed": {"inbound_recent": 0, "holding_move_error": 0},
    }


def _merge(stage: dict, count: int, age: int | None) -> None:
    """Add to a stage (two patients may share a prefix: counts add up, the age is the max)."""
    stage["count"] = (stage["count"] or 0) + count
    if age is not None and (stage["oldest_age_s"] is None or age > stage["oldest_age_s"]):
        stage["oldest_age_s"] = age


async def _rows(db, sql: str, params: tuple = ()) -> list[dict]:
    async with db.db.execute(sql, params) as cursor:
        return [dict(r) for r in await cursor.fetchall()]


def _inbox_from_memory(patients: dict, now: datetime) -> None:
    """The curated probe's counters and inbox snapshot (no DB, no Drive)."""
    from oncofiles.tools import curated

    for pid, stats in curated.probe_stats().items():
        count = stats.get("pending_inbox_count")
        entries = curated.inbox_snapshot(pid)
        if count is None and not entries:
            continue
        inbox = patients.setdefault(_prefix(pid), _empty_patient())["drive_inbox"]
        if count is not None:
            inbox["count"] = (inbox["count"] or 0) + int(count)
        inbox["awaiting_review"] += sum(1 for e in entries if e.get("review"))
        ages = [_age(e.get("modified"), now) for e in entries if not e.get("review")]
        ages = [a for a in ages if a is not None]
        if ages and (inbox["oldest_age_s"] is None or max(ages) > inbox["oldest_age_s"]):
            inbox["oldest_age_s"] = max(ages)


async def build(db, *, now: datetime | None = None) -> dict:
    """The ledger, uncached (see the module docstring)."""
    now = now or datetime.now(UTC)
    patients: dict[str, dict] = {}
    errors: list[str] = []
    cutoff = (now - timedelta(days=FAILED_WINDOW_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def entry(pid) -> dict:
        return patients.setdefault(_prefix(pid), _empty_patient())

    # Sources one after the other: one DB connection, never asyncio.gather.
    try:
        for r in await _rows(db, _INBOUND_SQL, (cutoff,)):
            p, n = entry(r["patient_id"]), int(r["n"] or 0)
            if r["state"] == "failed":
                p["failed"]["inbound_recent"] += n
            else:
                _merge(p["received"], n, _age(r["oldest"], now))
    except Exception as exc:
        errors.append(f"inbound_jobs:{type(exc).__name__}")
    try:
        for r in await _rows(db, _HOLDING_SQL):
            p, n = entry(r["patient_id"]), int(r["n"] or 0)
            local = p["stored_locally"]
            _merge(local["holding"], n, _age(r["oldest"], now))
            p["failed"]["holding_move_error"] += int(r["move_errors"] or 0)
            connected = parse_ts(r["drive_connected_at"])
            if connected is not None:
                oldest = parse_ts(r["oldest"])
                since = max(oldest, connected) if oldest else connected
                _merge(local["holding_awaiting_move"], n, _age(since, now))
    except Exception as exc:
        errors.append(f"holding:{type(exc).__name__}")
    try:
        for r in await _rows(db, _QUARANTINE_SQL):
            local = entry(r["patient_id"])["stored_locally"]
            _merge(local["quarantine_pending"], int(r["n"] or 0), _age(r["oldest"], now))
    except Exception as exc:
        errors.append(f"quarantine:{type(exc).__name__}")
    try:
        _inbox_from_memory(patients, now)
    except Exception as exc:
        errors.append(f"drive_inbox:{type(exc).__name__}")

    limits = bounds()
    alerts = []
    for prefix in sorted(patients):
        p = patients[prefix]
        ages = {
            "received": p["received"]["oldest_age_s"],
            "holding_awaiting_move": p["stored_locally"]["holding_awaiting_move"]["oldest_age_s"],
            "drive_inbox": p["drive_inbox"]["oldest_age_s"],
        }
        for stage, age in ages.items():
            if age is not None and age > limits[stage]:
                alerts.append(
                    {
                        "patient": prefix,
                        "stage": stage,
                        "oldest_age_s": age,
                        "bound_s": limits[stage],
                    }
                )
    return {
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cache_ttl_s": CACHE_TTL_S,
        "bounds_s": limits,
        "failed_window_days": FAILED_WINDOW_DAYS,
        "patients": dict(sorted(patients.items())),
        "alerts": alerts,
        "errors": errors,
        "notes": NOTES,
    }


async def ledger(db) -> dict:
    """The ledger, cached for :data:`CACHE_TTL_S` seconds (one build at a time)."""
    async with _lock:
        at = _cache["at"]
        if at is not None and time.monotonic() - at < CACHE_TTL_S and _cache["value"]:
            return _cache["value"]
        value = await build(db)
        _cache["at"], _cache["value"] = time.monotonic(), value
        return value


def _reset_for_tests() -> None:
    global _lock
    _cache["at"] = _cache["value"] = None
    _lock = asyncio.Lock()

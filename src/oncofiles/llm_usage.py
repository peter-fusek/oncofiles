"""Local-model usage per UTC day, model, caller, lane and patient (#1423).

Cloud AI is off by default, so the old "Cloud AI calls and cost" view
(``prompt_log``) shows nothing; every model call goes through
``curated.llm.chat``. After each call that got an HTTP answer, ``chat`` calls
:func:`record` with the model alias it sent, the caller code, the lane, the
token counts (zero when the answer carried none) and the seconds of the
request (the wait for a lane slot excluded). Counts only, never text.

* **Aggregation** in memory, keyed by (UTC day, model alias, caller code,
  lane, patient). :func:`record` never raises and never changes a request: a
  failure is counted (``record_errors``) and the call goes on.
* **Patient attribution** from the context: :func:`patient_scope` is entered
  by the job layer where the patient is known (curated run, re-OCR / re-read /
  compare, extraction jobs and scorecards, the automatic extraction, the
  holding reader); the chat turn's own scope (``chat.scope.chat_patient_id``)
  counts too. Both are ContextVars, so they follow ``asyncio.create_task`` and
  ``asyncio.to_thread``. Anything else is ``constants.SYSTEM_NO_PATIENT``.
  The re-OCR child process records into its own memory and hands its rows
  back on stdout (:func:`export_rows`); the parent folds them in under ITS
  patient (:func:`merge_rows`).
* **Flush** (:func:`flush`): the lifespan loop ``llm_usage_flush`` (every
  ``FLUSH_INTERVAL_S``) and the lifespan's shutdown upsert the drained
  counters into ``llm_usage_daily`` (patient rows) or
  ``llm_usage_system_daily`` (no patient, or a patient the DB does not know,
  e.g. erased meanwhile), on the event loop, one commit per flush. A failed
  flush puts the counters back.
* **Today** (:func:`today_status`, operator ``/readiness.llm_usage``): calls
  and tokens of the current UTC day since process start, in memory.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime

from oncofiles.constants import SYSTEM_NO_PATIENT
from oncofiles.interval_job import IntervalJob

logger = logging.getLogger(__name__)

JOB_ID = "llm_usage_flush"
FLUSH_INTERVAL_S = 300
# Memory bound between two flushes (days x models x callers x lanes x
# patients is small; this only guards a runaway). Past it a call is counted
# in ``dropped`` and not aggregated.
MAX_KEYS = 20_000
# One answer never claims more than this many tokens (a garbled usage block).
MAX_TOKENS_PER_CALL = 10_000_000

_usage_patient: ContextVar[str | None] = ContextVar("oncofiles_llm_usage_patient", default=None)

# key = (usage_date, model_alias, caller_code, lane, patient_id)
_Key = tuple[str, str, str, str, str]
_lock = threading.Lock()
_counts: dict[_Key, list] = {}
_today: dict = {}
_stats: dict[str, int] = {}


def _reset_stats() -> None:
    _stats.clear()
    _stats.update(
        {"recorded": 0, "record_errors": 0, "dropped": 0, "merged": 0,
         "flushes": 0, "flush_errors": 0, "rows_patient": 0, "rows_system": 0}
    )  # fmt: skip


_reset_stats()


@contextmanager
def patient_scope(patient_id: str | None) -> Iterator[None]:
    """Attribute every local-model call inside to ``patient_id`` (#1423).

    A no-op for an empty value. Enter it where the job layer knows the
    patient; tasks and worker threads started inside inherit it."""
    if not patient_id or not isinstance(patient_id, str):
        yield
        return
    token = _usage_patient.set(patient_id)
    try:
        yield
    finally:
        _usage_patient.reset(token)


def current_patient() -> str:
    """The patient of the current call, else ``SYSTEM_NO_PATIENT``."""
    pid = _usage_patient.get()
    if pid:
        return pid
    try:
        from oncofiles.chat.scope import chat_patient_id

        pid = chat_patient_id()
    except Exception:  # noqa: BLE001 - attribution must never break a call
        pid = None
    return pid or SYSTEM_NO_PATIENT


def _day() -> str:
    return datetime.now(UTC).date().isoformat()


def _tokens(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0
    n = int(value)
    return n if 0 <= n <= MAX_TOKENS_PER_CALL else 0


def _seconds(value) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    v = float(value)
    return v if 0.0 <= v < 86_400.0 else 0.0


def _clean_key(model, caller, lane) -> tuple[str, str, str]:
    """Config / allowlisted codes only: an invalid model id is ``-``, an
    unknown caller ``other``, an unknown lane ``background``."""
    from oncofiles.curated import llm, llm_lanes

    m = model if isinstance(model, str) and llm.model_override_error(model, None) is None else "-"
    c = caller if caller in llm.CALLERS else "other"
    ln = lane if lane in llm_lanes.LANES else llm_lanes.BACKGROUND
    return m, c, ln


def _add(key: _Key, calls: int, prompt: int, completion: int, reasoning: int, seconds: float):
    """Under ``_lock``."""
    row = _counts.get(key)
    if row is None:
        if len(_counts) >= MAX_KEYS:
            _stats["dropped"] += calls
            return
        row = _counts[key] = [0, 0, 0, 0, 0.0]
    row[0] += calls
    row[1] += prompt
    row[2] += completion
    row[3] += reasoning
    row[4] += seconds


def _add_today(day: str, calls: int, prompt: int, completion: int, reasoning: int) -> None:
    """Under ``_lock``."""
    if _today.get("day") != day:
        _today.clear()
        _today.update(
            {"day": day, "calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
             "reasoning_tokens": 0}
        )  # fmt: skip
    _today["calls"] += calls
    _today["prompt_tokens"] += prompt
    _today["completion_tokens"] += completion
    _today["reasoning_tokens"] += reasoning


def record(
    *,
    model,
    caller,
    lane,
    prompt_tokens=None,
    completion_tokens=None,
    reasoning_tokens=None,
    seconds=None,
) -> None:
    """Count one local-model call. Never raises (a failure is only counted)."""
    try:
        m, c, ln = _clean_key(model, caller, lane)
        p, comp, r = _tokens(prompt_tokens), _tokens(completion_tokens), _tokens(reasoning_tokens)
        s = _seconds(seconds)
        day = _day()
        key = (day, m, c, ln, current_patient())
        with _lock:
            _add(key, 1, p, comp, r, s)
            _add_today(day, 1, p, comp, r)
            _stats["recorded"] += 1
    except Exception:  # noqa: BLE001 - usage telemetry never breaks a model call
        _stats["record_errors"] = _stats.get("record_errors", 0) + 1


async def calls_today(db, patient_id: str, callers) -> int:
    """Calls of these caller codes for one patient this UTC day: the flushed
    rows plus what is still in memory."""
    day, codes = _day(), sorted(callers)
    marks = ",".join("?" * len(codes))
    async with db.db.execute(
        "SELECT COALESCE(SUM(call_count), 0) FROM llm_usage_daily "
        f"WHERE patient_id = ? AND usage_date = ? AND caller_code IN ({marks})",
        (patient_id, day, *codes),
    ) as cursor:
        flushed = int((await cursor.fetchone())[0])
    with _lock:
        waiting = sum(
            row[0]
            for (d, _model, caller, _lane, pid), row in _counts.items()
            if d == day and pid == patient_id and caller in codes
        )
    return flushed + waiting


def _rows(snapshot: dict[_Key, list]) -> list[dict]:
    return [
        {
            "usage_date": k[0], "model_alias": k[1], "caller_code": k[2], "lane": k[3],
            "patient_id": k[4], "call_count": v[0], "prompt_tokens": v[1],
            "completion_tokens": v[2], "reasoning_tokens": v[3], "model_seconds": round(v[4], 3),
        }
        for k, v in sorted(snapshot.items())
    ]  # fmt: skip


def drain() -> list[dict]:
    """Take every aggregated row out of memory (the flush, the re-OCR child)."""
    with _lock:
        snapshot = dict(_counts)
        _counts.clear()
    return _rows(snapshot)


def export_rows() -> list[dict]:
    """The re-OCR child's rows for its stdout, without a patient (the parent
    attributes them). Counts and codes only."""
    out = drain()
    for row in out:
        row.pop("patient_id", None)
    return out


def merge_rows(rows) -> int:
    """Fold rows of the re-OCR child into this process, attributed to the
    CURRENT patient (the parent's scope). Invalid entries are skipped; never
    raises. Returns how many rows were taken."""
    taken = 0
    try:
        pid = current_patient()
        for row in rows or ():
            if not isinstance(row, dict):
                continue
            day = row.get("usage_date")
            if not (isinstance(day, str) and len(day) == 10 and day[4] == "-" and day[7] == "-"):
                continue
            m, c, ln = _clean_key(row.get("model_alias"), row.get("caller_code"), row.get("lane"))
            calls = _tokens(row.get("call_count"))
            if calls <= 0:
                continue
            p = _tokens(row.get("prompt_tokens"))
            comp = _tokens(row.get("completion_tokens"))
            r = _tokens(row.get("reasoning_tokens"))
            with _lock:
                _add((day, m, c, ln, pid), calls, p, comp, r, _seconds(row.get("model_seconds")))
                if day == _day():
                    _add_today(day, calls, p, comp, r)
                _stats["merged"] += calls
            taken += 1
    except Exception:  # noqa: BLE001
        _stats["record_errors"] = _stats.get("record_errors", 0) + 1
    return taken


def _restore(rows: list[dict]) -> None:
    with _lock:
        for row in rows:
            key = (row["usage_date"], row["model_alias"], row["caller_code"], row["lane"],
                   row["patient_id"])  # fmt: skip
            _add(key, row["call_count"], row["prompt_tokens"], row["completion_tokens"],
                 row["reasoning_tokens"], row["model_seconds"])  # fmt: skip


async def flush(db) -> dict[str, int]:
    """Upsert the drained counters (event loop only: the single DB connection).

    Rows of a patient the DB does not know go to the system table. A failed
    write puts every drained row back and re-raises (the loop records the
    class; the next flush retries)."""
    rows = drain()
    if not rows:
        return {"rows_patient": 0, "rows_system": 0}
    try:
        n_patient, n_system = await db.flush_llm_usage(rows)
    except Exception:
        _restore(rows)
        _stats["flush_errors"] += 1
        raise
    _stats["flushes"] += 1
    _stats["rows_patient"] += n_patient
    _stats["rows_system"] += n_system
    logger.info("llm usage flush: %d patient rows, %d system rows", n_patient, n_system)
    return {"rows_patient": n_patient, "rows_system": n_system}


def today_status() -> dict:
    """Operator ``/readiness.llm_usage``: today's calls and tokens since
    process start plus the aggregation counters (in memory, counts only)."""
    day = _day()
    with _lock:
        today = dict(_today) if _today.get("day") == day else {}
        pending = len(_counts)
    return {
        "day": day,
        "calls_today": today.get("calls", 0),
        "prompt_tokens_today": today.get("prompt_tokens", 0),
        "completion_tokens_today": today.get("completion_tokens", 0),
        "reasoning_tokens_today": today.get("reasoning_tokens", 0),
        "pending_keys": pending,
        **dict(_stats),
    }


def summarize(c: dict[str, int]) -> dict[str, int]:
    return {"rows_patient": c.get("rows_patient", 0), "rows_system": c.get("rows_system", 0)}


LLM_USAGE_FLUSH = IntervalJob(JOB_ID, FLUSH_INTERVAL_S, summarize=summarize)
JOBS = {JOB_ID: LLM_USAGE_FLUSH}


async def llm_usage_flush_loop(db, *, grace_s: float | None = None) -> None:
    """The lifespan loop: one :func:`flush` every ``FLUSH_INTERVAL_S``."""
    await LLM_USAGE_FLUSH.loop(lambda: flush(db), grace_s=grace_s)


def _reset_for_tests() -> None:
    with _lock:
        _counts.clear()
        _today.clear()
    _reset_stats()
    LLM_USAGE_FLUSH.reset()

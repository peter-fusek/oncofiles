"""Automatic post-filing extraction as a lifespan loop (#1137).

Maintainer decision 2026-12-04: every newly indexed curated document gets the
LLM lab extraction (lab-bearing categories) and the clinical extraction
automatically, written through the SAME write paths as the manual tools
(``tools.curated._lab_job`` → ``curated/lab_store``, ``tools.curated.
_clinical_job`` → ``curated/clinical_store``): a verified pre-store copy
before anything is written, the patient lock, ``verifier.require_dob_for_write``,
one ``activity_log`` row and one ``curated_runs`` row per job, and the
generic verifiers deciding ``machine`` vs ``unverified``. Rule lab facts stay
and win on duplicates (``skipped_rule_exists`` / ``rule_preferred``).
Everything runs on the LOCAL model (``local_only_task``).

**Off by default.** Runtime env, read at call time:

* ``AUTO_EXTRACT_ENABLED`` (``true`` only; default off): nothing runs, nothing
  is read, while it is off.
* ``AUTO_EXTRACT_SINCE`` (ISO date or instant, UTC): only documents whose
  mirror row was first indexed (``documents.created_at``) at or after it.
  Required: unset or unreadable = nothing runs (code ``since_missing``), so
  turning the stage on never sweeps a whole history by accident.
* ``AUTO_EXTRACT_PATIENTS`` (optional comma list of patient slugs): a staged
  rollout; empty = every patient enrolled in automatic processing
  (``curated_settings.nightly_enabled``).
* ``AUTO_EXTRACT_PARALLEL_DOCS`` (default 1, at most 3): documents of one job
  extracted at once, each holding one LM Studio slot (stores stay on the
  event loop in input order, as ``LLM_EXTRACT_PARALLEL_DOCS``). Raising it
  needs the infra review of the slot budget.
* ``AUTO_EXTRACT_DAILY_CALLS`` (default 1500, 0 = off): extraction calls of one
  patient per UTC day, manual jobs included. Over it the patient's documents
  wait for the next day (``deferred_daily_call_budget``; no attempt counted).

Queue (``tools.curated.auto_extract_pass``): every ``INTERVAL_S`` one pass
reads the candidates (``db.auto_extract_candidates``: documents with a stage
not yet done, a failed stage only when due and not out of attempts), orders
the patients NEW USERS FIRST (:func:`plan`: the active onboarding patient,
then other onboarding / recently created patients, then everyone else by
their oldest pending document) and takes at most ``BATCH_DOCS`` documents,
``CHUNK_DOCS`` per patient. A patient is skipped for the pass while any of
its curated work runs (``patient_work_reason``: run, job, restore, lock),
while its inbox has settled work the curated run has not filed yet, or while
no birth date is known. Patients are served one after another; per patient
one lab job then one clinical job. Before each job the stage yields to a
waiting chat (``llm_lanes.yield_to_interactive``); model calls use the
background lane.

State per document and stage is persisted in ``auto_extract_state``
(migration 117): ``done`` / ``skipped`` (raw genotype excluded, no text) /
``failed`` with a code, retried from ``next_attempt_at`` (``BACKOFF_BASE_S``
doubling to ``BACKOFF_MAX_S``) until ``MAX_ATTEMPTS``. A stage that failed only
because the local model was unavailable (transport error, timeout, lane busy,
HTTP 5xx; ``llm_extract_call.model_unavailable``) is ``failed`` /
``model_unavailable`` with the same backoff, but is NOT an attempt, and the
pass stops there. Documents that gave up are counted on the readiness summary
(``gave_up``) and named to the user in the document detail (``values_state``).
The extractor version is recorded; nothing compares it, so a version bump
never re-extracts by itself (a later requeue is an explicit decision).

Telemetry (``AUTO``, ``oncofiles.interval_job``): counts and codes only, on
operator ``/readiness.jobs.auto_extract`` and the admin job list, never
``/health``. Logs: codes, counts, a patient id prefix.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from oncofiles.interval_job import IntervalJob

logger = logging.getLogger(__name__)

JOB_ID = "auto_extract"
INTERVAL_S = 120
BATCH_DOCS = 10  # documents per pass, across patients
CHUNK_DOCS = 3  # documents per job (one patient), so a curated run never waits long
MAX_ATTEMPTS = 5
BACKOFF_BASE_S = 30 * 60
BACKOFF_MAX_S = 24 * 3600
NEW_PATIENT_DAYS = 14  # a patient created this recently is a new user
PARALLEL_DEFAULT = 1
PARALLEL_MAX = 3
DAILY_CALLS_DEFAULT = 1500
# what counts against it (``curated.llm.CALLERS``)
EXTRACT_CALLERS = frozenset({"extract_lab", "extract_lab_code", "extract_clinical"})
STAGES = ("lab", "clinical")  # per patient: the lab job first, then the clinical job

# Stage applicability by document category (``documents.category``).
# Lab: the lab sheets and the report kinds that print lab results; the
# verifier keeps a value quoted in a report unverified (#933). A visit
# transcript (feedback 2026-12-15): values a doctor SAID (a marker, a weight)
# are stored as ``unverified`` facts with ``spoken_transcript`` and the
# transcript as their source, so they can stand next to the printed values;
# they never become machine, and any printed value of the same code and day
# hides them at read time (``_dedupe`` reason ``printed_preferred``, #1495).
LAB_CATEGORIES = frozenset(
    {"labs", "report", "discharge", "discharge_summary", "chemo_sheet", "transcript"}
)
# Clinical: every category except pure lab sheets and non-clinical material.
CLINICAL_SKIP_CATEGORIES = frozenset({"labs", "reference", "advocate", "video"})

_warned: set[str] = set()


@dataclass(frozen=True)
class Settings:
    enabled: bool
    since: str | None  # normalised ``YYYY-MM-DDTHH:MM:SSZ`` (UTC), None = unset / invalid
    patients: tuple[str, ...]  # slugs; empty = every enrolled patient
    parallel_docs: int


def _warn_once(code: str, text: str) -> None:
    if code not in _warned:
        _warned.add(code)
        logger.warning("auto_extract: %s", text)


def parse_since(raw: str | None) -> str | None:
    """An ISO date / instant → ``YYYY-MM-DDTHH:MM:SSZ`` in UTC; None when unreadable."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def daily_call_budget() -> int:
    raw = os.environ.get("AUTO_EXTRACT_DAILY_CALLS", "").strip()
    if not raw:
        return DAILY_CALLS_DEFAULT
    if raw.isdecimal():
        return int(raw)
    _warn_once("daily_calls_invalid", "AUTO_EXTRACT_DAILY_CALLS is not a number: default used")
    return DAILY_CALLS_DEFAULT


def settings() -> Settings:
    """The runtime flags (read at call time; see the module docstring)."""
    enabled = os.environ.get("AUTO_EXTRACT_ENABLED", "").strip().lower() == "true"
    raw_since = os.environ.get("AUTO_EXTRACT_SINCE", "")
    since = parse_since(raw_since)
    if enabled and raw_since.strip() and since is None:
        _warn_once("since_invalid", "AUTO_EXTRACT_SINCE is not an ISO date: nothing runs")
    patients = tuple(
        dict.fromkeys(
            p.strip().lower() for p in os.environ.get("AUTO_EXTRACT_PATIENTS", "").split(",")
        )
    )
    patients = tuple(p for p in patients if p)
    try:
        parallel = int(os.environ.get("AUTO_EXTRACT_PARALLEL_DOCS", "") or PARALLEL_DEFAULT)
    except ValueError:
        _warn_once("parallel_invalid", "AUTO_EXTRACT_PARALLEL_DOCS is not a number: using 1")
        parallel = PARALLEL_DEFAULT
    return Settings(enabled, since, patients, max(1, min(PARALLEL_MAX, parallel)))


def stages_for(category: str | None) -> tuple[str, ...]:
    """The stages a document of ``category`` gets (``lab``, ``clinical``)."""
    cat = category or ""
    out = []
    if cat in LAB_CATEGORIES:
        out.append("lab")
    if cat not in CLINICAL_SKIP_CATEGORIES:
        out.append("clinical")
    return tuple(out)


def next_attempt_at(attempts_before: int, now: datetime) -> str:
    """When a failed stage is tried again (doubling backoff, capped)."""
    delay = min(BACKOFF_BASE_S * 2 ** max(0, attempts_before), BACKOFF_MAX_S)
    return (now + timedelta(seconds=delay)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_recent(created_at: str | None, now: datetime, days: int) -> bool:
    try:
        when = datetime.fromisoformat(str(created_at or "").replace("Z", "+00:00"))
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return now - when <= timedelta(days=days)


def plan(
    rows: list[dict],
    *,
    now: datetime,
    active_onboarding: str | None = None,
    onboarding: frozenset | set = frozenset(),
    batch: int = BATCH_DOCS,
    chunk: int = CHUNK_DOCS,
    new_days: int = NEW_PATIENT_DAYS,
) -> list[tuple[str, list[dict]]]:
    """Order the candidates NEW USERS FIRST and cut them to one pass.

    Patients: the active onboarding patient first, then other onboarding
    patients and patients created within ``new_days``, then everyone else;
    within a group by the oldest pending document id. Per patient its
    documents oldest first, at most ``chunk``; at most ``batch`` in all."""
    by_patient: dict[str, list[dict]] = {}
    for r in sorted(rows, key=lambda r: int(r["document_id"])):
        by_patient.setdefault(r["patient_id"], []).append(r)

    def key(pid: str) -> tuple:
        docs = by_patient[pid]
        new = pid in onboarding or _is_recent(docs[0].get("patient_created_at"), now, new_days)
        tier = 0 if pid == active_onboarding else (1 if new else 2)
        return (tier, int(docs[0]["document_id"]))

    out: list[tuple[str, list[dict]]] = []
    left = max(0, int(batch))
    for pid in sorted(by_patient, key=key):
        if left <= 0:
            break
        take = by_patient[pid][: min(chunk, left)]
        out.append((pid, take))
        left -= len(take)
    return out


# What the dashboard says about the values of one document
# (``/api/doc-detail`` ``values_state``), from its stage rows.
VALUES_STATES = ("none", "pending", "done", "skipped", "gave_up")


def values_state(rows: dict[str, dict] | None) -> str:
    """``rows``: stage → state row (``db.auto_extract_states``). ``gave_up``
    when any stage failed ``MAX_ATTEMPTS`` times, ``pending`` while a failed
    stage will be tried again, ``done`` when a stage stored values, ``skipped``
    when every stage was skipped, ``none`` without a row (not handled by the
    automatic stage)."""
    rows = [r for r in (rows or {}).values() if isinstance(r, dict)]
    if not rows:
        return "none"
    failed = [r for r in rows if r.get("state") == "failed"]
    if any(int(r.get("attempts") or 0) >= MAX_ATTEMPTS for r in failed):
        return "gave_up"
    if failed:
        return "pending"
    if any(r.get("state") == "done" for r in rows):
        return "done"
    return "skipped"


def summarize(c: dict[str, int]) -> dict[str, int]:
    """Named totals of one pass (counts only). ``gave_up*``: live documents
    whose stage gave up after ``MAX_ATTEMPTS`` (all patients, not only this
    pass); ``model_unavailable``: stage outcomes this pass that were a model
    outage (no attempt counted)."""
    return {
        "candidates": c.get("candidates", 0),
        "documents": c.get("documents", 0),
        "done": c.get("lab_done", 0) + c.get("clinical_done", 0),
        "skipped": c.get("lab_skipped", 0) + c.get("clinical_skipped", 0),
        "failed": c.get("lab_failed", 0) + c.get("clinical_failed", 0),
        "deferred": sum(v for k, v in c.items() if k.startswith("deferred_")),
        "model_unavailable": c.get("model_unavailable", 0),
        "gave_up": c.get("gave_up_lab", 0) + c.get("gave_up_clinical", 0),
        "gave_up_lab": c.get("gave_up_lab", 0),
        "gave_up_clinical": c.get("gave_up_clinical", 0),
    }


AUTO = IntervalJob(JOB_ID, INTERVAL_S, summarize=summarize)
JOBS = {JOB_ID: AUTO}


async def auto_extract_iteration(db):
    """One pass (``tools.curated.auto_extract_pass``)."""
    from oncofiles.tools.curated import auto_extract_pass

    return await auto_extract_pass(db)


async def auto_extract_loop(db, *, grace_s: float | None = None):
    await AUTO.loop(lambda: auto_extract_iteration(db), grace_s=grace_s)


def _reset_for_tests() -> None:
    AUTO.reset()
    _warned.clear()

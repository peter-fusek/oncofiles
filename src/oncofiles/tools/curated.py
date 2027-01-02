"""Curated-folder pipeline operations (#562, #573).

One core — ``execute_run`` — shared by three front doors:

* MCP tools ``curated_folder_run`` / ``curated_folder_status`` (claude.ai etc.);
* the admin dashboard API (``/api/admin/curated/*`` in server.py);
* the nightly loop ``curated_nightly_loop`` (server lifespan), which replaces
  the Cowork cleanup jobs — no Claude involved: OCR and classification run on
  the self-hosted local model.

Rules enforced here for every front door:

* one run per patient at a time (``_runs`` + ``_lock``);
* a **real** run requires a clean dry run (status ok) finished in the last
  24 h (``preview_gate``); the nightly loop always runs its own preview first;
* every run is persisted in ``curated_runs`` (in-memory state dies on deploy).

Extraction and classification are cached by content hash, so the real run
after a preview does not OCR the same pages twice on the slow local model.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import hashlib
import json
import logging
import os
import re
import threading
import time
from collections import Counter, OrderedDict
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta

from fastmcp import Context

from oncofiles import llm_usage
from oncofiles.curated.llm_extract_call import DATE_NULL_KEYS
from oncofiles.network_errors import NETWORK_UNAVAILABLE, is_network_unavailable
from oncofiles.secrets_keys import caller_email_hash
from oncofiles.tools._helpers import _caller_email, _get_db, _resolve_patient_id

logger = logging.getLogger(__name__)

# #1415: every "error" value of this module is a closed reason code of
# ``mcp_errors.REASONS`` (the MCP envelope); never a sentence or exception
# text. An exception CLASS name goes into ``error_type`` next to it.
_ERROR_TYPE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")


def _reason_code(value: object, default: str = "internal") -> str:
    """``value`` when it is a reason code (``REASONS``), else ``default``
    (itself a reason code, else ``internal``)."""
    from oncofiles.mcp_errors import REASONS

    if isinstance(value, str) and value in REASONS:
        return value
    return default if default in REASONS else "internal"


def _error_fields(value: object) -> dict:
    """A stored job / document error (a code, an exception class name or an
    older free text) as ``{"error": <code>}`` plus ``error_type`` when the
    value was an exception class name. Never copies free text."""
    out = {"error": _reason_code(value)}
    if out["error"] != value and isinstance(value, str) and _ERROR_TYPE_RE.fullmatch(value):
        out["error_type"] = value
    return out


# patient_id -> kind -> the patient's last FINISHED job record of that kind
# that a newer job replaced (#1311). The job registries keep one record per
# patient, so the automatic stage's clinical job (#1137) used to replace its
# lab job before anyone could ask for ``auto_lab``. In memory only, like the
# registries; dropped by ``forget_patient``.
_job_history: dict[str, dict[str, dict]] = {}


class _JobRegistry(dict):
    """patient_id -> the patient's latest job record (one per patient).

    Replacing a record that is no longer running keeps it in
    ``_job_history`` under its kind, so ``curated_reocr_status(kind=…)`` can
    still answer for it. A record that never left ``running`` (a start that
    was refused and rolled back) is not kept."""

    def __setitem__(self, pid, job) -> None:
        old = self.get(pid)
        if isinstance(old, dict) and old is not job and old.get("state") != "running":
            kind = old.get("kind")
            if isinstance(kind, str) and kind:
                _job_history.setdefault(pid, {})[kind] = old
        super().__setitem__(pid, job)

    def clear(self) -> None:
        super().clear()
        _job_history.clear()


# patient_id -> {"state": "running", "started": ts, "dry_run": bool, "trigger": str}
_runs: dict[str, dict] = {}
# patient_id -> the patient's latest sidecar restore (#806): kind, state, ids,
# pre_store; only a "running" one blocks or counts in run_active()
_restoring: dict[str, dict] = _JobRegistry()
# patient_id -> birth dates (ISO) from the README contract, refreshed by every index
_readme_births: dict[str, set[str]] = {}
_lock = asyncio.Lock()

DEFAULTS = {  # patient_type -> (max_docs, min_text_chars)
    # No age rule for any patient type (#1137, maintainer decision 2026-12-04):
    # the former oncology rule (a date more than 730 days old → review) sent
    # every history import to review. The date checks of classify.validate
    # (printed, not a birth date, not in the future, not before 1900) stay.
    "oncology": (20, 100),
    "general": (8, 200),
}
PREVIEW_MAX_AGE = timedelta(hours=24)

# ── content-hash cache (dry run → real run) ───────────────────────────

_CACHE_MAX = 400
_extract_cache: OrderedDict[str, object] = OrderedDict()
_propose_cache: OrderedDict[str, dict] = OrderedDict()


def _remember(cache: OrderedDict, key: str, value) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > _CACHE_MAX:
        cache.popitem(last=False)


def cached_extract(
    name,
    content,
    mime_type="",
    *,
    min_text_chars=100,
    on_model_pages=None,
    patient_id=None,
    store=None,
):
    """``on_model_pages(n)`` is called after a fresh (not cached) vision
    extraction with the number of pages the local model read (#855 budget).

    #1137: a reading is reused only for the same patient, the same bytes
    (sha256) and the same OCR configuration (``ocr_cache.ocr_key``): from this
    process's memory, else from ``store`` (``ocr_cache.RunCache``: the
    persisted preview reading or the trial's holding reading)."""
    from oncofiles.curated import extract as extract_mod
    from oncofiles.curated import ocr_cache

    sha = hashlib.sha256(content).hexdigest()
    okey = ocr_cache.ocr_key(name, mime_type, min_text_chars)
    key = f"{patient_id or ''}:{sha}:{okey}"
    if content and key in _extract_cache:
        hit = _extract_cache[key]
        if getattr(hit, "orientation", None):  # #882: a cache hit asked the model nothing
            hit = dataclasses.replace(hit, orientation={**hit.orientation, "model_calls": 0})
        if getattr(hit, "retried_pages", None):  # #931: nor did it retry a page
            hit = dataclasses.replace(hit, retried_pages=[])
        if getattr(hit, "turned_calls", 0):  # nor did it read a page turned again
            hit = dataclasses.replace(hit, turned_calls=0)
        if getattr(hit, "script_retry_pages", None):  # nor re-read a page (#1516)
            hit = dataclasses.replace(hit, script_retry_pages=[], script_mixed_before=0,
                                      script_mixed_after=0, script_seconds=0.0)  # fmt: skip
        if getattr(hit, "truncated_pages", None):  # nor was an answer cut in this run (#1589)
            hit = dataclasses.replace(hit, truncated_pages=[])
        ocr_cache.note("hits", store)
        if store is not None:
            store.touch(sha, okey)  # a persisted copy of it has served its purpose too
        return hit
    if content and store is not None:
        found = store.lookup(name, mime_type, sha, okey)
        if found is not None:
            ex, origin = found
            ocr_cache.note("reused_holding" if origin == "holding" else "hits", store)
            _remember(_extract_cache, key, ex)
            return ex
    ex = extract_mod.extract(name, content, mime_type, min_text_chars=min_text_chars)
    if ex.method == "vision" and ex.ok:
        ocr_cache.note("misses", store)
    if on_model_pages is not None and ex.method == "vision" and ex.pages:
        # #1516: a page read again for a mixed-script word is one more model page
        on_model_pages(ex.pages + len(getattr(ex, "script_retry_pages", None) or []))
    if content and ex.ok:  # never cache failures (the model may be back next time)
        _remember(_extract_cache, key, ex)
        if store is not None:
            store.record(sha, okey, ex)
    return ex


def propose_cache_key(contract, text) -> str:
    """The proposal depends on the whole README the model reads (vocabulary, folder
    table, rules), not only on its version: a README edit or a vocabulary block the
    run itself added (#854, the runner then classifies with the re-parsed contract)
    must miss, and so must a change of the classify prompt. Under the default
    ``CURATED_CLASSIFY_PROMPT=v1`` the key is the pre-#926 one byte for byte
    (``classify.cache_version()`` = ``PROMPT_VERSION``); v2 adds its own prompt
    hash and the sampling mode."""
    from oncofiles.curated import classify

    readme_sha = hashlib.sha256(contract.readme_text.encode("utf-8")).hexdigest()
    return hashlib.sha256(
        f"{classify.cache_version()}\n{contract.version}\n{contract.patient_token}\n"
        f"{readme_sha}\n{text}".encode()
    ).hexdigest()


def cached_propose(contract, text):
    from oncofiles.curated import classify

    key = propose_cache_key(contract, text)
    if key in _propose_cache:
        return dict(_propose_cache[key])
    raw = classify.propose(contract, text)
    _remember(_propose_cache, key, dict(raw))
    return raw


# ── shutdown drain ────────────────────────────────────────────────────

_stopping = threading.Event()


def request_stop() -> None:
    """Server shutdown: running runs finish the current document and log cleanly."""
    _stopping.set()


# background jobs that write nothing: a deploy may cut them
_NO_WRITE_KINDS = frozenset(
    {
        "llm_shadow",
        "clinical_preview",
        "extraction_scorecard",
        "lab_preview",
        "reocr_compare",
        "classify_scorecard",
        "chat_scorecard",
        "exercise_preview",  # #1353: tools.exercise_extract, a dry run
        "admin_preview",  # #1674: tools.admin_extract, a dry run
    }  # fmt: skip
)


# ── job kinds (#1311): the ONE list of what the registries can hold ─────

# ``_runs`` records carry no kind; ``jobs_active`` reports them as this one.
CURATED_RUN_KIND = "curated_run"
# the kinds built at run time: ``f"{family}_retract"`` (``_retract``) and
# ``f"auto_{stage}"`` (``_auto_job``; equal to ``auto_extract_loop.STAGES``,
# lock test)
RETRACT_FAMILIES = ("clinical", "lab")
AUTO_STAGES = ("lab", "clinical")
# every kind a ``_reocr_jobs`` record can carry
REOCR_JOB_KINDS = frozenset(
    {
        "reocr",
        "reread",
        "reocr_compare",
        "llm_shadow",
        "clinical_preview",
        "clinical_extract",
        "lab_preview",
        "lab_extract",
        "extraction_scorecard",
        "classify_scorecard",
        "chat_scorecard",
        "video_audio",
        "exercise_preview",
        "exercise_extract",
        "admin_preview",
        "admin_extract",  # #1674: writes suggestions only
        *(f"{family}_retract" for family in RETRACT_FAMILIES),
        *(f"auto_{stage}" for stage in AUTO_STAGES),
    }
)
# every kind a ``_restoring`` record can carry
RESTORING_KINDS = frozenset(
    {"restore", "promote", "confirm_review", "confirm_inbox_review", "fact_review_journal"}
)
# what ``curated_reocr_status(kind=…)`` (and so ``ops --status``) accepts
STATUS_KINDS = REOCR_JOB_KINDS | RESTORING_KINDS | {CURATED_RUN_KIND}


def run_active() -> bool:
    """True while any curated run or re-OCR executes (on /health, CI deploys wait).

    An LLM-extract shadow job (#714), a clinical extraction preview (#726) or
    an extraction scorecard (#773) writes no facts, so a deploy may cut it
    (the scorecard's own summary row is then marked interrupted)."""
    return (
        any(r.get("state") == "running" for r in _runs.values())
        or any(
            j.get("state") == "running" and j.get("kind") not in _NO_WRITE_KINDS
            for j in _reocr_jobs.values()
        )
        # a sidecar restore (#806) writes Drive and re-indexes; a DRY restore
        # or promote only reads (a deploy may cut it, CI never waits for it)
        or any(_restoring_writes(j) for j in _restoring.values())
    )


def _restoring_writes(job: dict) -> bool:
    """A running ``_restoring`` entry that may write: every kind but a dry
    restore / promote, which only reads Drive (2026-12-18: hours of promote
    dry runs held /health curated_run_active after a deploy). The patient's
    own slot and lock still keep a dry call from overlapping a real write."""
    return job.get("state") == "running" and not job.get("dry_run")


JOB_ACTIVE_KEYS = ("kind", "started_at", "writes", "docs")


def _job_docs(job: dict) -> int | None:
    """How many documents a running job covers, when its record says so cheaply."""
    for key in ("documents", "document_ids"):
        value = job.get(key)
        if isinstance(value, list | tuple):
            return len(value)
    if job.get("document_id") is not None:
        return 1
    return None


def jobs_active() -> dict:
    """The running background work of this module, for operator /readiness (#1134).

    Kinds, start times and counts only: never a patient id, slug, document id
    or filename. In memory, no DB or Drive call, no side effect (the registries
    are only read, through snapshots). ``writes`` is False for a dry kind
    (``_NO_WRITE_KINDS``: a deploy may cut it, CI never waits for it) and True
    for everything :func:`run_active` counts, so ``write_capable_count > 0``
    exactly when ``run_active()`` is true."""
    jobs: list[dict] = []
    for run in list(_runs.values()):
        if run.get("state") != "running":
            continue
        started = run.get("started")
        jobs.append(
            {
                "kind": "curated_run",
                "started_at": (
                    datetime.fromtimestamp(started, UTC).isoformat()
                    if isinstance(started, int | float)
                    else None
                ),
                "writes": True,
                "docs": None,
            }
        )
    for registry, dry_kinds in ((_reocr_jobs, _NO_WRITE_KINDS), (_restoring, frozenset())):
        for job in list(registry.values()):
            if job.get("state") != "running":
                continue
            kind = str(job.get("kind") or "unknown")
            started = job.get("started_at")
            jobs.append(
                {
                    "kind": kind,
                    "started_at": started if isinstance(started, str) else None,
                    "writes": kind not in dry_kinds
                    and (registry is not _restoring or _restoring_writes(job)),
                    "docs": _job_docs(job),
                }
            )
    jobs.sort(key=lambda j: (j["started_at"] or "", j["kind"]))
    return {
        "count": len(jobs),
        "write_capable_count": sum(1 for j in jobs if j["writes"]),
        "jobs": jobs,
    }


def _confirm_blocked(pid: str) -> bool:
    """Does write-capable work for THIS patient block a caregiver's "Confirm
    as is" (#919)? A curated run, a restore/confirm slot, a held patient lock
    or a job that can write. A dry job (``_NO_WRITE_KINDS``: scorecards,
    previews, a re-OCR compare) writes nothing and never takes the lock, so it
    does not block one sidecar line (a classification scorecard runs for
    hours)."""
    if (_runs.get(pid) or {}).get("state") == "running":
        return True
    if (_restoring.get(pid) or {}).get("state") == "running":
        return True
    job = _reocr_jobs.get(pid) or {}
    if job.get("state") == "running" and job.get("kind") not in _NO_WRITE_KINDS:
        return True
    return patient_lock(pid).locked()


def run_block_reason(pid: str) -> str | None:
    """Why a new run for THIS patient must wait, or None (#665 starvation fix).

    Only the same patient's write-capable work blocks a run: a curated run, a
    re-OCR or re-read job (both hold ``patient_lock``), or an index holding the
    lock. Another patient's job never does, and neither does an LLM shadow job
    (#714: it writes nothing and never takes the lock). A probe is never
    blocked by any of these — it is a read-only Drive listing.
    """
    if (_runs.get(pid) or {}).get("state") == "running":
        return "run_in_progress"
    job = _reocr_jobs.get(pid) or {}
    # neither does a re-OCR compare (#883): it writes nothing, never takes the lock
    if job.get("state") == "running" and job.get("kind") not in ("llm_shadow", "reocr_compare"):
        return f"{job.get('kind') or 'reocr'}_in_progress"
    if patient_lock(pid).locked():
        return "patient_lock_held"
    return None


def patient_work_reason(pid: str, *, lock_held_by_caller: bool = False) -> str | None:
    """Why a Drive disconnect or an erasure of THIS patient must wait (#856).

    Stricter than :func:`run_block_reason`: ANY curated work of the patient
    counts, a dry job included (it holds the patient's Drive token and an LM
    Studio slot), and so does a restore / confirm slot. Another patient's work
    never does. Codes only. ``lock_held_by_caller``: the re-check made while
    the caller itself holds ``patient_lock(pid)`` (the lock is then not a reason).
    """
    if (_runs.get(pid) or {}).get("state") == "running":
        return "run_in_progress"
    if (_restoring.get(pid) or {}).get("state") == "running":
        return "restore_in_progress"
    job = _reocr_jobs.get(pid) or {}
    if job.get("state") == "running":
        return f"{job.get('kind') or 'reocr'}_in_progress"
    if not lock_held_by_caller and patient_lock(pid).locked():
        return "patient_lock_held"
    return None


def forget_patient(pid: str) -> None:
    """Drop the in-memory curated state of ONE patient (#856).

    After a Drive disconnect or an erasure: the inbox snapshot (file names
    shown on the dashboard), probe counters, watch / onboarding state and the
    last run summaries. Never touches running work (callers refuse while
    :func:`patient_work_reason` is set) nor the patient lock object.
    """
    for registry in (
        _inbox_snapshots,
        _probe_stats,
        _watch,
        _empty_streak,
        _onboarding,
        _readme_births,
        _text_reviews,
        _backfill_failures,
        _inflight_pages,
        _job_history,
    ):
        registry.pop(pid, None)
    for registry in (_runs, _restoring, _reocr_jobs):
        if (registry.get(pid) or {}).get("state") != "running":
            registry.pop(pid, None)


# ── text sources awaiting review (no sidecar to mark them) ─────────────

_text_reviews: dict[str, set] = {}
TEXT_REVIEW_SEED_RUNS = 30


def _remember_text_reviews(pid: str, report: dict | None) -> None:
    from oncofiles.curated.contract import family_digest
    from oncofiles.curated.runner import (
        date_hold,
        family_hold,
        folder_hold_types,
        text_review_key,
    )

    for d in (report or {}).get("documents", []):
        ts = d.get("text_source")
        if d.get("result") == "review_needed" and ts:
            # a hold only for naming another person keys on the family line it
            # was judged against; a report written before the line existed had none
            held_family = (
                str(d.get("family_digest") or family_digest(frozenset()))
                if family_hold(d.get("reasons"))
                else None
            )
            key = text_review_key(
                ts.get("id"),
                ts.get("modified"),
                d.get("source"),
                needs_folders=folder_hold_types(d.get("reasons")),
                family_digest_held=held_family,
                # a report written before the date rule versions had none: version 1
                date_rule_held=(d.get("date_rule") or 1) if date_hold(d.get("reasons")) else None,
            )
            _text_reviews.setdefault(pid, set()).add(key)


async def reviewed_text_sources(db, pid: str) -> frozenset:
    """``runner.text_review_key`` (id, modified, name) of text sources earlier
    runs sent to review; seeded from the DB once per process, so a restart
    does not re-classify them. A renamed or changed file is new work, and so
    is one held only for a missing README §2 folder once the README has it
    (#1331, ``runner.text_review_parked``)."""
    if pid not in _text_reviews:
        _text_reviews[pid] = set()
        for row in await db.list_curated_runs(patient_id=pid, limit=TEXT_REVIEW_SEED_RUNS):
            if row.get("dry_run"):
                continue
            full = await db.get_curated_run(row["id"], patient_id=pid)
            _remember_text_reviews(pid, (full or {}).get("report"))
    return frozenset(_text_reviews[pid])


# ── filed documents whose sidecar backfill got bad model answers ──────

# patient_id -> {drive file id: {"attempts": n, "code": reason}}. A filed
# document without a sidecar has no place on Drive for a counter, so the run
# reports carry it (``RunReport.documents``, stage backfill) and this map is
# their merge, seeded from the DB once per process like ``_text_reviews``.
_backfill_failures: dict[str, dict[str, dict]] = {}


def _remember_backfill_failures(pid: str, report: dict | None) -> None:
    from oncofiles.curated.runner import backfill_attempts_from

    seen = _backfill_failures.setdefault(pid, {})
    for file_id, entry in backfill_attempts_from(report).items():
        if entry["attempts"] >= seen.get(file_id, {}).get("attempts", 0):
            seen[file_id] = entry


async def backfill_failures(db, pid: str) -> dict[str, dict]:
    """Backfill model answer failures of earlier real runs (attempt counters)."""
    if pid not in _backfill_failures:
        _backfill_failures[pid] = {}
        for row in await db.list_curated_runs(patient_id=pid, limit=TEXT_REVIEW_SEED_RUNS):
            if row.get("dry_run"):
                continue
            full = await db.get_curated_run(row["id"], patient_id=pid)
            _remember_backfill_failures(pid, (full or {}).get("report"))
    return {k: dict(v) for k, v in _backfill_failures[pid].items()}


def _backfill_given_up(failures: dict[str, dict]) -> frozenset:
    from oncofiles.curated.runner import MAX_TECHNICAL_ATTEMPTS

    return frozenset(k for k, v in failures.items() if v["attempts"] >= MAX_TECHNICAL_ATTEMPTS)


# ── gates ─────────────────────────────────────────────────────────────


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


async def preview_gate(db, pid: str, *, now: datetime | None = None) -> str | None:
    """None when a real run is allowed, else the reason it is not."""
    last = await db.get_last_curated_run(patient_id=pid, dry_run=True)
    if last is None:
        return "no preview (dry run) yet — run a preview first"
    if last.get("status") != "ok":
        return f"the last preview ended '{last.get('status')}' — fix it and preview again"
    finished = _parse_ts(last.get("finished_at"))
    if finished is None or (now or datetime.now(UTC)) - finished > PREVIEW_MAX_AGE:
        return "the last clean preview is older than 24 h — preview again"
    return None


# ── capacity (#855): daily model-page budget per patient ──────────────

# patient_id -> pages the model OCR'd in the run executing now (not yet in the
# DB). Written from the run's worker thread, so behind a lock.
_inflight_pages: dict[str, int] = {}
_pages_lock = threading.Lock()
HOLD_PAGE_BUDGET = "daily_page_budget"
HOLD_NEW_RECORDS = "new_records_page_budget"

# A record somebody created this recently shares one daily page budget with all
# other new ones, so many new accounts at once never take the shared model from
# the people who already use it. An older record is never held by it.
NEW_RECORD_DAYS = 30
_new_records_pages: dict[str, int] = {}  # UTC day -> pages last seen (operator view)


def scheduling_settings() -> tuple[int, int]:
    """(daily page budget per patient, onboarding threshold) from runtime env.

    ``CURATED_DAILY_PAGE_BUDGET`` (default 300, 0 = off): pages the local model
    may OCR for one patient per UTC day, previews included, cache hits not.
    ``CURATED_ONBOARDING_MIN_PENDING`` (default 10): a patient whose first
    import is unfinished counts as onboarding once this many items are pending.
    """
    budget = max(0, int(os.environ.get("CURATED_DAILY_PAGE_BUDGET", "300")))
    min_pending = max(1, int(os.environ.get("CURATED_ONBOARDING_MIN_PENDING", "10")))
    return budget, min_pending


def new_records_budget() -> int:
    """``CURATED_NEW_RECORDS_DAILY_PAGES`` (runtime env, default 900, 0 = off):
    pages of all new records together per UTC day."""
    return max(0, int(os.environ.get("CURATED_NEW_RECORDS_DAILY_PAGES", "900")))


def _utc_day_start(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).strftime("%Y-%m-%dT00:00:00Z")


# All records one account created may together use this many times the daily
# budget of one record, so more records never mean more of the shared model.
ACCOUNT_BUDGET_RECORDS = 2


async def _with_account_share(db, pid: str, used) -> int:
    """What counts against one record's daily budget: its own use, or its share
    of what all records of the same account used, whichever is more.
    ``used(pid)`` gives one record's use."""
    own = await used(pid)
    others = await db.records_of_same_account(patient_id=pid)
    if not others:
        return own
    account = own + sum([await used(other) for other in others])
    return max(own, account // ACCOUNT_BUDGET_RECORDS)


async def pages_used_today(db, pid: str, *, now: datetime | None = None) -> int:
    """Pages that count against this patient's budget of the UTC day: the model
    pages of its runs (persisted rows, so restarts keep the count) plus the run
    executing now, or the account's share (``_with_account_share``)."""
    since = _utc_day_start(now)

    async def used(one: str) -> int:
        done = await db.curated_model_pages_since(patient_id=one, since=since)
        with _pages_lock:
            return done + _inflight_pages.get(one, 0)

    return await _with_account_share(db, pid, used)


async def new_records_pages_today(db, pid: str, *, now: datetime | None = None) -> int | None:
    """Model pages of the UTC day of all new records together, or None when this
    record is not new (or the shared budget is off)."""
    budget = new_records_budget()
    if budget <= 0:
        return None
    now = now or datetime.now(UTC)
    new = await db.records_created_since(
        (now - timedelta(days=NEW_RECORD_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    if pid not in new:
        return None
    since = _utc_day_start(now)
    used = sum([await db.curated_model_pages_since(patient_id=one, since=since) for one in new])
    with _pages_lock:
        used += sum(_inflight_pages.get(one, 0) for one in new)
    day = since[:10]
    if used >= budget > _new_records_pages.get(day, 0):  # once a day
        logger.warning("curated: daily page budget of the new records is used up (%d)", budget)
    _new_records_pages.clear()
    _new_records_pages[day] = used
    return used


def _budget_gate(pid: str, pages_base: int, new_base: int | None = None):
    """Per-document check inside a run: stop starting new OCR once the day's
    budget is used (the document in progress finishes; the rest stays).
    ``new_base``: what all new records used so far, None for an older record."""
    budget, _ = scheduling_settings()
    shared = new_records_budget() if new_base is not None else 0
    if budget <= 0 and shared <= 0:
        return None

    def gate() -> str | None:
        with _pages_lock:
            running = _inflight_pages.get(pid, 0)
        if budget > 0 and pages_base + running >= budget:
            return HOLD_PAGE_BUDGET
        if shared > 0 and new_base + running >= shared:
            return HOLD_NEW_RECORDS
        return None

    return gate


# ── core ──────────────────────────────────────────────────────────────


def _network_unavailable_error() -> dict:
    """#979: Google could not be reached (WAN/DNS outage). Transient: the
    connection is fine, so the wording never says "not connected"."""
    return {
        "error": "network_unavailable",
        "code": NETWORK_UNAVAILABLE,
        "deferred": True,
    }


def _is_network_deferred(report: dict) -> bool:
    return report.get("code") == NETWORK_UNAVAILABLE


async def _prepare(db, pid: str, *, dry_run: bool, max_docs: int | None, max_actions: int):
    """Validate and build what a run needs. Returns (error_dict | None, ctx)."""
    from oncofiles.curated import llm
    from oncofiles.curated.runner import RunOptions
    from oncofiles.curated_folder import curated_reason
    from oncofiles.patient_context import get_context
    from oncofiles.server import _create_patient_clients

    if not llm.configured():
        return {"error": "local_model_not_configured"}, None
    if llm.base_url_refusal():  # #925: say so before a run row exists
        return {"error": "local_model_not_configured", "base_url_refused": True}, None
    if not dry_run and await preview_gate(db, pid):
        return {"error": "preview_required"}, None
    from oncofiles.curated_folder import detection_error
    from oncofiles.server import patient_client_unavailable_reason

    clients = await _create_patient_clients(db, pid)
    if not clients or clients[0] is None:
        if patient_client_unavailable_reason(pid) == NETWORK_UNAVAILABLE:
            return _network_unavailable_error(), None  # #979: transient, not a disconnect
        return {"error": "drive_not_connected"}, None
    gdrive, folder_id = clients[0], clients[3]
    reason = await asyncio.to_thread(curated_reason, gdrive, folder_id, use_cache=False)
    if reason != "is a curated folder" and detection_error(folder_id) == NETWORK_UNAVAILABLE:
        return _network_unavailable_error(), None
    if reason != "is a curated folder":
        return {"error": "not_curated"}, None

    patient_type = (get_context(pid) or {}).get("patient_type", "oncology")
    default_docs, min_chars = DEFAULTS.get(patient_type, DEFAULTS["oncology"])
    from oncofiles import config

    # #855: the cap and the page budget are checked before every OCR, for every
    # trigger (loop, nightly, MCP, admin). count_documents is a COUNT (no LIMIT).
    pages_base = await pages_used_today(db, pid)
    opts = RunOptions(
        dry_run=dry_run,
        max_docs=max_docs or default_docs,
        max_actions=max(1, max_actions),
        min_text_chars=min_chars,
        should_stop=_stopping.is_set,
        reviewed_text=await reviewed_text_sources(db, pid),
        backfill_attempts=await backfill_failures(db, pid),
        doc_cap=max(0, config.MAX_DOCUMENTS_PER_PATIENT),
        docs_existing=await db.count_documents(patient_id=pid),
        ocr_gate=_budget_gate(pid, pages_base, await new_records_pages_today(db, pid)),
        # #919 item 4: filed documents held in review with no recognised reason
        stale_review_ids=await db.curated_stale_review_ids(patient_id=pid),
    )
    return None, (gdrive, folder_id, opts)


# One writer per patient (#612): a curated run, the read-model index and the
# data backfill (#619) never overlap for the same patient, so the index never
# reads a half-moved pair and facts don't churn in the audit trail.
# INVARIANT: in-process lock — valid only while Oncofiles runs as ONE process
# in ONE container (true today). Before adding workers or replicas, move this
# to the DB (a per-patient lock row with a lease), or two writers return.
_patient_locks: dict[str, asyncio.Lock] = {}


def patient_lock(pid: str) -> asyncio.Lock:
    lock = _patient_locks.get(pid)
    if lock is None:
        lock = _patient_locks[pid] = asyncio.Lock()
    return lock


async def _execute(db, pid: str, gdrive, folder_id: str, opts, *, trigger: str) -> dict:
    async with patient_lock(pid):
        return await _execute_locked(db, pid, gdrive, folder_id, opts, trigger=trigger)


async def _execute_locked(db, pid: str, gdrive, folder_id: str, opts, *, trigger: str) -> dict:
    """Run to completion and persist. Never raises; returns the report dict.

    The whole run is a local-only zone (#925): OCR and classification use the
    local model, and any cloud path inside (``enhance._get_client``, the Files
    API) raises ``CloudForbiddenError`` — also in the ``asyncio.to_thread``
    worker, which inherits the ContextVar. Covers every trigger: the MCP and
    dashboard runs, continuous mode and the nightly sweep."""
    from oncofiles.cloud_guard import local_only

    with local_only("curated run"), llm_usage.patient_scope(pid):  # #1423 attribution
        return await _execute_locked_zone(db, pid, gdrive, folder_id, opts, trigger=trigger)


async def _execute_locked_zone(db, pid: str, gdrive, folder_id: str, opts, *, trigger: str) -> dict:
    """Body of ``_execute_locked``; always called inside ``local_only``."""
    from oncofiles.curated.drive_ops import DriveOps
    from oncofiles.curated.runner import run_curated

    def _count(n: int) -> None:
        with _pages_lock:
            _inflight_pages[pid] = _inflight_pages.get(pid, 0) + n

    from oncofiles.curated import ocr_cache

    store = await ocr_cache.load(db, pid)  # #1137: survives a restart

    def _blocking():
        extract = functools.partial(
            cached_extract, on_model_pages=_count, patient_id=pid, store=store
        )
        # on_model_pages: the keyframes of an inbox video count like OCR pages
        kwargs = {"extract_fn": extract, "propose_fn": cached_propose, "on_model_pages": _count}
        # Own HTTP connection: the shared patient client is used concurrently by
        # dashboard/API threads, and httplib2 is not thread-safe (2026-11-08 abort).
        own = gdrive.dedicated_copy()
        try:
            if opts.dry_run:  # a dry run never needs the write bypass
                return run_curated(DriveOps(own), folder_id, opts, **kwargs)
            with own.contract_writes():  # thread-scoped: other tools stay blocked
                return run_curated(DriveOps(own), folder_id, opts, **kwargs)
        finally:
            own.close()

    row_id = await db.insert_curated_run(patient_id=pid, dry_run=opts.dry_run, trigger=trigger)
    sync_id = None if opts.dry_run else await db.insert_sync_history("curated", patient_id=pid)
    t0 = time.monotonic()
    with _pages_lock:
        _inflight_pages[pid] = 0
    try:
        report = (await asyncio.to_thread(_blocking)).to_dict()
    except Exception as exc:  # runner catches everything; this is belt and braces
        logger.exception("curated run crashed for %s", pid)
        report = {"status": "aborted", "message": f"crashed ({type(exc).__name__})"}
    with _pages_lock:
        report["model_pages"] = _inflight_pages.get(pid, 0)
    report["ocr_cache"] = dict(store.counts)  # #1137, counts only
    await ocr_cache.save(db, store, real_run=not opts.dry_run, ok=report.get("status") == "ok")
    if not opts.dry_run:
        _remember_text_reviews(pid, report)
        _remember_backfill_failures(pid, report)
        _note_run_outcome(pid, report)
    status, message = report.get("status", "aborted"), report.get("message", "")
    await db.finish_curated_run(
        row_id, patient_id=pid, status=status, message=message, report=report
    )
    with _pages_lock:  # now counted by the persisted row (pages_used_today)
        _inflight_pages[pid] = 0
    if sync_id is not None:
        filed = sum(1 for d in report.get("documents", []) if d.get("result") == "filed")
        await db.complete_sync_history(
            sync_id,
            status="completed" if status == "ok" else "failed",
            duration_s=round(time.monotonic() - t0, 1),
            to_organized=filed,
            to_renamed=filed,
            error_message=None if status == "ok" else (message or "")[:500],
        )
    report["_row_id"] = row_id
    return report


async def _index_after(db, pid: str, opts, report: dict | None) -> None:
    """Refresh the read model after a successful real run (#603).

    Called once the run is no longer "active": a deploy may interrupt the
    index at no cost (it is a read-only copy, rebuilt at the next start).
    """
    if report and not opts.dry_run and report.get("status") == "ok":
        await _index_quietly(db, pid)


async def execute_run(
    db,
    pid: str,
    *,
    dry_run: bool,
    trigger: str,
    max_docs: int | None = None,
    max_actions: int = 40,
    skip_if_busy: bool = False,
) -> dict:
    """Run in the foreground (nightly loop). Returns the report or {"error": …}.

    ``skip_if_busy`` (the background loop): return ``{"blocked": reason}`` at
    once instead of waiting on ``patient_lock`` behind a re-OCR or re-read job,
    which can hold it for hours and would stall the loop for every patient."""
    async with _lock:
        if (_runs.get(pid) or {}).get("state") == "running":
            return {"error": "busy", "busy_reason": "run_in_progress"}
        if skip_if_busy and (reason := run_block_reason(pid)):
            return {"error": "busy", "busy_reason": reason, "blocked": reason}
        err, ctx = await _prepare(
            db, pid, dry_run=dry_run, max_docs=max_docs, max_actions=max_actions
        )
        if err:
            return err
        _runs[pid] = {
            "state": "running",
            "started": time.time(),
            "dry_run": dry_run,
            "trigger": trigger,
        }
    report = None
    try:
        report = await _execute(db, pid, *ctx, trigger=trigger)
        return report
    finally:
        _runs.pop(pid, None)
        if skip_if_busy and patient_lock(pid).locked():
            # A job took the lock right after the run: never stall the loop
            # behind it; the next real run (or start) refreshes the index.
            logger.info("curated %s: index after run skipped (patient_lock_held)", pid)
        else:
            await _index_after(db, pid, ctx[2], report)


async def start_run(
    db, pid: str, *, dry_run: bool, trigger: str, max_docs: int | None = None, max_actions: int = 40
) -> dict:
    """Start in the background (MCP, dashboard). Returns at once."""
    async with _lock:
        if (_runs.get(pid) or {}).get("state") == "running":
            return {"error": "busy", "busy_reason": "run_in_progress"}
        err, ctx = await _prepare(
            db, pid, dry_run=dry_run, max_docs=max_docs, max_actions=max_actions
        )
        if err:
            return err
        _runs[pid] = {
            "state": "running",
            "started": time.time(),
            "dry_run": dry_run,
            "trigger": trigger,
        }

    async def _task():
        report = None
        try:
            report = await _execute(db, pid, *ctx, trigger=trigger)
        finally:
            _runs.pop(pid, None)
            await _index_after(db, pid, ctx[2], report)

    asyncio.get_running_loop().create_task(_task())
    return {"status": "started", "dry_run": dry_run, "max_docs": ctx[2].max_docs}


async def run_status(db, pid: str) -> dict:
    """Running state, else the last finished run (with its full report).

    #606: the report's numbers are a snapshot of that run, so a finished run
    carries ``as_of`` (when it ended), and ``live`` holds what the continuous
    probe last saw for THIS patient (see ``live_probe``).
    """
    live = live_probe(pid)
    extra = {"live": live} if live else {}
    journal = await fact_review_journal_status(db, pid)
    if journal is not None:
        extra["fact_review_journal"] = journal
    running = _runs.get(pid)
    if running:
        return {
            "state": "running",
            **{k: v for k, v in running.items() if k != "state"},
            **extra,
        }
    last = await db.get_last_curated_run(patient_id=pid)
    if last is None:
        return {"state": "none", **extra}
    return {
        "state": "done",
        "as_of": last.get("finished_at") or last.get("started_at"),
        "as_of_note": AS_OF_NOTE,
        "run": last,
        **extra,
    }


AS_OF_NOTE = (
    "The numbers in `run` describe the folder at `as_of` (the end of that run), "
    "not now. Current state: `live`, when present."
)


FACT_REVIEW_JOURNAL_NOTE = (
    "Fact reviews (verify / unverify / correct) waiting to be written into the "
    "Drive sidecars (`pending`), written (`written`) and given up (`failed`)."
)


async def fact_review_journal_status(db, pid: str) -> dict | None:
    """#1073 G2: this patient's fact review journal queue, counts only. None
    when the patient never had a review (nothing to show) or the read failed
    (logged by exception class; the status answer never breaks on it)."""
    try:
        counts = await db.fact_review_outbox_counts(patient_id=pid)
    except Exception as exc:  # noqa: BLE001 - status must still answer
        logger.warning("curated status: fact review counts unavailable (%s)",
                       type(exc).__name__)  # fmt: skip
        return None
    if not counts:
        return None
    return {
        "pending": counts.get("pending", 0),
        "written": counts.get("written", 0),
        "failed": counts.get("failed", 0),
        "note": FACT_REVIEW_JOURNAL_NOTE,
    }


def live_probe(pid: str) -> dict | None:
    """What the continuous probe last saw for ONE patient (#606), or None when
    this process has not probed the patient yet. In-memory only: no Drive call,
    no DB call, and never another patient's counters."""
    st = _probe_stats.get(pid)
    if st is None or st.last_probe_at is None or st.pending_inbox_count is None:
        return None
    return {
        "as_of": st.last_probe_at,
        "pending_inbox_count": st.pending_inbox_count,
        "note": "Inbox files the next automatic run would process, as seen by the last probe.",
    }


# ── nightly loop (replaces the Cowork jobs) ───────────────────────────


def nightly_settings() -> tuple[bool, int | None, int]:
    """(enabled, local hour Europe/Bratislava, max real runs per sequence) from env.

    ``CURATED_NIGHTLY_HOUR=every`` (or ``hourly`` / ``*``) returns hour ``None``:
    a sequence starts every hour instead of once per night.
    """
    enabled = os.environ.get("CURATED_NIGHTLY_ENABLED", "false").lower() in ("1", "true", "yes")
    raw = os.environ.get("CURATED_NIGHTLY_HOUR", "1").strip().lower()
    hour = None if raw in ("every", "hourly", "*") else int(raw)
    max_runs = int(os.environ.get("CURATED_NIGHTLY_MAX_RUNS", "5"))
    return enabled, hour, max_runs


async def nightly_for_patient(
    db,
    pid: str,
    *,
    max_real_runs: int,
    reuse_preview: bool = False,
    trigger: str = "nightly",
    max_docs: int | None = None,
    skip_if_busy: bool = False,
) -> list[dict]:
    """Preview first; if clean, real runs until the inbox is done or a run is not clean.

    ``reuse_preview`` (hourly mode) skips the preview while the last clean one is
    still inside the 24 h gate — the real runs keep their own preflight gates.
    """
    reports: list[dict] = []
    if not (reuse_preview and await preview_gate(db, pid) is None):
        reports.append(
            await execute_run(
                db,
                pid,
                dry_run=True,
                trigger=f"{trigger}-preview",
                max_docs=max_docs,
                skip_if_busy=skip_if_busy,
            )
        )
        if reports[-1].get("status") != "ok":
            return reports
    for _ in range(max_real_runs):
        if _stopping.is_set():
            break
        rep = await execute_run(
            db, pid, dry_run=False, trigger=trigger, max_docs=max_docs, skip_if_busy=skip_if_busy
        )
        reports.append(rep)
        if rep.get("status") != "ok":
            break
        worked = any(d.get("result") != "skipped" for d in rep.get("documents", []))
        if not rep.get("not_processed") or not worked:
            break  # inbox done, or nothing left this run could do
    return reports


# During a rolling deploy the old and new containers run side by side for a
# few seconds. That is safe only because the new curated loop waits this long
# before its first RUN (and its startup index), and patient_lock() is
# in-process: it cannot serialize two containers. Never shorten this below the
# deploy overlap, and never run extra replicas or workers (RUNBOOK, Oncofiles
# section; #581, #612). The grace gates runs only: a probe is a read-only Drive
# listing and starts PROBE_STARTUP_DELAY_S after boot, so on a day with many
# deploys new work is at least seen (and counted) right away. The APScheduler
# uses the same grace: no job's first slot falls inside it (#784,
# server._defer_jobs_past_startup_grace).
STARTUP_GRACE_S = 300
PROBE_STARTUP_DELAY_S = 15


# ── continuous mode: new files processed within minutes ───────────────


def continuous_settings() -> tuple[bool, int, int, int]:
    """(enabled, poll seconds, settle seconds, documents per run) from env.

    On by default: the inbox is probed every ``CURATED_POLL_S`` and a run starts
    as soon as new work has been quiet for ``CURATED_SETTLE_S`` (an upload of
    many scans lands as one batch). Runs are short (``CURATED_CHUNK_DOCS``
    documents) so deploys and other work interleave. The nightly sweep at
    CURATED_NIGHTLY_HOUR stays as the full catch-all.
    """
    enabled = os.environ.get("CURATED_CONTINUOUS", "true").lower() in ("1", "true", "yes")
    poll = max(30, int(os.environ.get("CURATED_POLL_S", "120")))
    settle = max(0, int(os.environ.get("CURATED_SETTLE_S", "120")))
    chunk = max(1, int(os.environ.get("CURATED_CHUNK_DOCS", "5")))
    return enabled, poll, settle, chunk


FAILURE_BACKOFF_S = 1800  # after a failed sequence; doubles, capped at 4 h
FAILURE_BACKOFF_MAX_S = 4 * 3600


@dataclass
class _Watch:
    """Per-patient continuous-mode memory (in-process; a restart re-probes)."""

    idle_signature: str | None = None  # tree fingerprint with nothing to do
    stuck: frozenset = frozenset()  # pending ids a sequence could not move
    failures: int = 0
    not_before: float = 0.0  # monotonic time of the next allowed attempt


_watch: dict[str, _Watch] = {}

# ── heartbeat and loop detection (in-memory; operator /readiness, #1027) ──
LOOP_ALERT_RUNS = 5  # this many real runs in a row, moving nothing, over the same documents
_last_probe_at: float | None = None  # monotonic time of the last completed probe
_empty_streak: dict[str, tuple[tuple, int]] = {}  # pid -> (documents seen, consecutive runs)


def _note_run_outcome(pid: str, report: dict) -> None:
    """Count consecutive real runs that moved nothing over the same documents."""
    if report.get("actions"):
        _empty_streak.pop(pid, None)
        return
    seen = tuple(sorted(str(d.get("source")) for d in report.get("documents", [])))
    prev, n = _empty_streak.get(pid, ((), 0))
    n = n + 1 if (n and prev == seen) else 1
    _empty_streak[pid] = (seen, n)
    if n == LOOP_ALERT_RUNS:
        logger.warning(
            "curated loop suspected for %s: %d real runs in a row moved nothing (%d documents)",
            pid,
            n,
            len(seen),
        )


def loop_suspected_patients() -> list[str]:
    return [pid for pid, (_, n) in _empty_streak.items() if n >= LOOP_ALERT_RUNS]


def heartbeat() -> dict:
    """An age and a boolean (no counts, ids or names); operator /readiness since #1027."""
    age = None if _last_probe_at is None else int(time.monotonic() - _last_probe_at)
    return {
        "curated_last_probe_age_s": age,
        "curated_loop_suspected": bool(loop_suspected_patients()),
    }


def heartbeat_detail() -> dict:
    """Admin-only detail behind the public flags."""
    return {
        **heartbeat(),
        "empty_run_streaks": {pid: n for pid, (_, n) in _empty_streak.items()},
        "loop_alert_runs": LOOP_ALERT_RUNS,
        "pending": {pid: len(w.stuck) for pid, w in _watch.items()},
        "probes": probe_stats(),
        "scheduling": scheduling_detail(),  # #855
    }


# ── continuous-mode counters (in-memory, operator surfaces only) ──────


@dataclass
class _ProbeStats:
    """Per patient, since process start. Counts, reasons and times only — never
    file names, ids or document content (operator /readiness + admin overview)."""

    last_probe_at: str | None = None  # UTC ISO of the last completed probe
    probes_total: int = 0
    probes_skipped: dict[str, int] = field(default_factory=dict)  # reason -> count
    runs_blocked: dict[str, int] = field(default_factory=dict)  # reason -> count
    last_blocked_reason: str | None = None
    last_auto_run_at: str | None = None  # UTC ISO of the last auto sequence start
    auto_runs_total: int = 0
    pending_inbox_count: int | None = None  # what the next run would process
    parked_count: int = 0  # pending items a sequence could not move
    # #855 fair scheduling: "active" | "queued" | "done" | None (ordinary)
    onboarding: str | None = None
    onboarding_queue_position: int | None = None  # 0 = active, 1.. = waiting
    pages_today: int | None = None  # model pages this UTC day (when a budget is set)
    page_budget: int | None = None
    last_held: dict[str, int] = field(default_factory=dict)  # reason -> files, last turn
    held_total: dict[str, int] = field(default_factory=dict)  # reason -> files, all turns


_probe_stats: dict[str, _ProbeStats] = {}


def _stats(pid: str) -> _ProbeStats:
    return _probe_stats.setdefault(pid, _ProbeStats())


def _bump(counter: dict[str, int], reason: str) -> None:
    counter[reason] = counter.get(reason, 0) + 1


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def probe_stats() -> dict:
    """{patient_id: counters}. Operator-only: keyed by patient id."""
    return {pid: asdict(st) for pid, st in _probe_stats.items()}


# ── inbox snapshot for the dashboard (#921 follow-up) ────────────────
#
# The curated read model indexes filed folders only, so a file a caregiver
# just put into the inbox would appear in the dashboard table only once it is
# filed. The probe already lists the inbox every poll; it keeps here, per
# patient and in memory only, what it saw: Drive id, name, size, mime,
# modifiedTime and whether a sidecar holds the file for review. The dashboard
# route reads it (no Drive call, no DB write); the upload route adds its file
# right away. Never on /health, never logged (names are patient data), gone
# on restart. A snapshot no probe confirmed for INBOX_SNAPSHOT_MAX_AGE_S
# (continuous mode off, Drive unreachable for long) is treated as unknown.

INBOX_SNAPSHOT_MAX_AGE_S = 30 * 60


@dataclass
class _InboxSnapshot:
    signature: str | None  # tree fingerprint of the probe that built it
    taken_at: float  # time.monotonic() of the last probe that confirmed it
    entries: dict[str, dict] = field(default_factory=dict)  # drive id -> entry


_inbox_snapshots: dict[str, _InboxSnapshot] = {}


def _inbox_entry(e) -> dict:
    return {
        "id": e.id,
        "name": e.name,
        "size": e.size,
        "mime": e.mime,
        "modified": e.modified,
        "review": bool(e.review),
        # server-side only: ``dashboard_inbox.row`` never sends the sidecar id
        "sidecar_id": getattr(e, "sidecar_id", None),
        "review_codes": list(getattr(e, "review_codes", ()) or ()),
    }


def record_inbox_snapshot(pid: str, pr) -> None:
    """Keep what a probe saw of the inbox. An idle repeat (``pr.inbox is None``)
    of the same tree only confirms the snapshot it already has."""
    inbox = getattr(pr, "inbox", None)
    now = time.monotonic()
    if inbox is None:
        snap = _inbox_snapshots.get(pid)
        if snap is not None and snap.signature == getattr(pr, "signature", None):
            snap.taken_at = now
        return
    _inbox_snapshots[pid] = _InboxSnapshot(
        pr.signature, now, {e.id: _inbox_entry(e) for e in inbox}
    )


def note_inbox_upload(pid: str, *, drive_id: str, name: str, size: int, mime: str) -> None:
    """The dashboard upload put a file into this patient's inbox: show it now,
    before the next probe (which replaces the whole snapshot anyway)."""
    if not pid or not drive_id:
        return
    snap = _inbox_snapshots.get(pid)
    if snap is None or time.monotonic() - snap.taken_at > INBOX_SNAPSHOT_MAX_AGE_S:
        snap = _inbox_snapshots[pid] = _InboxSnapshot(None, time.monotonic())
    snap.entries[drive_id] = {
        "id": drive_id,
        "name": name,
        "size": int(size or 0),
        "mime": mime,
        "modified": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "review": False,
    }


def inbox_snapshot(pid: str | None) -> list[dict]:
    """Copies of this patient's inbox entries, [] when unknown or stale."""
    snap = _inbox_snapshots.get(pid) if pid else None
    if snap is None or time.monotonic() - snap.taken_at > INBOX_SNAPSHOT_MAX_AGE_S:
        return []
    return [dict(e) for e in snap.entries.values()]


async def probe_patient(db, pid: str, idle_signature: str | None):
    """Read-only probe of the patient's curated folder, or None if unreachable."""
    from oncofiles.curated.drive_ops import DriveOps
    from oncofiles.curated.runner import probe
    from oncofiles.server import _create_patient_clients

    clients = await _create_patient_clients(db, pid)
    if not clients or clients[0] is None:
        return None
    gdrive, folder_id = clients[0], clients[3]
    reviewed = await reviewed_text_sources(db, pid)
    given_up = _backfill_given_up(await backfill_failures(db, pid))

    def _blocking():
        own = gdrive.dedicated_copy()
        try:
            return probe(
                DriveOps(own),
                folder_id,
                idle_signature=idle_signature,
                reviewed_text=reviewed,
                backfill_given_up=given_up,
            )
        finally:
            own.close()

    result = await asyncio.to_thread(_blocking)
    global _last_probe_at
    _last_probe_at = time.monotonic()
    record_inbox_snapshot(pid, result)
    return result


def _sequence_outcome(reports: list[dict]) -> tuple[bool, bool]:
    """(failed, progressed) for one sequence of runs. A run that was not started
    because the patient was busy is neither a failure nor progress."""
    reports = [r for r in reports if not r.get("blocked")]
    failed = any(r.get("error") or r.get("status") != "ok" for r in reports)
    progressed = any(
        d.get("result") != "skipped"
        for r in reports
        if not r.get("dry_run") and not r.get("error")
        for d in r.get("documents", [])
    ) or any(r.get("actions") for r in reports if not r.get("dry_run"))
    return failed, progressed


def _log_blocked(pid: str, reason: str, n_work: int) -> None:
    st = _stats(pid)
    _bump(st.runs_blocked, reason)
    st.last_blocked_reason = reason
    # One line per poll per patient: a tick calls this at most once.
    logger.info(
        "curated auto %s: %d new item(s), run blocked (%s) — retry next poll", pid, n_work, reason
    )


# ── fair scheduling (#855): one local model, many patients ────────────
#
# A ROUND probes every enabled patient (read-only), then gives each patient
# with settled work at most ONE bounded turn: a preview when needed plus one
# real run of CURATED_CHUNK_DOCS documents. The one active onboarding patient
# goes FIRST (new users first, maintainer decision 2026-12-04, #1137), then
# the patients already past their first import (rotating start), so a new
# user's first values arrive in minutes while an existing patient's new file
# still waits at most one round plus one chunk.
#
# ONBOARDING = the first import is unfinished: no real run of this patient has
# ever ended ok with nothing left for a later run (``inbox_drained``; older
# rows: an empty ``not_processed``), AND at least
# CURATED_ONBOARDING_MIN_PENDING items are runnable. A smaller first import is
# an ordinary patient. At most one onboarding patient gets turns; the others
# wait in a FIFO queue — a patient that already started its import first,
# then by enrolment time (curated_settings.updated_at), then id. The active
# one keeps its slot until its import finishes, it has nothing runnable, or it
# cannot run for a while (its daily page budget is spent, a failure backoff):
# then it goes to the back of the queue and the next one gets the slot, so one
# large first import never holds up every other new user. Its own running job
# is short and keeps the slot.

_import_done: set[str] = set()  # first import finished (sticky for the process)
_onboarding: dict[str, tuple] = {}  # pid -> FIFO key, active one included
_onboarding_active: str | None = None
_YIELDED = 2  # first part of the FIFO key of a patient that gave the slot up
_round_no = 0
ROUND_PAUSE_S = 5  # between rounds while work is flowing (a turn takes minutes)


def onboarding_queue() -> list[str]:
    """Waiting onboarding patients, FIFO order (the active one excluded)."""
    return sorted((p for p in _onboarding if p != _onboarding_active), key=_onboarding.get)


def _release_onboarding(pid: str) -> None:
    global _onboarding_active
    _onboarding.pop(pid, None)
    if _onboarding_active == pid:
        _onboarding_active = None


def _yield_onboarding(pid: str) -> None:
    """The active patient cannot run now: it goes behind the waiting ones.
    Nobody waiting = it keeps the slot."""
    global _onboarding_active
    if _onboarding_active != pid or pid not in _onboarding or len(_onboarding) < 2:
        return
    last = max(_onboarding.values())
    turn = int(last[1]) + 1 if last[0] == _YIELDED else 1
    _onboarding[pid] = (_YIELDED, f"{turn:012d}", pid)
    _onboarding_active = None


def _pick_onboarding() -> str | None:
    global _onboarding_active
    if _onboarding_active not in _onboarding:
        _onboarding_active = min(_onboarding, key=_onboarding.get) if _onboarding else None
    _refresh_onboarding_stats()
    return _onboarding_active


def _refresh_onboarding_stats() -> None:
    queue = onboarding_queue()
    for pid, st in _probe_stats.items():
        if pid == _onboarding_active:
            st.onboarding, st.onboarding_queue_position = "active", 0
        elif pid in _onboarding:
            st.onboarding, st.onboarding_queue_position = "queued", queue.index(pid) + 1
        else:
            st.onboarding = "done" if pid in _import_done else None
            st.onboarding_queue_position = None


async def _note_onboarding(db, pid: str, n_work: int, *, canary: bool = False) -> None:
    """Classify a probed patient (see the block comment above)."""
    if pid in _import_done:
        return
    if n_work == 0 and not canary:
        _release_onboarding(pid)  # nothing runnable: never hold the slot idle
        return
    if pid in _onboarding:
        return
    _, min_pending = scheduling_settings()
    if n_work < min_pending:
        return  # a small first import is an ordinary patient
    state = await db.curated_import_state(patient_id=pid)
    if state["done"]:
        _import_done.add(pid)
        return
    _onboarding[pid] = (0 if state["started"] else 1, state["enrolled_at"] or "", pid)


def _note_import_progress(pid: str, reports: list[dict]) -> None:
    if any(
        not r.get("dry_run") and r.get("status") == "ok" and r.get("inbox_drained") for r in reports
    ):
        _import_done.add(pid)
        _release_onboarding(pid)


async def _lifecycle_after_sequence(db, pid: str, reports: list[dict]) -> None:
    """#1136: at most one lifecycle e-mail at the end of a sequence (first
    documents ready, needs your attention or the digest). A no-op while
    LIFECYCLE_MAILS_ENABLED is off; never raises into the loop."""
    from oncofiles import lifecycle_mail

    await lifecycle_mail.after_sequence(db, pid, reports)


async def _scheduling_reason(db, pid: str) -> str | None:
    """Why the fair scheduler gives this patient no run now, or None."""
    st = _stats(pid)
    if pid in _onboarding and _pick_onboarding() != pid:
        return "onboarding_queue"
    budget, _ = scheduling_settings()
    st.page_budget = budget
    if budget > 0:
        st.pages_today = await pages_used_today(db, pid)
        if st.pages_today >= budget:
            _yield_onboarding(pid)
            return HOLD_PAGE_BUDGET  # until the next UTC day
    shared = await new_records_pages_today(db, pid)
    if shared is not None and shared >= new_records_budget():
        _yield_onboarding(pid)
        return HOLD_NEW_RECORDS  # until the next UTC day
    return None


def _note_held(pid: str, reports: list[dict]) -> None:
    st = _stats(pid)
    last: dict[str, int] = {}
    for r in reports:
        for h in r.get("held") or []:
            _bump(last, h.get("reason") or "unknown")
    for reason, n in last.items():
        st.held_total[reason] = st.held_total.get(reason, 0) + n
    st.last_held = last


@dataclass
class _Found:
    """A probe with settled work, waiting for its turn this round."""

    probe: object
    work: set


def _read_limit_code(exc: BaseException) -> str | None:
    """The outcome code when ``exc`` says a curated folder is over a read limit
    (``drive_ops``: a file's size, a listing's item count), else None."""
    from oncofiles.curated.drive_ops import DownloadTooLargeError, ListingTooLargeError
    from oncofiles.curated.runner import ReadmeTooLargeError

    if isinstance(exc, DownloadTooLargeError | ListingTooLargeError | ReadmeTooLargeError):
        return exc.code
    return None


async def _probe_for_work(db, pid: str, *, settle_s: int) -> tuple[object | None, set]:
    """Probe and update counters. Returns (probe, runnable work); the probe is
    None when there is nothing to run now (idle, unreachable or unsettled)."""
    w = _watch.setdefault(pid, _Watch())
    st = _stats(pid)
    try:
        pr = await probe_patient(db, pid, w.idle_signature)
    except Exception as exc:
        code = _read_limit_code(exc)
        if code is None:
            _bump(st.probes_skipped, "error")
            raise
        # the folder is over a read limit (a file or a listing): nothing was
        # read past it; this patient waits for a person, the round goes on
        _bump(st.probes_skipped, code)
        if st.probes_skipped[code] == 1:  # once per process, then only counted
            logger.warning("curated auto: probe stopped at a read limit (code=%s)", code)
        return None, set()
    if pr is None:
        _bump(st.probes_skipped, "drive_unavailable")
        return None, set()
    st.probes_total += 1
    st.last_probe_at = _now_iso()
    if w.idle_signature is None or pr.signature != w.idle_signature:
        st.pending_inbox_count = len(pr.pending)  # an idle repeat reads no sidecars
    work = set(pr.pending) - w.stuck
    if not work and not pr.canary:
        w.idle_signature = pr.signature
        return None, work
    if pr.newest_age_s is not None and pr.newest_age_s < settle_s:
        return None, work  # uploads still arriving — wait for the batch to settle
    return pr, work


async def _run_turn(
    db, pid: str, pr, work: set, *, chunk: int, max_runs: int, grace_until: float
) -> list[dict] | None:
    """One bounded turn for a patient with settled work: the gates, then a short
    sequence. A blocked turn is logged once and retried next round."""
    w = _watch.setdefault(pid, _Watch())
    st = _stats(pid)
    now = time.monotonic()
    if now < grace_until:
        reason = "startup_grace"
    elif now < w.not_before:
        reason = "failure_backoff"
        _yield_onboarding(pid)
    else:
        reason = run_block_reason(pid) or await _scheduling_reason(db, pid)
    if reason:
        _log_blocked(pid, reason, len(work))
        return None
    logger.info(
        "curated auto %s: %d new item(s)%s — starting",
        pid,
        len(work),
        " + leftover canary" if pr.canary else "",
    )
    st.last_auto_run_at = _now_iso()
    st.auto_runs_total += 1
    reports = await nightly_for_patient(
        db,
        pid,
        max_real_runs=max_runs,
        reuse_preview=True,
        trigger="auto",
        max_docs=chunk,
        skip_if_busy=True,
    )
    blocked = next((r["blocked"] for r in reports if r.get("blocked")), None)
    if blocked:
        _log_blocked(pid, blocked, len(work))  # lost a race with a manual job
    _note_held(pid, reports)
    _note_import_progress(pid, reports)
    await _lifecycle_after_sequence(db, pid, reports)
    if st.page_budget:
        st.pages_today = await pages_used_today(db, pid)
    failed, progressed = _sequence_outcome(reports)
    if failed:
        w.failures += 1
        delay = min(FAILURE_BACKOFF_S * 2 ** (w.failures - 1), FAILURE_BACKOFF_MAX_S)
        w.not_before = time.monotonic() + delay
    elif not blocked or progressed:
        w.failures = 0
        # Nothing moved: what is pending now needs a human or the nightly sweep.
        w.stuck = frozenset() if progressed else frozenset(pr.pending)
    st.parked_count = len(w.stuck)
    logger.info(
        "curated auto %s: %s%s",
        pid,
        [(r.get("dry_run"), r.get("status") or r.get("error")) for r in reports],
        f" — retry in {int(delay // 60)} min" if failed else "",
    )
    return reports


async def continuous_tick(
    db, pid: str, *, settle_s: int, chunk: int, max_runs: int, grace_until: float = 0.0
) -> list[dict] | None:
    """One patient on its own: probe, then a turn when there is new, settled
    work. Never raises for an ordinary outcome; returns the reports when a
    sequence ran. The loop uses ``continuous_round`` (all patients, fair).

    The probe always happens (it only reads Drive). What may wait is the RUN:
    startup grace, failure backoff, this patient's own write-capable work
    (``run_block_reason``), the onboarding queue or the daily page budget.
    """
    pr, work = await _probe_for_work(db, pid, settle_s=settle_s)
    await _note_onboarding(db, pid, len(work), canary=bool(pr and pr.canary))
    if pr is None:
        return None
    return await _run_turn(
        db, pid, pr, work, chunk=chunk, max_runs=max_runs, grace_until=grace_until
    )


async def continuous_round(
    db, pids: list[str], *, settle_s: int, chunk: int, grace_until: float = 0.0
) -> bool:
    """Probe every patient, then one bounded turn (one real run of ``chunk``
    documents) per patient with settled work. True when a turn moved
    something, so the loop starts the next round right away."""
    global _round_no
    found: dict[str, _Found] = {}
    for pid in pids:  # phase 1: read-only probes, never blocked
        if _stopping.is_set():
            return False
        try:
            pr, work = await _probe_for_work(db, pid, settle_s=settle_s)
            await _note_onboarding(db, pid, len(work), canary=bool(pr and pr.canary))
        except Exception as exc:
            if is_network_unavailable(exc):  # Google unreachable: the next poll tries again
                logger.warning("curated auto %s: probe failed (%s)", pid, NETWORK_UNAVAILABLE)
            else:
                logger.exception("curated auto %s: probe failed", pid)
            continue
        if pr is not None:
            found[pid] = _Found(pr, work)
    for pid in [p for p in _onboarding if p not in pids]:  # no longer enabled
        _release_onboarding(pid)
    active = _pick_onboarding()
    steady = [p for p in pids if p in found and p not in _onboarding]
    if steady:
        k = _round_no % len(steady)
        steady = steady[k:] + steady[:k]
    _round_no += 1
    # #1137: new users first: the active onboarding patient's turn comes before
    # the steady patients; queued onboarding patients only log "onboarding_queue"
    first = [active] if active in found else []
    queued = [p for p in pids if p in found and p in _onboarding and p != active]
    order = first + steady + queued
    progressed_any = False
    from oncofiles.curated import quiet_window

    if order and quiet_window.active():  # infra holds the local model: probe only
        logger.info("curated auto: %d patient(s) wait (%s)", len(order), quiet_window.REASON)
        _refresh_onboarding_stats()
        return False
    for pid in order:  # phase 2: turns (queued onboarding patients log "onboarding_queue")
        if _stopping.is_set():
            break
        f = found[pid]
        try:
            reports = await _run_turn(
                db, pid, f.probe, f.work, chunk=chunk, max_runs=1, grace_until=grace_until
            )
        except Exception:
            logger.exception("curated auto %s: turn failed", pid)
            continue
        if reports and _sequence_outcome(reports)[1]:
            progressed_any = True
    _refresh_onboarding_stats()
    if active != _onboarding_active:
        logger.info("curated onboarding: active patient changed to %s", _onboarding_active)
    return progressed_any


def scheduling_detail() -> dict:
    """Operator/admin view of the fair scheduler (ids and counts only)."""
    budget, min_pending = scheduling_settings()
    from oncofiles import config
    from oncofiles.curated import quiet_window

    return {
        "quiet_window": quiet_window.state(),
        "onboarding_active": _onboarding_active,
        "onboarding_queue": onboarding_queue(),
        "onboarding_min_pending": min_pending,
        "daily_page_budget": budget,
        "new_records_page_budget": new_records_budget(),
        "new_records_pages_today": _new_records_pages.get(_utc_day_start()[:10], 0),
        "document_cap": config.MAX_DOCUMENTS_PER_PATIENT,
    }


# #880: startup index telemetry for operator /readiness (counts only).
_startup_index_stats: dict = {}
_startup_index_clock: dict[str, float] = {}  # monotonic start, for duration_s (#1619)


def startup_index_stats() -> dict:
    """Counts of the startup index (#880): who was due and how many were done,
    plus ``state`` (running | done | stopped), ``started_at`` / ``finished_at``
    (UTC ISO) and ``duration_s`` (#1619). Operator /readiness only."""
    return dict(_startup_index_stats)


async def _startup_index_targets(db) -> set[str]:
    """Patients to index once per start: every enrolled patient, plus every
    patient whose curated mirror rows were indexed by an older INDEX_VERSION,
    enrolled or not (#880). The read model must not depend on enrolment."""
    from oncofiles.curated.indexer import INDEX_VERSION

    enrolled = set(await db.list_curated_nightly_patients())
    stale = set(await db.list_stale_curated_index_patients(INDEX_VERSION))
    due = enrolled | stale
    _startup_index_stats.clear()
    _startup_index_stats.update(
        {
            "index_version": INDEX_VERSION,
            "enrolled": len(enrolled),
            "stale_index": len(stale),
            "stale_not_enrolled": len(stale - enrolled),
            "due": len(due),
            "indexed": 0,
            "failed": 0,
            "skipped": 0,
            "lock_deferrals": 0,
            "pending": len(due),
            "state": "running",
            "started_at": _utc_iso(),
            "finished_at": None,
            "duration_s": None,
        }
    )
    _startup_index_clock["started"] = time.monotonic()
    logger.info(
        "curated startup index: start, patients=%d stale=%d stale_not_enrolled=%d index_version=%s",
        len(due), len(stale), len(stale - enrolled), INDEX_VERSION,
    )  # fmt: skip
    if not due:
        _finish_startup_index("done")
    return due


def _utc_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _finish_startup_index(state: str) -> None:
    """End line of the startup index (#1619): once, codes and counts only."""
    if _startup_index_stats.get("finished_at"):
        return
    started = _startup_index_clock.get("started")
    seconds = round(time.monotonic() - started, 1) if started is not None else None
    _startup_index_stats["state"] = state
    _startup_index_stats["finished_at"] = _utc_iso()
    _startup_index_stats["duration_s"] = seconds
    logger.info(
        "curated startup index: end, state=%s patients=%d indexed=%d skipped=%d failed=%d "
        "lock_deferrals=%d seconds=%s",
        state,
        _startup_index_stats.get("due", 0),
        _startup_index_stats.get("indexed", 0),
        _startup_index_stats.get("skipped", 0),
        _startup_index_stats.get("failed", 0),
        _startup_index_stats.get("lock_deferrals", 0),
        seconds,
    )


async def _startup_index(db, pending: set[str]) -> None:
    """Read model once per start (#603), after the grace. A patient whose lock
    is held (a job started meanwhile) is retried next iteration instead of
    stalling the loop behind it."""
    for pid in sorted(pending):
        if _stopping.is_set():
            break
        if patient_lock(pid).locked():
            _startup_index_stats["lock_deferrals"] = (
                _startup_index_stats.get("lock_deferrals", 0) + 1
            )
            continue
        ok = await _index_quietly(db, pid)
        pending.discard(pid)
        key = "indexed" if ok else "failed"
        _startup_index_stats[key] = _startup_index_stats.get(key, 0) + 1
    _startup_index_stats["pending"] = len(pending)
    if not pending:
        _finish_startup_index("done")
    elif _stopping.is_set():
        # the process stops first: what is left is skipped, not failed (#1619)
        _startup_index_stats["skipped"] = len(pending)
        _finish_startup_index("stopped")


# ── nightly sweep + same-night retry on a network outage (#979) ───────
#
# A WAN/DNS outage during the sweep makes token refresh / Drive detection fail
# with ``network_unavailable`` (``_network_unavailable_error``). Such a patient
# is DEFERRED, not "not connected": the sweep is retried for the deferred
# patients only, first after NIGHTLY_RETRY_FIRST_S, then every
# NIGHTLY_RETRY_MAX_INTERVAL_S, at most NIGHTLY_RETRY_MAX_ATTEMPTS times, and
# an attempt STARTS only before NIGHTLY_RETRY_CUTOFF local time (the 06:00
# backup window must stay free). Then the next night / continuous rounds take
# over. Only ``network_unavailable`` defers; every other outcome is unchanged.
# Daily mode only: with CURATED_NIGHTLY_HOUR=every the next hourly slot is the
# retry. Counts on operator /readiness only (``nightly_retry_stats``).
NIGHTLY_RETRY_FIRST_S = 15 * 60
NIGHTLY_RETRY_MAX_INTERVAL_S = 30 * 60
NIGHTLY_RETRY_MAX_ATTEMPTS = 8
NIGHTLY_RETRY_CUTOFF = (5, 45)  # local (Europe/Bratislava) hour, minute

_nightly_retry: dict | None = None  # the pending retry of this night, or None
_nightly_retry_outcome: str | None = None  # deferred | recovered | gave_up
_nightly_retry_counts: dict[str, int] = {
    "deferred_total": 0,  # patient deferrals (network_unavailable) since start
    "retries_total": 0,  # retry sweeps run
    "recovered_total": 0,  # deferred patients a retry got through
    "gave_up_total": 0,  # deferred patients left for the next night
}


def nightly_retry_stats() -> dict:
    """Operator /readiness view (#979): codes, counts and times only."""
    r = _nightly_retry
    pending = None
    if r is not None:
        pending = {
            "code": NETWORK_UNAVAILABLE,
            "deferred": len(r["pids"]),
            "attempts": r["attempts"],
            "next_at": r["next_at"].isoformat(timespec="seconds"),
            "deadline": r["deadline"].isoformat(timespec="seconds"),
        }
    return {**_nightly_retry_counts, "last_outcome": _nightly_retry_outcome, "pending": pending}


def _end_nightly_retry(outcome: str | None) -> None:
    global _nightly_retry, _nightly_retry_outcome
    _nightly_retry = None
    if outcome is not None:
        _nightly_retry_outcome = outcome


def _retry_deadline(now: datetime) -> datetime:
    """The first NIGHTLY_RETRY_CUTOFF (local) strictly after ``now``."""
    h, m = NIGHTLY_RETRY_CUTOFF
    cut = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return cut if cut > now else cut + timedelta(days=1)


def _schedule_nightly_retry(slot: str, deferred: set[str], now: datetime, *, attempted: bool):
    """Book (or drop) the next retry after a sweep (``attempted`` = it was one)."""
    global _nightly_retry, _nightly_retry_outcome
    c = _nightly_retry_counts
    r = _nightly_retry if attempted else None
    if r is not None:
        r["attempts"] += 1
        c["retries_total"] += 1
        c["recovered_total"] += len(set(r["pids"]) - deferred)
    if not deferred:
        if r is not None:
            logger.info("curated nightly retry: all deferred patients done")
        _end_nightly_retry("recovered" if r is not None else None)
        return
    c["deferred_total"] += len(deferred)
    if r is None:
        r = {"slot": slot, "pids": [], "attempts": 0, "deadline": _retry_deadline(now)}
    delay = min(NIGHTLY_RETRY_FIRST_S * 2 ** r["attempts"], NIGHTLY_RETRY_MAX_INTERVAL_S)
    next_at = now + timedelta(seconds=delay)
    if r["attempts"] >= NIGHTLY_RETRY_MAX_ATTEMPTS or next_at >= r["deadline"]:
        c["gave_up_total"] += len(deferred)
        _end_nightly_retry("gave_up")
        logger.warning(
            "curated nightly: %d patient(s) still %s after %d retr(ies); "
            "left for continuous rounds / the next night",
            len(deferred),
            NETWORK_UNAVAILABLE,
            r["attempts"],
        )
        return
    r.update(pids=sorted(deferred), next_at=next_at)
    _nightly_retry, _nightly_retry_outcome = r, "deferred"
    logger.info(
        "curated nightly: %d patient(s) deferred (%s), retry %d in %d min",
        len(deferred),
        NETWORK_UNAVAILABLE,
        r["attempts"] + 1,
        delay // 60,
    )


def _due_nightly_retry(now: datetime) -> list[str] | None:
    """Patients of a retry that is due now, or None."""
    r = _nightly_retry
    if r is None or now < r["next_at"]:
        return None
    if now >= r["deadline"]:  # the loop was late (a long round): never start past the cutoff
        _nightly_retry_counts["gave_up_total"] += len(r["pids"])
        _end_nightly_retry("gave_up")
        logger.warning(
            "curated nightly: retry for %d patient(s) dropped at the cutoff (%s)",
            len(r["pids"]),
            NETWORK_UNAVAILABLE,
        )
        return None
    return list(r["pids"])


async def _nightly_sweep(db, pids: list[str], *, max_runs: int, reuse_preview: bool) -> set[str]:
    """The full nightly sequence for ``pids``; returns the patients deferred
    because Google could not be reached (``network_unavailable``)."""
    deferred: set[str] = set()
    for pid in pids:
        if _stopping.is_set():
            break
        if reason := run_block_reason(pid) or await _scheduling_reason(db, pid):
            logger.info("curated nightly %s: skipped (%s)", pid, reason)
            continue
        reports = await nightly_for_patient(
            db,
            pid,
            max_real_runs=max_runs,
            reuse_preview=reuse_preview,
            skip_if_busy=True,
        )
        if any(_is_network_deferred(r) for r in reports):
            deferred.add(pid)  # nothing was done: not "ok", not "disconnected"
            logger.info("curated nightly %s: deferred (%s)", pid, NETWORK_UNAVAILABLE)
            continue
        _note_held(pid, reports)
        _note_import_progress(pid, reports)
        await _lifecycle_after_sequence(db, pid, reports)
        if not any(r.get("blocked") for r in reports):
            _watch.pop(pid, None)  # the sweep retried everything
        logger.info(
            "curated nightly %s: %s",
            pid,
            [(r.get("dry_run"), r.get("status") or r.get("error")) for r in reports],
        )
    return deferred


def nightly_slot(
    *, enabled: bool, due: bool, daily: bool, slot: str, last_night: str | None,
    held_night: str | None, quiet: bool, in_grace: bool,
) -> tuple[str | None, str | None]:  # fmt: skip
    """``(slot to sweep now or None, held slot)`` of one loop iteration.

    A daily sweep whose slot falls inside the quiet window
    (``curated.quiet_window``) is held and runs once the window has ended, the
    same night or later; hourly mode simply skips the quiet hours."""
    if not enabled:
        return None, held_night
    if quiet:
        if due and daily and last_night != slot:
            return None, slot
        return None, held_night
    if in_grace:
        return None, held_night
    if due and last_night != slot:
        return slot, None
    if held_night and held_night != last_night:
        return held_night, None
    return None, None


async def curated_nightly_loop(
    db,
    *,
    poll_s: int | None = None,
    startup_grace_s: int = STARTUP_GRACE_S,
    probe_delay_s: int = PROBE_STARTUP_DELAY_S,
) -> None:
    """Background task for curated folders, per enabled patient.

    * Continuous (default): every ``CURATED_POLL_S`` a read-only probe; new
      files are processed minutes after they land (``continuous_tick``).
    * Nightly sweep once per local night at CURATED_NIGHTLY_HOUR (full budget,
      also retries what continuous mode parked). ``CURATED_NIGHTLY_HOUR=every``
      makes the sweep hourly. A patient Google could not be reached for
      (``network_unavailable``, #979) is retried later the same night.

    Probes start ``probe_delay_s`` after boot; runs, the nightly sweep and the
    startup index wait ``startup_grace_s`` (rolling deploy overlap). One run
    per patient at a time; patients take turns. The loop never WAITS on a
    patient's lock: a patient busy with its own re-OCR/re-read is skipped for
    this poll, so one long job cannot stall the others. Independent of
    SYNC_ENABLED/APScheduler. A failing iteration never kills the loop.
    """
    from zoneinfo import ZoneInfo

    from oncofiles.curated import quiet_window

    tz = ZoneInfo("Europe/Bratislava")
    last_night: str | None = None
    held_night: str | None = None  # a nightly slot that fell inside the quiet window
    try:
        if n := await db.mark_interrupted_curated_runs():
            logger.warning("curated: marked %d run(s) interrupted by the last restart", n)
    except Exception:
        logger.exception("curated: could not mark interrupted runs")
    grace_until = time.monotonic() + startup_grace_s
    await asyncio.sleep(min(probe_delay_s, startup_grace_s))
    to_index: set[str] | None = None  # filled once the grace is over
    while not _stopping.is_set():
        cont, cont_poll, settle, chunk, flowing = False, 300, 0, 5, False
        try:
            enabled, hour, max_runs = nightly_settings()
            cont, cont_poll, settle, chunk = continuous_settings()
            in_grace = time.monotonic() < grace_until
            if not in_grace:
                if to_index is None:
                    to_index = await _startup_index_targets(db)
                if to_index:
                    await _startup_index(db, to_index)
            now = datetime.now(tz)
            slot = now.strftime("%Y-%m-%d") if hour is not None else now.strftime("%Y-%m-%dT%H")
            due = hour is None or now.hour == hour
            quiet = quiet_window.active()
            run_slot, held = nightly_slot(
                enabled=enabled, due=due, daily=hour is not None, slot=slot,
                last_night=last_night, held_night=held_night, quiet=quiet, in_grace=in_grace,
            )  # fmt: skip
            if held and held != held_night:
                logger.info("curated nightly: held until the %s ends", quiet_window.REASON)
            held_night = held
            if quiet:
                pass  # no sweep, no retry, no continuous turn inside the window
            elif run_slot is not None:
                last_night = run_slot
                _end_nightly_retry(None)  # a new night starts clean
                deferred = await _nightly_sweep(
                    db,
                    await db.list_curated_nightly_patients(),
                    max_runs=max_runs,
                    reuse_preview=hour is None,
                )
                if hour is not None:  # hourly mode: the next slot is the retry
                    _schedule_nightly_retry(slot, deferred, now, attempted=False)
            elif enabled and (pids := _due_nightly_retry(now)) is not None and not in_grace:
                enrolled = set(await db.list_curated_nightly_patients())
                deferred = await _nightly_sweep(
                    db, [p for p in pids if p in enrolled], max_runs=max_runs, reuse_preview=False
                )
                _schedule_nightly_retry(slot, deferred, now, attempted=True)
            elif enabled and cont:
                # #855: one fair round; while turns move work, the next round
                # starts after a short pause instead of a full poll interval.
                flowing = await continuous_round(
                    db,
                    await db.list_curated_nightly_patients(),
                    settle_s=settle,
                    chunk=chunk,
                    grace_until=grace_until,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("curated loop iteration failed")
        if time.monotonic() >= grace_until and not _stopping.is_set():
            # #1052: fact reviews queued while the patient was busy or Drive
            # was unreachable go into their sidecars when the patient is idle
            try:
                await drain_fact_review_outboxes(db)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("curated: fact review outbox pass failed (%s)",
                               type(exc).__name__)  # fmt: skip
        pause = poll_s or (cont_poll if cont else 300)
        await asyncio.sleep(min(pause, ROUND_PAUSE_S) if flowing else pause)


# ── MCP tools ─────────────────────────────────────────────────────────


async def curated_folder_run(
    ctx: Context,
    patient_slug: str | None = None,
    dry_run: bool = True,
    max_docs: int | None = None,
    max_actions: int = 40,
) -> str:
    """Process a curated patient Drive folder under its README.md contract (#562).

    Files new documents from 00-inbox (and loose root files): OCR on the local
    model, classification from the text, rename to the README standard, file
    flat into the README's folders with a Markdown sidecar, quarantine exact
    duplicates. Never creates folders, never deletes, verifies every write and
    aborts on the first failure. Runs in the background — poll
    curated_folder_status. A real run (dry_run=false) requires a clean dry run
    from the last 24 hours.

    Args:
        patient_slug: Patient to process (default: the caller's patient).
        dry_run: True (default) reads, OCRs and classifies but writes nothing.
        max_docs: Documents per run (default 20 oncology / 8 general).
        max_actions: File-action budget per run (default 40).
    """
    pid = await _resolve_patient_id(patient_slug, ctx)
    result = await start_run(
        _get_db(ctx),
        pid,
        dry_run=dry_run,
        trigger="mcp",
        max_docs=max_docs,
        max_actions=max_actions,
    )
    return json.dumps(result)


# ── read model for the MCP read tools (#603) ─────────────────────────


def _parse_drive_time(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None
    except ValueError:
        return None


async def index_patient(db, pid: str, *, force_ids: set[int] | None = None) -> dict:
    """Local-only wrapper: the index and its fact extraction never reach the cloud."""
    from oncofiles.cloud_guard import local_only

    try:  # hydrate the context cache: facts need the patient's sex (HGB, #659)
        from oncofiles import patient_context

        await patient_context.load_from_db(db.db, pid)
    except Exception:
        logger.warning("curated index: patient context not loaded")
    async with patient_lock(pid):  # never alongside a run or backfill (#612)
        with local_only("curated index + fact extraction"):
            return await _index_patient(db, pid, force_ids=force_ids)


async def _index_patient_lock_held(db, pid: str, *, force_ids: set[int] | None = None) -> dict:
    """``index_patient`` for a caller that already holds ``patient_lock(pid)``
    (the sidecar restore, #806): the same context load and local-only zone."""
    from oncofiles.cloud_guard import local_only

    try:
        from oncofiles import patient_context

        await patient_context.load_from_db(db.db, pid)
    except Exception:
        logger.warning("curated index: patient context not loaded")
    with local_only("curated index + fact extraction"):
        return await _index_patient(db, pid, force_ids=force_ids)


async def _index_patient(db, pid: str, *, force_ids: set[int] | None = None) -> dict:
    """Mirror a patient's curated folder into the documents table (Drive reads only).

    One row per filed source (``file_id = gdrive:<id>``), sidecar text as its
    pages, metadata from the sidecar front matter. Rows whose file left the
    filed folders are soft-deleted. Never uploads, never calls a cloud model.
    """
    from oncofiles.curated import indexer
    from oncofiles.curated.drive_ops import DriveOps
    from oncofiles.models import Document
    from oncofiles.server import _create_patient_clients

    clients = await _create_patient_clients(db, pid)
    if not clients or clients[0] is None:
        return {"status": "skipped", "reason": "Drive not connected"}
    gdrive, folder_id = clients[0], clients[3]
    state = await db.curated_index_state(patient_id=pid)
    known = {
        g: ("" if force_ids and s["id"] in force_ids else s["sidecar_modified"])
        for g, s in state.items()
        if not s["deleted"]
    }  # a forced document counts as changed: re-parsed with the current parser

    def _blocking():
        own = gdrive.dedicated_copy()
        try:
            known_md5 = {g: s.get("source_md5", "") for g, s in state.items() if not s["deleted"]}
            return indexer.scan(DriveOps(own), folder_id, known=known, known_md5=known_md5)
        finally:
            own.close()

    from oncofiles.curated.facts_rules import Vocabulary

    t0 = time.monotonic()
    try:
        scanned = await asyncio.to_thread(_blocking)
    except Exception as exc:
        code = _read_limit_code(exc)
        if code is None:
            raise
        # over a read limit: nothing is indexed or removed for this patient
        logger.warning("curated index: stopped at a read limit (code=%s)", code)
        return {"status": "skipped", "reason": code, "code": code}
    _readme_births[pid] = set(scanned.birth_dates)  # DOB guard of the LLM extractors (#726)
    vocab = Vocabulary.from_rows(await db.fact_code_vocabulary())
    stats = {"created": 0, "updated": 0, "unchanged": 0, "removed": 0, "pages": 0, "errors": 0,
             "facts": 0, "journal_unreadable": 0,
             "oversize_sidecars": scanned.oversize_sidecars}  # fmt: skip
    seen: set[str] = set()
    ids: list[int] = []
    for rec in scanned.records:
        seen.add(rec.gdrive_id)
        existing = state.get(rec.gdrive_id)
        if getattr(rec, "fact_review_unreadable", False) or getattr(
            rec, "lesion_link_review_unreadable", False
        ):
            # #1052: a hand-edited fact_review line; the outbox still restores
            # the DB's reviews, and the next journal write refuses the sidecar
            stats["journal_unreadable"] += 1
            logger.warning("curated index: fact review journal unreadable "
                           "(code=journal_unreadable)")  # fmt: skip
        meta = None
        text_fields = None
        if not rec.unchanged:
            meta = json.dumps(
                {
                    "source": "curated",
                    "folder": rec.folder,
                    "curated": {
                        "sidecar_id": rec.sidecar_id,
                        "sidecar_modified": rec.sidecar_modified,
                        "contract_version": scanned.contract_version,
                        "index_version": indexer.INDEX_VERSION,
                        "sidecar_sha": rec.sidecar_sha,
                        "source_md5": rec.source_md5,
                        # #919: codes and a boolean only (document_stage reads them)
                        "review_reasons": rec.review_reasons,
                        "review_override": rec.review_override,
                        # #1052: the sidecar's fact review journal (restored on
                        # every re-extraction, also by the LLM lab writer)
                        **({"fact_review": rec.fact_review} if rec.fact_review else {}),
                        # #1108: lesion link decisions (restored into
                        # lesion_link_reviews after the index and after a
                        # clinical extraction)
                        **(
                            {"lesion_link_review": rec.lesion_link_review}
                            if getattr(rec, "lesion_link_review", None)
                            else {}
                        ),
                    },
                    **rec.metadata,
                },
                ensure_ascii=False,
            )
            text_fields = {
                "original_filename": rec.original_filename,
                "document_date": rec.document_date.isoformat() if rec.document_date else None,
                "institution": rec.institution,
                "description": rec.description,
                "ai_summary": rec.summary,
                "ai_tags": json.dumps(rec.tags, ensure_ascii=False),
            }
        try:
            if existing:
                doc_id = existing["id"]
            else:
                doc = await db.insert_document(
                    Document(
                        file_id=rec.file_id,
                        filename=rec.filename,
                        original_filename=rec.original_filename,
                        document_date=rec.document_date,
                        institution=rec.institution,
                        category=rec.category,
                        description=rec.description,
                        mime_type=rec.mime_type,
                        size_bytes=rec.size_bytes,
                        gdrive_id=rec.gdrive_id,
                        gdrive_modified_time=_parse_drive_time(rec.modified),
                        sync_state="synced",
                    ),
                    patient_id=pid,
                )
                doc_id = doc.id
            indexer.register_curated_ids([doc_id])  # before any other job can see it
            # The row is keyed by gdrive_id (UNIQUE) and pages by (doc, page),
            # so a re-run never duplicates. The "sidecar seen" marker inside
            # structured_metadata is written LAST: if a deploy interrupts this
            # document, the next index sees no marker and redoes it whole.
            await db.update_curated_document(
                doc_id,
                patient_id=pid,
                filename=rec.filename,
                category=rec.category.value,
                mime_type=rec.mime_type,
                size_bytes=rec.size_bytes,
                gdrive_modified_time=rec.modified,
                structured_metadata=None,
                text_fields=text_fields,
            )
            if not rec.unchanged:
                await db.delete_ocr_pages(doc_id)
                for n, page in enumerate(rec.pages, start=1):
                    if page:
                        await db.save_ocr_page(doc_id, n, page, indexer.INDEX_ENGINE)
                        stats["pages"] += 1
                entities = await _link_entities(db, pid, doc_id, rec)
                stats["facts"] += await _extract_facts(db, pid, doc_id, rec, entities, vocab)
                await db.update_structured_metadata(doc_id, meta)  # commit marker, last
            ids.append(doc_id)
            key = "unchanged" if rec.unchanged else ("updated" if existing else "created")
            stats[key] += 1
        except Exception:
            stats["errors"] += 1
            logger.exception("curated index: one document failed")
    for gdrive_id, row in state.items():
        # never a Drive-only row the legacy sync/upload created (#777)
        if gdrive_id not in seen and not row["deleted"] and not row.get("foreign"):
            await db.delete_document(row["id"], patient_id=pid)  # soft delete
            stats["removed"] += 1
    try:
        stats["verification"] = await _corroborate_and_measure(db, pid)
    except Exception:
        logger.exception("curated index: corroboration failed")
    try:  # #1108: decisions journaled in the sidecars back into the DB
        stats["lesion_link_reviews"] = await db.apply_lesion_link_journal(patient_id=pid)
    except Exception as exc:
        logger.warning("curated index: lesion link journal not applied (%s)", type(exc).__name__)
    stats.update(
        status="ok" if not stats["errors"] else "partial",
        documents=len(ids),
        seconds=round(time.monotonic() - t0, 1),
    )
    logger.info("curated index: %s", stats)  # counts and codes only
    return stats


_CATEGORY_TITLE = {
    "labs": "Laboratórne výsledky", "report": "Lekárska správa", "imaging": "Zobrazovanie",
    "pathology": "Patológia", "genetics": "Genetika", "surgery": "Operácia / zákrok",
    "discharge": "Prepúšťacia správa", "referral": "Odporúčanie", "prescription": "Lieky",
    "chemo_sheet": "Liečba", "reference": "Referenčný materiál", "advocate": "Poznámka advokáta",
    "transcript": "Prepis návštevy", "video": "Video cvičení", "admin": "Administratívny doklad",
    "other": "Dokument",
}  # fmt: skip
_ENCOUNTER_KIND = {
    "labs": "lab_draw", "imaging": "imaging", "surgery": "procedure",
    "chemo_sheet": "chemo_cycle", "discharge": "stay", "pathology": "procedure",
}  # fmt: skip
_LOCAL_ENGINES = ("qwen", "local", "google-export", "utf-8", "pymupdf")


def _known(token: str | None) -> str | None:
    return token if token and token != "Unknown" else None


_TITLES = {"mudr", "mgr", "phd", "doc", "prof", "ing", "bc", "mph", "mha", "prim", "dr", "phdr",
           "rndr", "mba", "csc", "drsc", "mudrmgr"}  # fmt: skip
_NO_ENCOUNTER = ("reference", "advocate", "other", "admin", "prescription")


def _surname(token: str) -> str:
    """'MUDrMgrZuzanaMinarikova' → 'Minarikova'; 'Minarikova' stays (#635)."""
    words = re.findall(r"[A-ZÁČĎÉÍĽĹŇÓÔŔŠŤÚÝŽ][a-záäčďéíľĺňóôŕšťúýž]+|[A-Z]{2,}(?![a-z])", token)
    words = [w for w in words if w.lower() not in _TITLES]
    return words[-1] if words else token


def _person(display: str | None) -> str | None:
    """'prim. MUDr. X Y (primár OKB — podpisuje …)' → 'prim. MUDr. X Y'."""
    if not display or not isinstance(display, str):
        return None
    return (
        re.split(r"\s[(—–]|\s-\s|,\s(?=[a-záčďéíľňóôŕšťúýž])", display, maxsplit=1)[0].strip()
        or None
    )


def _dept_ok(token: str | None) -> str | None:
    return token if token and re.fullmatch(r"[A-Z][A-Za-z]{2,40}", token) else None


async def _link_entities(db, pid: str, doc_id: int, rec) -> dict:
    """Organization, department, practitioner, encounter, title, Drive link (#603)."""
    fields = rec.filename.rsplit(".", 1)[0].split("-") if "." in rec.filename else []
    std = len(fields) >= 6 and fields[0].isdigit()
    org_code = _known(rec.institution) or (_known(fields[2]) if std else None)
    doctor = _known(fields[4]) if std else None
    doctor = _surname(doctor) if doctor else None
    dept_code = _dept_ok(_known(fields[5])) if std else None
    # organizations are SHARED across patients: never fill their names from one
    # patient's README (cross-tenant text; security review of #637). Names come
    # only from an admin-curated list (not yet built).
    org_id = await db.upsert_organization(org_code) if org_code else None
    dept_id = await db.upsert_department(org_id, dept_code) if org_id and dept_code else None
    prac_id = None
    if doctor and org_code != "PacientAdvokat":
        prac_id = await db.upsert_practitioner(
            patient_id=pid,
            surname_token=doctor,
            display_name=_person(rec.metadata.get("doctor")),
            organization_id=org_id,
            department_id=dept_id,
        )
    enc_id = None
    day = _lendable_day(rec.metadata, rec.document_date.isoformat() if rec.document_date else None)
    cat = rec.category.value
    if day and org_code and cat not in _NO_ENCOUNTER:
        kind = _ENCOUNTER_KIND.get(cat, "visit")
        enc_id = await db.upsert_encounter(
            patient_id=pid,
            natural_key=f"{day}|{org_code}|{dept_code or '-'}|{kind}",
            start_at=day,
            kind=kind,
            title=" · ".join(x for x in (org_code, dept_code, doctor) if x),
            organization_id=org_id,
            department_id=dept_id,
            practitioner_id=prac_id,
        )
    title = " · ".join(
        x for x in (_CATEGORY_TITLE.get(cat, "Dokument"), org_code, doctor or dept_code, day) if x
    )
    await db.set_document_entities(
        doc_id,
        patient_id=pid,
        title=title,
        source_url=f"https://drive.google.com/file/d/{rec.gdrive_id}/view",
        encounter_id=enc_id,
        practitioner_id=prac_id,
        organization_id=org_id,
        department_id=dept_id,
    )
    return {"encounter_id": enc_id, "practitioner_id": prac_id,
            "organization_id": org_id, "department_id": dept_id}  # fmt: skip


def _lendable_day(meta, day: str | None) -> str | None:
    """The document date a fact or an encounter may take: never the printed
    export stamp of a list export (``doc_date_kind: exported``,
    ``classify.printed_export_stamp``): that is the date of the snapshot, not
    of any result or visit, so an item without a date of its own stays
    undated (``date_missing``) instead of being dated by it."""
    from oncofiles.curated import classify

    return None if classify.export_dated(meta) else day


def _mark_handwritten_pages(facts: list[dict], pages: set[int]) -> None:
    """A rule fact read from a handwritten page is ``unverified`` with reason
    ``handwritten``, exactly as the whole-document rule would make it."""
    for f in facts:
        if int(f.get("page_number") or 1) not in pages:
            continue
        meta = f.setdefault("metadata", {}) or {}
        f["metadata"] = meta
        meta["unverified_reasons"] = sorted(set(meta.get("unverified_reasons") or []) | {
            "handwritten"})  # fmt: skip
        f["verification"] = "unverified"


async def _extract_facts(db, pid: str, doc_id: int, rec, entities: dict, vocab) -> int:
    """Rule-based lab facts from the sidecar text (no model call)."""
    from oncofiles.curated.facts_rules import INLINE_CATEGORIES, extract_lab_facts
    from oncofiles.curated.llm_input import exclude_extract_set

    engine = str(rec.metadata.get("ocr_engine") or "")
    local = any(k in engine.lower() for k in _LOCAL_ENGINES)
    hand_pages = _source_reason_pages(rec.metadata)
    # a visit transcript, a handwritten source or a non-local transcription:
    # the facts stay unverified with that reason (one rule, ``_source_reason``);
    # a sidecar listing its handwritten pages is unreliable on those pages only
    source_reason = _source_reason(rec.metadata, rec.category.value)
    unreliable = source_reason is not None and not (
        source_reason == "handwritten" and hand_pages is not None
    )
    day = _lendable_day(rec.metadata, rec.document_date.isoformat() if rec.document_date else None)
    if rec.category.value == "video" or exclude_extract_set(rec.metadata):
        # frame descriptions by the local model (curated/video.py), or a
        # document marked exclude_extract (#1554): never a fact
        facts, extractor = [], "rule:none"
    else:
        facts, extractor = extract_lab_facts(
            rec.pages,
            vocab,
            unreliable=unreliable,
            report_date=day,
            inline=rec.category.value in INLINE_CATEGORIES,
            sex=_patient_sex(pid),
        )
    # Always replace, even with nothing: a document whose new extraction finds
    # no facts must lose the machine rows an older parser version made (#633).
    extractor = extractor or "rule:none"
    day = _lendable_day(rec.metadata, rec.document_date.isoformat() if rec.document_date else None)
    system = "curated_sidecar" if local else "cowork_sidecar"
    if hand_pages is not None and not unreliable:
        _mark_handwritten_pages(facts, set(hand_pages))
    for f in facts:
        f["occurred_at"] = f["occurred_at"] or day
        f.update(entities)
        meta = {**(f.get("metadata") or {}), "source_system": system, "ocr_engine": engine or None}
        if "unreliable_source" in meta.get("unverified_reasons", []):
            meta["unverified_reasons"] = sorted(
                {source_reason} | set(meta["unverified_reasons"]) - {"unreliable_source"}
            )
        f["metadata"] = meta
    res = await db.replace_document_facts(
        patient_id=pid, document_id=doc_id, facts=facts, extracted_by=extractor,
        journal=list(getattr(rec, "fact_review", None) or []),
    )  # fmt: skip
    return res["added"]


def _patient_sex(pid: str) -> str | None:
    try:
        from oncofiles.patient_context import get_context

        return (get_context(pid) or {}).get("sex") or None
    except Exception:
        return None


async def _corroborate_and_measure(db, pid: str) -> dict:
    """Flag header/draw date conflicts, date report quotes by the draw they
    quote, then measure unverified (#659, #672). Runs at the end of every
    index (startup, curated_index, after a run or re-OCR), so flags that a
    re-extraction resets are re-applied in the same call."""
    from oncofiles.curated.facts_rules import (
        _fact_meta,
        corroborations,
        date_conflicts,
        range_window,
        unverified_metric,
    )

    confirmed = await _apply_rereads(db, pid)
    rows = await db.fact_verification_rows(patient_id=pid)
    by_id = {r["id"]: r for r in rows}
    conflicts = 0
    for fact_id, other_day in date_conflicts(rows):  # #672: two dates, neither wins
        try:
            meta = json.loads(by_id[fact_id].get("metadata_json") or "{}")
        except ValueError:
            meta = {}
        meta["unverified_reasons"] = sorted({*meta.get("unverified_reasons", []), "date_conflict"})
        meta["date_conflict_with"] = other_day
        if await db.flag_date_conflict(patient_id=pid, fact_id=fact_id, metadata=meta):
            conflicts += 1
    if conflicts:  # a conflicted block is no longer a draw anything may be dated by
        rows = await db.fact_verification_rows(patient_id=pid)
        by_id = {r["id"]: r for r in rows}
    done = 0
    for fact_id, draw_day, draw_fact in corroborations(rows):
        try:
            meta = json.loads(by_id[fact_id].get("metadata_json") or "{}")
        except ValueError:
            meta = {}
        meta.pop("unverified_reasons", None)
        meta.update(date_source="corroborated", corroborated_by=draw_fact,
                    quoted_on=(by_id[fact_id]["occurred_at"] or "")[:10])  # fmt: skip
        # the date now comes from the draw, and so does its precision (#726): a
        # draw under a printed range lends its range, an exact draw none
        for k in ("date_precision", "date_range_start", "date_range_end", "date_range_open"):
            meta.pop(k, None)
        if window := range_window(_fact_meta(by_id.get(draw_fact) or {})):
            meta.update(date_precision="range", date_range_start=window[0],
                        date_range_end=window[1])  # fmt: skip
        if await db.corroborate_fact(
            patient_id=pid, fact_id=fact_id, occurred_at=draw_day, metadata=meta
        ):
            done += 1
    metric = unverified_metric(await db.fact_verification_rows(patient_id=pid))
    return {"corroborated": done, "date_conflicts": conflicts, "reread_applied": confirmed,
            **metric}  # fmt: skip


async def _apply_rereads(db, pid: str) -> int:
    """Re-apply stored verify-only re-read results to the current facts (#678).
    Runs in every index, so a re-extraction never loses a confirmation, and a
    result whose sidecar or source changed is void (its reasons come back)."""
    from oncofiles.curated.reread_verify import apply_plan, loads

    rereads = await db.valid_fact_rereads(patient_id=pid)
    if not rereads:
        return 0
    rows = await db.fact_verification_rows(patient_id=pid)
    applied = 0
    for doc_id, result in rereads.items():
        facts = [{**r, "meta": loads(r.get("metadata_json"))} for r in rows
                 if r["source_document_id"] == doc_id]  # fmt: skip
        for fact_id, verification, meta in apply_plan(result, facts):
            meta["reread_id"] = result["id"]
            if await db.apply_reread_fact(patient_id=pid, fact_id=fact_id,
                                          verification=verification, metadata=meta):  # fmt: skip
                applied += 1
    return applied


async def _index_quietly(db, pid: str) -> bool:
    """Index a patient; False (logged) when it raised. Never propagates."""
    try:
        await index_patient(db, pid)
    except Exception:
        logger.exception("curated index failed for %s", pid)
        return False
    return True


_reocr_jobs: dict[str, dict] = _JobRegistry()


_NOT_OCR = ("application/vnd.google-apps.", "application/vnd.openxmlformats")


async def _reocr_targets(
    db,
    pid: str,
    document_ids: list[int] | None,
    *,
    only_with_facts: bool = True,
    excluded: list[dict] | None = None,
    log_names: list[str] | None = None,
    excluded_counts: dict[str, int] | None = None,
    exclude_ids: set[int] | frozenset[int] = frozenset(),
    local_reread: bool = False,
) -> list[dict]:
    """Documents worth reading again: lab sheets first, then most unverified
    facts first (#674). By default only those with unverified facts (the
    benchmark, #658). Listed ``document_ids`` are marked explicit: only they
    may be read again after an earlier re-OCR or a deliberate restore.

    Raw genotype data is never a candidate (``llm_input.reocr_exclusion``,
    #815): it is never downloaded nor sent to a vision pass; its skipped
    entry (reason ``raw_genotype_excluded``) goes to ``excluded``. Any other
    text source (``extract.TEXT_EXTS``: md / txt / csv / json) is its own text,
    not a scan, and is never a candidate either.

    ``log_names`` (the logs folder listing, #894): a document the runner
    would skip as handled before (``reocr.auto_selection_skip``, the runner's
    own rule) is left out here, so the caller's ``limit`` is filled with
    documents that will be read. Every document left out for one of these
    reasons is counted by reason in ``excluded_counts`` (counts only).

    ``exclude_ids`` (default selection only): the caller's own list of
    documents to leave out, dropped before the limit and counted as
    ``excluded_by_caller``. Only this patient's candidates are compared, so
    an id of another patient simply never matches (no existence oracle).

    ``local_reread`` (#1096, explicit ``document_ids`` only): a listed
    document whose sidecar is already a local-engine reading without ``[?]``
    (which ``needs_reocr`` never selects) is a candidate too, with reason
    ``reocr.LOCAL_REREAD``; ``run_reocr`` only ever keeps its new text as a
    candidate in logs, never rewrites it."""
    from oncofiles.curated import extract as extract_mod
    from oncofiles.curated import llm_input
    from oncofiles.curated.reocr import LOCAL_REREAD, auto_selection_skip, needs_reocr

    def drop(reason: str) -> None:
        if excluded_counts is not None:
            excluded_counts[reason] = excluded_counts.get(reason, 0) + 1

    out = []
    rows = sorted(
        await db.curated_reocr_candidates(patient_id=pid),
        key=lambda r: (r.get("category") != "labs", -(r.get("unverified_facts") or 0)),
    )
    for r in rows:
        meta = r["structured_metadata"]
        cur = meta.get("curated") or {}
        if document_ids and r["id"] not in document_ids:
            continue
        if not document_ids and only_with_facts and not r.get("unverified_facts"):
            continue
        if not document_ids and r["id"] in exclude_ids:
            drop("excluded_by_caller")
            continue  # the caller asked to leave it out of the default selection
        if reason := await llm_input.reocr_exclusion(db, pid, r):
            if excluded is not None:
                excluded.append(llm_input.skipped_entry(r, reason))
            drop(reason)
            continue  # raw genotype data: never re-OCR'd, never to a vision pass
        if (r.get("mime_type") or "").startswith(_NOT_OCR):
            drop("not_a_scan")
            continue  # exported or spreadsheet text, not a scan
        if extract_mod._ext(r.get("filename") or "") in extract_mod.TEXT_EXTS:
            drop("text_source")
            continue  # a text source is its own text, not a scan
        reasons = needs_reocr(meta, ["[?]"] if r["uncertain"] else [])
        if not reasons and local_reread and document_ids:
            reasons = [LOCAL_REREAD]  # #1096: an explicit word-level second look
        if not reasons or not cur.get("sidecar_id") or not r.get("gdrive_id"):
            continue
        if log_names is not None and (
            skip := auto_selection_skip(
                {"filename": r["filename"], "explicit": bool(document_ids)}, log_names
            )
        ):
            drop(skip)
            continue  # #894: the runner would skip it; it must not use up the limit
        out.append({
            "document_id": r["id"], "filename": r["filename"], "gdrive_id": r["gdrive_id"],
            "sidecar_id": cur["sidecar_id"], "mime": r.get("mime_type") or "",
            "engine": str(meta.get("ocr_engine") or meta.get("extraction") or ""),
            "reasons": reasons, "unverified_facts": r.get("unverified_facts") or 0,
            "category": r.get("category"), "explicit": bool(document_ids),
        })  # fmt: skip
    return out


async def _with_trusted_codes(db, pid: str, docs: list[dict]) -> list[dict]:
    """Each document with ``trusted_codes``: the codes of its active stored
    facts that are machine-verified, verified or corrected (#831). Under the
    Tesseract profile losing such a code still stops a rewrite. A failed
    lookup leaves ``None`` (unknown), which fails closed in ``reocr``."""
    try:
        found = await db.trusted_fact_codes(
            patient_id=pid, document_ids=[d["document_id"] for d in docs]
        )
    except Exception as exc:
        logger.warning("trusted fact lookup failed for %s: %s", pid[:8], type(exc).__name__)
        return [{**d, "trusted_codes": None} for d in docs]
    return [{**d, "trusted_codes": sorted(found.get(d["document_id"]) or ())} for d in docs]


async def _reocr_job(
    db, pid: str, docs: list[dict], *, dry_run: bool, passes: int,
    excluded: list[dict] | None = None,
) -> None:  # fmt: skip
    from oncofiles.cloud_guard import local_only
    from oncofiles.curated.facts_rules import Vocabulary
    from oncofiles.curated.reocr import run_reocr
    from oncofiles.server import _create_patient_clients

    job = _reocr_jobs[pid]
    # Persisted (#667): a deploy or restart turns this row 'interrupted' at
    # startup instead of the job silently vanishing with the process.
    row_id = await db.insert_curated_run(patient_id=pid, dry_run=dry_run, trigger="reocr")
    try:
        async with patient_lock(pid):  # never alongside a run or an index (#612)
            clients = await _create_patient_clients(db, pid)
            if not clients or clients[0] is None:
                raise RuntimeError("Drive not connected")
            gdrive, folder_id = clients[0], clients[3]
            vocab = Vocabulary.from_rows(await db.fact_code_vocabulary())
            docs = await _with_trusted_codes(db, pid, docs)  # under the lock: no index now
            from oncofiles import config
            from oncofiles.curated.drive_ops import DriveOps
            from oncofiles.curated.reocr import reread_isolated

            def _blocking():
                own = gdrive.dedicated_copy()
                try:
                    with local_only("curated re-OCR"), llm_usage.patient_scope(pid):
                        kwargs = dict(dry_run=dry_run, passes=passes, now=datetime.now(UTC),
                                      stop=_stopping.is_set, reader=reread_isolated,
                                      rss_limit_mb=config.REOCR_RSS_LIMIT_MB)  # fmt: skip
                        if dry_run:
                            return run_reocr(DriveOps(own), folder_id, docs, vocab, **kwargs)
                        with own.contract_writes():
                            return run_reocr(DriveOps(own), folder_id, docs, vocab, **kwargs)
                finally:
                    own.close()

            report = (await asyncio.to_thread(_blocking)).to_dict()
        # raw genotype data (#815): never read, listed as skipped in the report
        report["documents"] = [*(excluded or []), *report["documents"]]
        job.update(state="done", report=report)
        if not dry_run and any(d["result"] == "rewritten" for d in report["documents"]):
            job["index"] = await index_patient(db, pid)  # new sidecars → new facts
    except Exception as exc:
        logger.exception("curated re-OCR failed for %s", pid)
        job.update(state="failed", error=type(exc).__name__)
    finally:
        job["finished_at"] = datetime.now(UTC).isoformat()
        if job.get("pre_store"):  # the safety copy is part of the record (#573)
            job["report"] = {**(job.get("report") or {}), "pre_store": job["pre_store"]}
        try:
            await db.finish_curated_run(
                row_id, patient_id=pid,
                status="ok" if job.get("state") == "done" else "failed",
                message=job.get("error") or "", report=job.get("report") or {},
            )  # fmt: skip
        except Exception:
            logger.exception("could not persist the re-OCR job for %s", pid)
        await _audit_real_job(db, pid, job)


def _busy(pid: str) -> bool:
    return _reocr_jobs.get(pid, {}).get("state") == "running" or (
        pid in _runs and _runs[pid].get("state") == "running"
    )


def _running_job_kind(pid: str) -> str | None:
    """The kind of the patient's running job (a code: ``curated_run`` or the
    job's ``kind``), or None when nothing runs. Never a name or an id."""
    if pid in _runs and _runs[pid].get("state") == "running":
        return "curated_run"
    job = _reocr_jobs.get(pid) or {}
    if job.get("state") == "running":
        kind = str(job.get("kind") or "unknown")
        return kind if _STATUS_KIND_RE.match(kind) else "unknown"
    return None


def _public_job(pid: str) -> dict:
    return {k: v for k, v in _reocr_jobs[pid].items() if k != "task"}


# Dry runs leave no activity_log row (#573 infra review); they are only counted.
_dry_runs: dict[str, int] = {"reread": 0, "reocr": 0}


@contextlib.contextmanager
def _job_slot(pid: str, job: dict):
    """Hold the patient's job slot for ``job`` while its start prepares.

    Enter it with no await after the busy check. When the block ends without
    a started ``job["task"]`` (refused, failed or cancelled, #1700) the slot
    gets back what it held before; a started job keeps it.
    """
    previous = _reocr_jobs.get(pid)
    _reocr_jobs[pid] = job
    try:
        yield
    finally:
        if job.get("task") is None and _reocr_jobs.get(pid) is job:
            if previous is not None:
                _reocr_jobs[pid] = previous
            else:
                _reocr_jobs.pop(pid, None)


async def _launch(db, pid: str, job: dict, factory, *, dry_run: bool) -> dict:
    """Reserve the patient's job slot, make the pre-store copy for a real
    run, then start ``factory()`` in the background.

    The slot is reserved before any await, so two requests can never both
    start a job for one patient. A real run without a verified safety copy
    of the DB is refused and writes nothing (the slot is released).
    """
    if _busy(pid):
        return {"error": "busy"}
    job["state"] = "running"
    with _job_slot(pid, job):
        if dry_run:
            _dry_runs[job["kind"]] = _dry_runs.get(job["kind"], 0) + 1
        else:
            from oncofiles.pre_store import PreStoreError, make_copy

            try:
                job["pre_store"] = await asyncio.to_thread(make_copy, db, job["kind"])
            except Exception as exc:
                reason = str(exc) if isinstance(exc, PreStoreError) else type(exc).__name__
                logger.error("pre-store copy failed for %s (%s): job refused", pid[:8], reason)
                return {"error": "pre_store_failed", "error_type": type(exc).__name__}
        with llm_usage.patient_scope(pid):  # #1423: the task inherits the attribution
            job["task"] = asyncio.create_task(factory())
        return _public_job(pid)


async def _audit_real_job(db, pid: str, job: dict) -> None:
    """One activity_log row per REAL job (#573): who, which patient (#663:
    the resolved pid), ids, the pre-store copy and result counts. Counts
    only — never a value or evidence text."""
    if job.get("dry_run") is not False:
        return
    from collections import Counter

    from oncofiles.models import ActivityLogEntry

    kind = job.get("kind") or "reocr"
    docs = [d for d in (job.get("report") or {}).get("documents") or [] if isinstance(d, dict)]
    counts: dict = {"results": dict(Counter(str(d.get("result")) for d in docs))}
    for key in ("confirmed", "date_unconfirmed", "unconfirmed", "candidates"):
        if any(key in d for d in docs):
            counts[key] = sum(int(d.get(key) or 0) for d in docs)
    untrusted = Counter(r for d in docs for r in d.get("baseline_untrusted") or [])
    if untrusted:  # #831: reason codes muted by the Tesseract baseline profile
        counts["baseline_untrusted"] = dict(sorted(untrusted.items()))
        counts["profile_documents"] = sum(1 for d in docs if d.get("profile"))
    actor = str(job.get("actor") or "unknown")[:120]
    try:
        await db.insert_activity_log(
            ActivityLogEntry(
                patient_id=pid,
                session_id=f"curated-{kind}",
                agent_id=actor,
                tool_name="curated_reread_verify" if kind == "reread" else "curated_reocr",
                input_summary=json.dumps(
                    {
                        "by": actor,
                        "document_ids": [d.get("document_id") for d in job.get("documents") or []],
                        "dry_run": False,
                        "pre_store": job.get("pre_store"),
                        "started_at": job.get("started_at"),
                    }
                ),  # fmt: skip
                output_summary=json.dumps({"state": job.get("state"), **counts}),
                status="ok" if job.get("state") == "done" else "error",
                error_message=job.get("error"),
                tags=json.dumps(["curated", kind, "real", "pre-store"]),
            )
        )
    except Exception:
        logger.exception("could not write the activity_log row for a real %s job", kind)


async def _reocr_log_names(db, pid: str) -> list[str] | None:
    """The names in the patient's curated logs folder, listed once for a
    re-OCR plan (#894; a constant number of Drive reads, never per document).
    ``None`` when Drive is not connected or the listing fails (logged; the
    plan then falls back to the runner's own skip)."""
    from oncofiles.curated.drive_ops import DriveOps
    from oncofiles.curated.reocr import logs_listing
    from oncofiles.server import _create_patient_clients

    try:
        clients = await _create_patient_clients(db, pid)
        if not clients or clients[0] is None:
            return None
        gdrive, folder_id = clients[0], clients[3]

        def _blocking():
            own = gdrive.dedicated_copy()
            try:
                return logs_listing(DriveOps(own), folder_id)[1]
            finally:
                own.close()

        return await asyncio.to_thread(_blocking)
    except Exception as exc:
        logger.warning("re-OCR plan: logs listing failed for %s: %s", pid[:8], type(exc).__name__)
        return None


REOCR_DEFAULT_LIMIT = 3  # documents picked when no document_ids are given
REOCR_MAX_DOCS = 10  # explicit document_ids per call, as the other explicit-id tools
REOCR_MAX_EXCLUDE = 50  # exclude_ids per call (default selection only)


async def start_reocr(
    db,
    pid: str,
    *,
    dry_run: bool = True,
    limit: int | None = None,
    document_ids: list[int] | None = None,
    passes: int = 2,
    only_with_facts: bool = True,
    actor: str = "mcp",
    exclude_ids: list[int] | None = None,
    local_reread: bool = False,
) -> dict:
    """Start a re-OCR job in the background (#660). Shared by the MCP tool and
    the admin dashboard API (#573); the caller has already resolved ``pid``.
    A real run first makes a verified safety copy of the DB (``pre_store``).

    ``limit`` defaults to ``REOCR_DEFAULT_LIMIT`` without ids and to
    ``len(document_ids)`` with them; explicit ids are never truncated
    silently: more than ``REOCR_MAX_DOCS`` ids, or a ``limit`` below their
    count, is refused with an error.

    ``exclude_ids`` (at most ``REOCR_MAX_EXCLUDE``) applies only to the
    default selection: those documents are dropped before the limit and
    counted as ``excluded_by_caller``; combined with ``document_ids`` it is
    refused. Ids that are not this patient's candidates are ignored.

    ``local_reread`` (#1096): also read listed local-engine sidecars without
    ``[?]``; needs ``document_ids`` (refused without), candidate only."""
    if local_reread and not document_ids:
        return {"error": "missing_field", "param": "document_ids"}
    if exclude_ids:
        if document_ids:
            return {"error": "invalid_input", "param": "exclude_ids"}
        if len(exclude_ids) > REOCR_MAX_EXCLUDE:
            return {"error": "too_many", "param": "exclude_ids",
                    "max": REOCR_MAX_EXCLUDE, "got": len(exclude_ids)}  # fmt: skip
    if document_ids:
        if len(document_ids) > REOCR_MAX_DOCS:
            return {"error": "too_many", "param": "document_ids",
                    "max": REOCR_MAX_DOCS, "got": len(document_ids)}  # fmt: skip
        if limit is None:
            limit = len(document_ids)
        elif limit < len(document_ids):
            return {"error": "invalid_input", "param": "limit",
                    "got": limit, "min": len(document_ids)}  # fmt: skip
    elif limit is None:
        limit = REOCR_DEFAULT_LIMIT
    if _busy(pid):
        return {"error": "busy"}
    excluded: list[dict] = []
    counts: dict[str, int] = {}
    # #894: the default selection drops what the runner would skip BEFORE the
    # limit; that needs the logs folder, listed once here (explicit ids: the
    # runner reads them again anyway, so no listing and no change)
    log_names = None if document_ids else await _reocr_log_names(db, pid)
    targets = await _reocr_targets(
        db, pid, document_ids, only_with_facts=only_with_facts, excluded=excluded,
        log_names=log_names, excluded_counts=counts, exclude_ids=set(exclude_ids or ()),
        local_reread=local_reread,
    )  # fmt: skip
    plan: dict = {"excluded_before_limit": dict(sorted(counts.items()))}
    if not document_ids and log_names is None:
        plan["logs_listing"] = "unavailable"  # the runner still skips handled documents
    docs = targets[: max(0, min(limit, 25))]
    if not docs:
        out: dict = {"status": "nothing to do", "candidates": len(targets), **plan}
        if excluded:
            out["skipped"] = excluded
        return out
    job = {
        "state": "running", "kind": "reocr", "dry_run": dry_run, "passes": passes,
        "started_at": datetime.now(UTC).isoformat(), "candidates": len(targets),
        "actor": actor, "skipped": excluded, **plan,
        "documents": [
            {k: d[k] for k in ("document_id", "filename", "category", "reasons",
                               "unverified_facts")}
            for d in docs
        ],
    }  # fmt: skip
    return await _launch(
        db, pid, job,
        lambda: _reocr_job(db, pid, docs, dry_run=dry_run, passes=passes,
                           **({"excluded": excluded} if excluded else {})),
        dry_run=dry_run,
    )  # fmt: skip


async def curated_reocr(
    ctx: Context,
    patient_slug: str | None = None,
    dry_run: bool = True,
    limit: int | None = None,
    document_ids: list[int] | None = None,
    passes: int = 2,
    only_with_facts: bool = True,
    exclude_ids: list[int] | None = None,
    local_reread: bool = False,
) -> str:
    """Read uncertain documents again with the LOCAL model (#660): Cowork-era
    transcriptions and pages with [?]. Two vision passes with high reasoning at
    two resolutions (a PDF text layer is used as-is); digits are accepted only
    where both passes agree. Dry run (default) writes nothing and previews how
    many values would become machine-verified. A real run backs the old sidecar
    up to the logs folder, then updates it in place, then re-indexes. When the
    new text would lose something (result ``review``) the sidecar is left as it
    is and the new text is kept next to it in the logs folder
    (``_reocr-candidate-…``, its Drive id in ``candidate``); an admin can
    promote it with curated_restore_sidecar. Runs in the background; poll
    curated_reocr_status. Slow: minutes per page.
    When the OLD sidecar was written by Tesseract (``ocr_engine: tesseract…``)
    the entry has ``profile: tesseract_baseline``: numbers, lab values and words
    only the old text had are listed as ``baseline_untrusted`` and do not stop
    the rewrite; a lost lab value that has a machine-verified, verified or
    corrected stored fact, lost dates, a shrunk text, a near-empty page that has ink on
    the scan (a blank back side is fine) or too many uncertain numbers still
    do. curated_promote_candidates applies the same rules to candidates kept
    earlier.
    By default only documents with unverified facts are chosen, most first
    (only_with_facts=false: every Cowork-era or uncertain document).
    ``limit``: without ``document_ids`` the number of documents picked
    (default 3). With ``document_ids`` every id is processed (``limit``
    defaults to their count); at most 10 ids per call, and a ``limit``
    smaller than the number of ids is refused, never silently truncated.
    ``exclude_ids`` (at most 50): only without ``document_ids`` (both together
    are refused). Those documents are left out of the default selection
    before ``limit`` is applied, so the limit is filled with other documents;
    the plan counts them in ``excluded_before_limit.excluded_by_caller``.
    Ids that are not this patient's candidates are ignored.
    ``local_reread`` (#1096, only with ``document_ids``): also read listed
    documents whose sidecar is already a local-model reading without [?]
    (word-level misreads the number guards cannot see). Such a document is
    never rewritten: its new text is always kept as a candidate in logs
    (review reason ``local_reread_candidate``), for a person to compare and
    promote with curated_restore_sidecar.
    """
    pid = await _resolve_patient_id(patient_slug, ctx)
    out = await start_reocr(
        _get_db(ctx), pid, dry_run=dry_run, limit=limit, document_ids=document_ids,
        passes=passes, only_with_facts=only_with_facts, exclude_ids=exclude_ids,
        local_reread=local_reread,
    )  # fmt: skip
    return json.dumps(out, ensure_ascii=False)


def _reread_parallel() -> int:
    """Concurrent vision passes for the next re-read (#593): at most
    REOCR_PARALLEL_PASSES, and only 1 while another patient's re-OCR or
    re-read job runs, so re-reads never hold more than 3 LM Studio slots
    (2 jobs x 1, or 1 job x 2); the 4th slot stays for curation and users."""
    from oncofiles import config

    running = sum(1 for j in _reocr_jobs.values() if j.get("state") == "running")
    return max(1, min(int(config.REOCR_PARALLEL_PASSES), 2 if running <= 1 else 1))


from oncofiles.curated.facts_rules import INLINE_CATEGORIES as _REPORT_LIKE  # noqa: E402


def _reread_one(drive, d: dict, old: list[dict], vocab, *, fingerprint: bool = False) -> dict:
    """Blocking. Re-read one document locally and assess its Cowork-era facts
    (#678). Reads Drive only; never writes. Returns counts and the result;
    with ``fingerprint`` also the masked shape of the re-read text (#712)."""
    import hashlib

    from oncofiles.curated import reocr
    from oncofiles.curated import reread_verify as rv
    from oncofiles.curated.facts_rules import extract_lab_facts
    from oncofiles.curated.reocr import reread_isolated

    res = {"document_id": d["id"], "confirmed": 0, "date_unconfirmed": 0, "unconfirmed": 0,
           "candidates": 0, "result": "previewed"}  # fmt: skip
    cur = (d.get("structured_metadata") or {}).get("curated") or {}
    from oncofiles.curated import drive_ops

    try:
        raw_side = drive.download_capped(
            cur.get("sidecar_id") or "", max_bytes=drive_ops.MAX_SIDECAR_BYTES
        )
        source = reocr.read_source(drive, d["gdrive_id"])
    except drive_ops.DownloadTooLargeError:  # never read; the job goes on
        return {**res, "result": "skipped", "error": "file_too_large"}
    from oncofiles.curated.fact_review_journal import content_sha

    # #1052: the journal line is not part of the re-read key (as in the index)
    sha, md5 = content_sha(raw_side), hashlib.md5(source).hexdigest()  # noqa: S324
    if not cur.get("sidecar_sha") or sha != cur.get("sidecar_sha"):
        return {**res, "result": "skipped", "error": "index_stale", "changed": "sidecar"}
    if cur.get("source_md5") and md5 != cur.get("source_md5"):
        return {**res, "result": "skipped", "error": "index_stale", "changed": "source"}
    from oncofiles import config
    from oncofiles.curated.indexer import parse_sidecar

    _, old_pages = parse_sidecar(raw_side.decode("utf-8", errors="replace"))
    # #593 adaptive: a second pass only on pages a confirmable value can be on
    # (the same page rule ``assess`` applies below); never narrower
    wanted = (
        rv.pages_with_candidates(old, old_page_count=len(old_pages))
        if config.REOCR_PASSES_MODE == "adaptive"
        else None
    )
    rr = reread_isolated(d["filename"], source, d.get("mime_type") or "", passes=2,
                         doc_ref=d["id"], parallel=_reread_parallel(),
                         second_pass_pages=wanted, purpose="reread")  # fmt: skip
    # #800: per-pass LLM usage (counts only), also for a failed read
    summary, _ = reocr.report_usage(d["id"], getattr(rr, "llm_passes", None) or [])
    res.update(summary)  # never raises; job-level warnings come from truncated_passes
    if rr.error:
        return {**res, "result": "failed", "error": "internal"}
    if not any(p.strip() for p in rr.pages):
        return {**res, "result": "failed", "error": "no_text"}
    day = str(d.get("document_date") or "")[:10] or None
    day = _lendable_day(d.get("structured_metadata"), day)
    new, _ = extract_lab_facts(rr.pages, vocab, report_date=day,
                               inline=d.get("category") in _REPORT_LIKE)  # fmt: skip
    assessment = rv.assess(old, new, rr.pages, old_page_count=len(old_pages))
    res.update({k: len(v) for k, v in assessment.items()}, seconds=rr.seconds,
               parallel=rr.parallel, pages=len(rr.pages), method=rr.method,
               dpi=rr.dpi, passes_per_page=rr.passes_per_page,
               skipped_second_pass_pages=rr.skipped_second_pass_pages,
               diagnostics=rv.diagnostics(old, new, old_page_count=len(old_pages)),
               candidates=sum(len(v) for v in assessment.values()),
               engine=rr.engine, sidecar_sha=sha, source_md5=cur.get("source_md5") or md5,
               stored=rv.result_keys(assessment, {f["id"]: f for f in old},
                                     method=rr.method))  # fmt: skip
    if fingerprint:
        res["fingerprint"] = rv.fingerprint(rr.pages, vocab)
    return res


async def _reread_job(
    db, pid: str, docs: list[dict], *, dry_run: bool, fingerprint: bool = False,
    excluded: list[dict] | None = None,
) -> None:  # fmt: skip
    from oncofiles import config
    from oncofiles.cloud_guard import local_only
    from oncofiles.curated.drive_ops import DriveOps
    from oncofiles.curated.facts_rules import Vocabulary
    from oncofiles.curated.reread_verify import loads
    from oncofiles.memory import get_rss_mb
    from oncofiles.server import _create_patient_clients

    job = _reocr_jobs[pid]
    row_id = await db.insert_curated_run(patient_id=pid, dry_run=dry_run, trigger="reread")
    report: list[dict] = list(excluded or [])  # raw genotype data (#815): skipped, never read
    try:
        async with patient_lock(pid):
            clients = await _create_patient_clients(db, pid)
            if not clients or clients[0] is None:
                raise RuntimeError("Drive not connected")
            gdrive = clients[0]
            vocab = Vocabulary.from_rows(await db.fact_code_vocabulary())
            rows = await db.fact_verification_rows(patient_id=pid)
            for d in docs:
                if _stopping.is_set():
                    report.append(
                        {"document_id": d["id"], "result": "skipped", "error": "stopping"}
                    )
                    continue
                if (rss := get_rss_mb()) > config.REOCR_RSS_LIMIT_MB:
                    report.append({"document_id": d["id"], "result": "skipped",
                                   "error": "rss_limit", "rss_mb": round(rss)})  # fmt: skip
                    continue
                old = [{**r, "meta": loads(r.get("metadata_json"))} for r in rows
                       if r["source_document_id"] == d["id"]]  # fmt: skip

                def _blocking(d=d, old=old):
                    own = gdrive.dedicated_copy()
                    try:
                        with (
                            local_only("curated verify-only re-read"),
                            llm_usage.patient_scope(pid),
                        ):
                            return _reread_one(
                                DriveOps(own), d, old, vocab, fingerprint=fingerprint and dry_run
                            )
                    finally:
                        own.close()

                t0 = time.monotonic()
                try:
                    res = await asyncio.to_thread(_blocking)
                except Exception as exc:
                    logger.exception("re-read of doc %s failed", d["id"])
                    res = {"document_id": d["id"], "result": "failed", "error": "internal",
                           "error_type": type(exc).__name__}  # fmt: skip
                res["seconds"] = round(time.monotonic() - t0, 1)
                stored = res.pop("stored", None)
                if not dry_run and stored and res["result"] == "previewed":
                    await db.insert_fact_reread(
                        patient_id=pid, document_id=d["id"], sidecar_sha=res.pop("sidecar_sha"),
                        source_md5=res.pop("source_md5"), engine=res.get("engine") or "",
                        result=stored,
                    )  # fmt: skip
                    res["result"] = "stored"
                res.pop("sidecar_sha", None), res.pop("source_md5", None)
                report.append(res)
            if not dry_run and any(r.get("result") == "stored" for r in report):
                job["verification"] = await _corroborate_and_measure(db, pid)
        from oncofiles.curated.reocr import truncation_warnings

        # #800: a pass cut off at its budget is a warning, never a silent pass
        try:
            warnings = [
                w
                for r in report
                for w in truncation_warnings(r["document_id"], r.get("truncated_passes") or [])
            ]
        except Exception as exc:  # reporting never fails the job
            logger.warning("re-read usage warnings failed: %s", type(exc).__name__)
            warnings = []
        job.update(
            state="done", report={"dry_run": dry_run, "documents": report, "warnings": warnings}
        )
    except Exception as exc:
        logger.exception("verify-only re-read failed for %s", pid)
        job.update(state="failed", error=type(exc).__name__)
    finally:
        job["finished_at"] = datetime.now(UTC).isoformat()
        if job.get("pre_store"):  # the safety copy is part of the record (#573)
            job["report"] = {**(job.get("report") or {}), "pre_store": job["pre_store"]}
        try:
            await db.finish_curated_run(
                row_id, patient_id=pid,
                status="ok" if job.get("state") == "done" else "failed",
                message=job.get("error") or "", report=_without_fingerprints(job.get("report")),
            )  # fmt: skip
        except Exception:
            logger.exception("could not persist the re-read job for %s", pid)
        await _audit_real_job(db, pid, job)


async def start_reread(
    db,
    pid: str,
    document_ids: list[int],
    *,
    dry_run: bool = True,
    actor: str = "mcp",
    fingerprint: bool = False,
) -> dict:
    """Start a verify-only re-read in the background (#678). Shared by the MCP
    tool and the admin dashboard API (#573); the caller has resolved ``pid``.
    Explicit ids only, max 10; ids of another patient are ignored. A real
    run first makes a verified safety copy of the DB (``pre_store``)."""
    ids = list(dict.fromkeys(int(i) for i in (document_ids or [])))[:10]
    if not ids:
        return {"error": "missing_field", "param": "document_ids"}
    if _busy(pid):
        return {"error": "busy"}
    from oncofiles.curated import llm_input

    docs, excluded = [], []
    for r in await db.curated_reocr_candidates(patient_id=pid):
        if r["id"] not in ids:
            continue
        if reason := await llm_input.reocr_exclusion(db, pid, r):  # #815: never re-read
            excluded.append(llm_input.skipped_entry(r, reason))
        else:
            docs.append(r)
    if not docs:
        return {"status": "nothing to do", **({"skipped": excluded} if excluded else {})}
    job = {
        "state": "running", "kind": "reread", "dry_run": dry_run,
        "started_at": datetime.now(UTC).isoformat(), "actor": actor, "skipped": excluded,
        "documents": [{"document_id": d["id"], "filename": d["filename"],
                       "category": d.get("category")} for d in docs],
    }  # fmt: skip
    return await _launch(
        db, pid, job,
        lambda: _reread_job(db, pid, docs, dry_run=dry_run, fingerprint=fingerprint and dry_run,
                            **({"excluded": excluded} if excluded else {})),
        dry_run=dry_run,
    )  # fmt: skip


def _without_fingerprints(report: dict | None) -> dict:
    """The persisted copy of a re-read report: fingerprints stay in memory only."""
    if not report:
        return {}
    docs = [{k: v for k, v in d.items() if k != "fingerprint"}
            for d in report.get("documents") or []]  # fmt: skip
    return {**report, "documents": docs}


async def curated_reread_verify(
    ctx: Context,
    document_ids: list[int],
    patient_slug: str | None = None,
    dry_run: bool = True,
    fingerprint: bool = False,
) -> str:
    """Confirm Cowork-era values by a LOCAL re-read, without rewriting anything (#678).

    Reads each listed document again with the local model (two passes) and
    parses it with the same rules. A Cowork-era value loses its ``cowork_ocr``
    reason only when the re-read shows the same code and value on the same
    page (as often as the old text) and its date is printed there too;
    otherwise it stays unverified (``date_unconfirmed`` when only the date is
    missing). Nothing is written to Drive. Dry run (default) only reports
    counts. Explicit ``document_ids`` only (max 10). Runs in the background;
    poll curated_reocr_status. Slow: minutes per page.

    Args:
        fingerprint: Dry run only. Each document's report also carries the
            masked shape of the NEW re-read text (digits → 9, words → a's
            except lab codes, aliases and units; max 80 lines, plus line and
            separator counts), to diagnose a layout the parser misses (#712).
            Kept in memory for curated_reocr_status, never stored.
    """
    if fingerprint and not dry_run:
        return json.dumps({"error": "override_on_write", "param": "fingerprint"})
    pid = await _resolve_patient_id(patient_slug, ctx)
    out = await start_reread(
        _get_db(ctx), pid, document_ids, dry_run=dry_run, fingerprint=fingerprint
    )
    return json.dumps(out, ensure_ascii=False)


# ── dry re-OCR compare (#883) ───────────────────────────────────────────

COMPARE_KIND = "reocr_compare"


async def _compare_targets(db, pid: str, ids: list[int]) -> tuple[list[dict], list[dict]]:
    """The listed curated documents of this patient that have a
    vision-readable source and a sidecar, and a skipped entry for each other
    id (ids and reason codes only). No target filter otherwise: unlike
    ``_reocr_targets`` a document need not be Cowork-era nor hold ``[?]``.
    An id of another patient is ``not_found``, like an id that does not exist."""
    from oncofiles.curated import extract as extract_mod
    from oncofiles.curated import llm_input

    rows = {r["id"]: r for r in await db.curated_reocr_candidates(patient_id=pid)}
    docs, skipped = [], []
    for i in ids:
        r = rows.get(i)
        if r is None:
            skipped.append({"document_id": i, "result": "skipped", "error": "not_found"})
            continue
        cur = (r.get("structured_metadata") or {}).get("curated") or {}
        if reason := await llm_input.reocr_exclusion(db, pid, r):  # #815: never read
            skipped.append(llm_input.skipped_entry(r, reason))
        elif (r.get("mime_type") or "").startswith(_NOT_OCR) or (
            extract_mod._ext(r.get("filename") or "") in extract_mod.TEXT_EXTS
        ):
            skipped.append(llm_input.skipped_entry(r, "not_a_scan"))
        elif not cur.get("sidecar_id") or not r.get("gdrive_id"):
            skipped.append(llm_input.skipped_entry(r, "no_sidecar"))
        else:
            docs.append(r)
    return docs, skipped


async def _reocr_compare_job(
    db, pid: str, docs: list[dict], counts: dict[int, dict[str, int]], skipped: list[dict],
    *, model: str | None = None, reasoning_marker: str | None = None,
    ocr_prompt: str | None = None, second_pass_model: str | None = None,
) -> None:  # fmt: skip
    """Background part of ``curated_reocr_compare``. Writes NOTHING: no Drive
    (two downloads per document), no DB row (not even a run row), no index.
    One document and one vision call at a time: one LM Studio slot.
    ``model`` / ``reasoning_marker`` ("on" | "off", #1044) / ``ocr_prompt``
    ("plain", #1059) / ``second_pass_model`` (#1076): the validated per-job
    overrides, passed explicitly per call."""
    from oncofiles import config
    from oncofiles.cloud_guard import local_only
    from oncofiles.curated import reocr_compare
    from oncofiles.curated.drive_ops import DriveOps
    from oncofiles.curated.facts_rules import Vocabulary
    from oncofiles.memory import get_rss_mb
    from oncofiles.server import _create_patient_clients

    job = _reocr_jobs[pid]
    report: list[dict] = []
    warnings: list[dict] = []
    try:
        clients = await _create_patient_clients(db, pid)
        if not clients or clients[0] is None:
            raise RuntimeError("Drive not connected")
        gdrive = clients[0]
        vocab = Vocabulary.from_rows(await db.fact_code_vocabulary())
        for d in docs:
            stored = counts.get(d["id"]) or {}
            base = {"document_id": d["id"], "category": d.get("category"),
                    "machine_facts": stored.get("machine", 0),
                    "unverified_facts": stored.get("unverified", 0)}  # fmt: skip
            if _stopping.is_set():
                report.append({**base, "result": "skipped", "error": "stopping"})
                continue
            if (rss := get_rss_mb()) > config.REOCR_RSS_LIMIT_MB:
                report.append({**base, "result": "skipped", "error": "rss_limit",
                               "rss_mb": round(rss)})  # fmt: skip
                continue

            def _blocking(d=d):
                own = gdrive.dedicated_copy()
                try:
                    with local_only("curated re-OCR compare"), llm_usage.patient_scope(pid):
                        return reocr_compare.compare_one(
                            DriveOps(own), d, vocab, parallel=1, model=model,
                            **({"reasoning_marker": reasoning_marker == "on"}
                               if reasoning_marker is not None else {}),
                            **({"ocr_prompt": ocr_prompt} if ocr_prompt is not None else {}),
                            **({"second_pass_model": second_pass_model}
                               if second_pass_model is not None else {}),
                        )  # fmt: skip
                finally:
                    own.close()

            t0 = time.monotonic()
            try:
                res = await asyncio.to_thread(_blocking)
            except Exception as exc:
                logger.exception("re-OCR compare of doc %s failed", d["id"])
                res = {"document_id": d["id"], "result": "failed", "error": "internal",
                       "error_type": type(exc).__name__}  # fmt: skip
            warnings += res.pop("warnings", None) or []
            report.append({**base, **res, "job_seconds": round(time.monotonic() - t0, 1)})
        done = [r for r in report if r.get("result") == "compared"]
        totals = {k: sum(r["totals"][k] for r in done) for k in reocr_compare.PAGE_KEYS}
        for k in ("agree", "value_differs", "missing_in_new", "missing_in_today"):
            totals[f"facts_{k}"] = sum(r["facts"][k] for r in done)
        # the check-reader fallback (counts only): pages read, pages that fell back
        totals["check_pages"] = sum((r.get("check") or {}).get("pages", 0) for r in done)
        totals["check_fallback_pages"] = sum(
            (r.get("check") or {}).get("fallback_pages", 0) for r in done
        )
        job.update(state="done", report={
            "dry_run": True,
            "settings": _compare_settings(model, reasoning_marker, ocr_prompt, second_pass_model),
            "compared": len(done),
            # #1168: how many compared documents had a summary as today's sidecar
            "baselines": {
                kind: sum(r.get("baseline") == kind for r in done)
                for kind in ("transcription", "summary")
            },
            "totals": totals, "warnings": warnings, "documents": [*report, *skipped],
        })  # fmt: skip
    except Exception as exc:
        logger.exception("re-OCR compare failed for %s", pid)
        job.update(state="failed", error=type(exc).__name__,
                   report={"dry_run": True,
                           "settings": _compare_settings(model, reasoning_marker,
                                                         ocr_prompt, second_pass_model),
                           "documents": [*report, *skipped]})  # fmt: skip
    finally:
        job["finished_at"] = datetime.now(UTC).isoformat()


def _compare_settings(
    model: str | None,
    reasoning_marker: str | None = None,
    ocr_prompt: str | None = None,
    second_pass_model: str | None = None,
) -> dict:
    """The compare's EFFECTIVE settings and its per-job overrides (ids and
    codes only, #1059): ``model``; ``reasoning_marker`` "on" | "off" (never
    None: without an override it is what the passes send under the configured
    ``ocr_mode``); ``ocr_prompt`` "plain" | "production"; ``second_pass_model``
    (#1076) only when the job set it, so a report without it is unchanged.
    ``overrides`` holds only what the job set."""
    from oncofiles.curated import llm, reocr

    overrides: dict = {"model": model} if model is not None else {}
    if reasoning_marker is None:
        marker = reocr.pass_marker()
    else:
        overrides["reasoning_marker"] = marker = reasoning_marker
    if ocr_prompt is not None:
        overrides["ocr_prompt"] = ocr_prompt
    out = {"model": model or llm.model_for("reocr_pass"), "reasoning_marker": marker,
           "ocr_prompt": ocr_prompt or "production"}  # fmt: skip
    if second_pass_model is not None:
        out["second_pass_model"] = overrides["second_pass_model"] = second_pass_model
    elif (check := llm.routed_model("ocr_check")) is not None:
        out["second_pass_model"] = check  # #1162: the production second reader (env)
    return {**out, "overrides": overrides}


async def start_reocr_compare(
    db, pid: str, document_ids: list[int], *, actor: str = "mcp", model: str | None = None,
    reasoning_marker: str | None = None, ocr_prompt: str | None = None,
    second_pass_model: str | None = None,
) -> dict:  # fmt: skip
    """Start a dry re-OCR compare (#883) in the background; ``pid`` is resolved.
    Explicit ids only, at most ``COMPARE_MAX_DOCS``; more is refused, not cut.
    ``model``: a per-job LM Studio model for every call of the read (benching
    a separate OCR model), validated and checked ``loaded`` exactly like the
    scorecards' override before any job, slot or Drive call.
    ``reasoning_marker`` ("on" | "off" | None, #1044): the per-job #770 marker
    A/B, validated like the extractors' override before anything starts.
    Since the #1044 switch "on" = production's OCR request (thinking off +
    marker), "off" = the pre-switch request, None = production as configured
    (``LOCAL_LLM_OCR_REASONING_MARKER``).
    ``ocr_prompt`` ("plain" | None, #1059): the minimal transcription prompt
    for specialised OCR models (orientation skipped), validated here before
    anything starts; None = the production OCR request.
    ``second_pass_model`` (#1076): another model for pass 2 only, validated
    and checked exactly like ``model`` before any job, slot or document
    lookup; None = pass 2 uses the pass-1 model."""
    from oncofiles.curated import llm, llm_extract_call, reocr
    from oncofiles.curated.reocr_compare import COMPARE_MAX_DOCS

    if llm.model_override_error(model, None):
        return {"error": "invalid_value", "param": "model"}
    if llm.model_override_error(second_pass_model, None):
        return {"error": "invalid_value", "param": "second_pass_model"}
    if reocr.ocr_prompt_error(ocr_prompt):
        return {"error": "invalid_value", "param": "ocr_prompt"}
    try:
        llm_extract_call.validate_overrides(reasoning_marker=reasoning_marker)
    except ValueError:
        return {"error": "invalid_value", "param": "reasoning_marker"}
    ids = list(dict.fromkeys(int(i) for i in (document_ids or [])))
    if not ids:
        return {"error": "missing_field", "param": "document_ids"}
    if len(ids) > COMPARE_MAX_DOCS:
        return {"error": "too_many", "param": "document_ids", "max": COMPARE_MAX_DOCS,
                "got": len(ids)}  # fmt: skip
    if not llm.configured():
        return {"error": "local_model_not_configured"}
    if refused := await _model_override_refusal(model):
        return refused
    if refused := await _model_override_refusal(second_pass_model):
        return {**refused, "field": "second_pass_model"}
    if _busy(pid) or run_block_reason(pid):
        return {"error": "busy"}
    docs, skipped = await _compare_targets(db, pid, ids)
    if not docs:
        return {"status": "nothing to do", **({"skipped": skipped} if skipped else {})}
    counts = await db.active_fact_counts(patient_id=pid, document_ids=[d["id"] for d in docs])
    # most machine facts first: the order of the audit (#883)
    docs.sort(key=lambda d: (-(counts.get(d["id"]) or {}).get("machine", 0), d["id"]))
    job = {
        "state": "running", "kind": COMPARE_KIND, "dry_run": True, "passes": 2,
        "started_at": datetime.now(UTC).isoformat(), "actor": actor, "skipped": skipped,
        **_compare_settings(model, reasoning_marker, ocr_prompt, second_pass_model),
        "documents": [{"document_id": d["id"], "category": d.get("category"),
                       "machine_facts": (counts.get(d["id"]) or {}).get("machine", 0)}
                      for d in docs],
    }  # fmt: skip
    return await _launch(
        db, pid, job,
        lambda: _reocr_compare_job(db, pid, docs, counts, skipped, model=model,
                                   reasoning_marker=reasoning_marker, ocr_prompt=ocr_prompt,
                                   second_pass_model=second_pass_model),
        dry_run=True,
    )  # fmt: skip


async def curated_reocr_compare(
    ctx: Context,
    document_ids: list[int],
    patient_slug: str | None = None,
    model: str | None = None,
    reasoning_marker: str | None = None,
    ocr_prompt: str | None = None,
    second_pass_model: str | None = None,
) -> str:
    """Dry audit of re-OCR'd sidecars (#883): read again, compare, write nothing.

    For each listed curated document (any with a vision-readable source and a
    sidecar; it need not be Cowork-era nor hold [?]) the LOCAL model reads the
    original source again exactly like a re-OCR (pass 1 on the whole page,
    pass 2 as two independent halves, reconciled), and the result is compared
    with TODAY's sidecar page by page: numbers of today's sidecar confirmed
    by the new reading / not found / found only on a [?] line, numbers only in
    the new reading, dates the same, and lab facts per code and day (agree,
    value differs, missing on either side; codes and counts, never values).
    Each document also carries its per-pass usage records and its active
    machine/unverified fact counts; documents run in that order (most machine
    facts first). Writes nothing: no Drive, no DB, no backup, no candidate,
    no index. Explicit ``document_ids`` only (max 10, more is refused).
    Refused while another run or job is active for the patient. Runs in the
    background (one LM Studio slot); poll curated_reocr_status. Slow:
    minutes per page.
    Admin-only (it spends the shared local model on an audit), and
    ``patient_slug`` is required: there is no implicit patient.

    Args:
        document_ids: curated documents (explicit ids, at most 10).
        patient_slug: the patient (required).
        model: model id (LiteLLM alias) for this job only, to bench a separate OCR
            model through the same path (1-200 of ``A-Za-z0-9._:/@-``); null
            = LOCAL_LLM_MODEL. Every call of the read uses it (orientation
            question, both passes, the second-pass halves, the near-empty
            retry). Refused (``model_not_allowed``) unless it is in the
            LiteLLM model list of this key (``/models``, the infra allowlist;
            ``model_state_unknown`` when that list is unavailable). Echoed
            in the report's ``settings``.
        reasoning_marker: "on" | "off" | null, for this job only (#1044):
            the #770 reasoning-marker A/B. "on" sends the marker and
            thinking off on every call of the read (both passes, the
            halves, the probe readings, the orientation question): the
            production OCR request since the #1044 switch; "off" reproduces
            the pre-switch requests (no marker; passes per REOCR_THINKING,
            the orientation question thinking off); the near-empty retry
            keeps its own thinking-off marker either way. null = production
            as configured. ``settings.reasoning_marker`` always shows the
            effective value ("on" / "off"); ``settings.overrides`` shows
            whether the job set it. Also in the usage records when set.
        ocr_prompt: "plain" | null, for this job only (#1059). "plain" sends
            a minimal "Transcribe this page as plain text / markdown. Output
            only the text." request (system message and text before the
            image) on every transcription call (both passes, the second-pass
            halves, the near-empty retry), for specialised OCR models
            (GLM-OCR, PaddleOCR-VL, dots.ocr, DeepSeek-OCR, olmOCR) used
            through ``model``; the orientation question is skipped and the
            page is read as rendered (``rotation_source`` / orientation
            ``by_source``: ``skipped_plain``). The comparison counters are
            the same code. "stamp" = the production request with the
            turned-stamp rule (``LOCAL_LLM_OCR_STAMP_MARKER``): a stamp,
            signature, logo or code at an angle is ``[rotated stamp]``, never
            a review; the report's ``vision`` counts show the effect before
            the env is switched on. "handwriting" (#1096) = the production
            request with the strict handwriting rule
            (``LOCAL_LLM_OCR_STRICT_HANDWRITING``): only a page whose main
            text is handwritten is flagged, and a long readable flagged page
            is set apart as doubtful; the report's ``vision`` has
            ``handwritten_flagged_pages`` / ``handwritten_doubtful_pages``.
            "stamp+handwriting" = both rules. #1516: "script" = the script
            rule (a word only in its own alphabet), "script-retry" = a pass-1
            page with a word mixing scripts is read once more by the same
            model (``words.script_retry_pages`` / ``script_mixed_before`` /
            ``script_mixed_after`` / ``script_seconds``),
            "script+script-retry" = both. null = the production
            structured OCR request. Echoed in ``settings.ocr_prompt``. Every
            report also carries ``words`` (#1096): ``word_flag_lines`` = lines
            the two-pass word-level agreement (``REOCR_WORD_AGREEMENT``)
            marks or would mark, ``word_overlap`` with today's sidecar, and
            ``mixed_script_words_today`` / ``_new`` (#1516: words mixing
            scripts, e.g. a Cyrillic look-alike letter in a Latin word).
        second_pass_model: model id (LiteLLM alias) for pass 2 only, this job
            only (#1076): the second-pass halves (or the whole page with
            REOCR_SECOND_PASS_TILES=1) are read by this other model with the
            plain transcription prompt and no system message, so the two-pass
            guard compares two different readers. Pass 1, the orientation
            question and the near-empty retry keep the pass-1 model. Checked
            like ``model``; echoed in ``settings.second_pass_model``; pass-2
            usage records carry it as ``model``. null = pass 2 uses the
            pass-1 model (production).
    """
    from oncofiles.tools._helpers import _require_admin_or_raise

    try:
        _require_admin_or_raise("curated_reocr_compare")
    except ValueError:
        return json.dumps({"error": "forbidden"})
    if not (patient_slug or "").strip():
        return json.dumps({"error": "patient_slug_required"})
    pid = await _resolve_patient_id(patient_slug, ctx)
    out = await start_reocr_compare(_get_db(ctx), pid, document_ids, model=model,
                                    reasoning_marker=reasoning_marker,
                                    ocr_prompt=ocr_prompt,
                                    second_pass_model=second_pass_model)  # fmt: skip
    return json.dumps(out, ensure_ascii=False)


_STATUS_KIND_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
# kinds whose DB row (curated_runs.trigger) the status may fall back to (#667)
_DB_STATUS_KINDS = ("reocr", "reread")
# Write jobs persist under a short trigger; read by id with the job kind (q1b ops 2026-12-16).
_WRITE_ROW_KINDS = {"clinical": "clinical_extract", "lab": "lab_extract"}


def _mismatch(kind: str, source: str, other: dict, *, run_row: bool) -> dict:
    """``state: none`` for the requested kind plus what WAS found (#1067):
    kind, state and times only (and the run row ids for a DB row), never a
    report, so another job is never presented as the requested one."""
    found = {"source": source, "kind": other.get("trigger" if run_row else "kind")}
    if run_row:
        found |= {"run_row_id": other.get("id"), "run_id": other.get("run_id"),
                  "state": other.get("status")}  # fmt: skip
    else:
        found["state"] = other.get("state")
    found |= {"started_at": other.get("started_at"), "finished_at": other.get("finished_at")}
    return {"state": "none", "kind": kind, "result": "kind_mismatch", "found": found}


async def _status_from_row(db, pid: str, run_row_id: int, kind: str | None) -> dict:
    """One persisted job row by id (#1240): a dry job report (``dry_report``)
    or a re-OCR / re-read row of this patient; any other row, a foreign or
    unknown id, or another kind is ``state: none`` / ``not_found``. A clinical
    or lab WRITE job row reads as its job kind (``clinical_extract`` /
    ``lab_extract``), so an older batch is readable after a restart."""
    from oncofiles.curated import dry_report

    row = await db.get_curated_run(int(run_row_id), patient_id=pid)
    trigger = (row or {}).get("trigger")
    if trigger == dry_report.TRIGGER:
        row_kind = ((row or {}).get("report") or {}).get("kind")
    else:
        row_kind = _WRITE_ROW_KINDS.get(trigger, trigger)
    if (
        row is None
        or trigger not in (dry_report.TRIGGER, *_DB_STATUS_KINDS, *_WRITE_ROW_KINDS)
        or (kind is not None and row_kind != kind)
    ):
        return {"state": "none", "kind": kind, "run_row_id": run_row_id, "result": "not_found"}
    return {"state": row.get("status"), "kind": row_kind, "source": "db", "job": row}


def _job_view(job: dict) -> dict:
    return {k: v for k, v in job.items() if k != "task"}


def _kept_job(pid: str, kind: str) -> dict | None:
    """The patient's last finished job of ``kind`` that a newer job replaced."""
    kept = (_job_history.get(pid) or {}).get(kind)
    return _job_view(kept) if isinstance(kept, dict) else None


def _superseding(job: dict | None) -> dict:
    """Kind, state and start of the job that replaced a kept one (codes only)."""
    job = job or {}
    kind = str(job.get("kind") or "unknown")
    return {
        "kind": kind if _STATUS_KIND_RE.match(kind) else "unknown",
        "state": job.get("state"),
        "started_at": job.get("started_at"),
    }


def _registry_status(registry: dict, pid: str, kind: str) -> dict:
    """Status of a kind held by ``registry`` (``_restoring``): the current
    record when it is of that kind, else the kept one, else ``none`` /
    ``kind_mismatch`` like a background job (#1311)."""
    job = registry.get(pid)
    if job and job.get("kind") == kind:
        return _job_view(job)
    kept = _kept_job(pid, kind)
    if kept is not None:
        return kept | {"superseded_by": _superseding(job)}
    if job:
        return _mismatch(kind, "memory", job, run_row=False)
    return {"state": "none", "kind": kind}


def _curated_run_status(pid: str) -> dict:
    """The patient's curated run record in codes only (#1311); its report is
    read with ``curated_folder_status`` (``ops --status run``)."""
    run = _runs.get(pid)
    if not run:
        return {"state": "none", "kind": CURATED_RUN_KIND, "report_tool": "curated_folder_status"}
    started = run.get("started")
    return {
        "state": run.get("state"),
        "kind": CURATED_RUN_KIND,
        "dry_run": run.get("dry_run"),
        "trigger": run.get("trigger"),
        "started_at": (
            datetime.fromtimestamp(started, UTC).isoformat()
            if isinstance(started, int | float)
            else None
        ),
        "report_tool": "curated_folder_status",
    }


async def reocr_status(
    db, pid: str, kind: str | None = None, run_row_id: int | None = None
) -> dict:
    """State and report of the last re-OCR / re-read job (#660, #667).

    With ``kind`` (#1067) only a job of that kind is returned: the in-memory
    job when its kind matches, else a ``curated_runs`` row only when its
    trigger IS that kind (re-OCR / re-read rows only). Anything else answers
    ``state: none`` (``result: kind_mismatch`` + the other job's kind, ids and
    times when one exists). Without ``kind`` the behaviour is unchanged.

    #1240: a finished dry clinical / lab / shadow job is persisted as a
    ``dry_report`` row; with such a ``kind`` and no in-memory job of it, the
    newest row of that kind answers (``source: db``) before any mismatch.
    ``run_row_id`` reads one persisted row (an older batch) instead."""
    from oncofiles.curated import dry_report

    if run_row_id is not None:
        return await _status_from_row(db, pid, run_row_id, kind)
    if kind == CURATED_RUN_KIND:
        return _curated_run_status(pid)
    if kind in RESTORING_KINDS:
        return _registry_status(_restoring, pid, kind)
    job = _reocr_jobs.get(pid)
    if kind is not None and not (job and job.get("kind") == kind):
        kept = _kept_job(pid, kind)
        if kept is not None:  # #1311: replaced by a newer job of another kind
            return kept | {"superseded_by": _superseding(job)}
    if kind is not None and kind in dry_report.KINDS and not (job and job.get("kind") == kind):
        row = await db.get_last_dry_report(patient_id=pid, kind=kind)
        if row is not None:
            out = {"state": row.get("status"), "kind": kind, "source": "db", "job": row}
            if job and job.get("state") == "running":
                # The persisted row is an OLDER finished job; another kind runs
                # now, so the caller must not read the row as the fresh run.
                out["stale_hint"] = "different_job_running"
                running = str(job.get("kind") or "unknown")
                out["running_now"] = {"kind": running if _STATUS_KIND_RE.match(running)
                                      else "unknown",
                                      "started_at": job.get("started_at")}  # fmt: skip
            return out
    if kind is not None:
        if job and job.get("kind") != kind:
            return _mismatch(kind, "memory", job, run_row=False)
        if not job:
            last = await db.get_last_reocr_job(patient_id=pid)  # survives a restart (#667)
            if last and last.get("trigger") != kind:
                return _mismatch(kind, "db", last, run_row=True)
            if kind not in _DB_STATUS_KINDS:  # no row of this kind is ever looked up
                return {"state": "none", "kind": kind}
            targets = await _reocr_targets(db, pid, None)
            if last:
                return {"state": last["status"], "kind": kind, "job": last,
                        "candidates": len(targets)}  # fmt: skip
            return {"state": "none", "kind": kind, "candidates": len(targets)}
        return {k: v for k, v in job.items() if k != "task"}
    if not job:
        last = await db.get_last_reocr_job(patient_id=pid)  # survives a restart (#667)
        targets = await _reocr_targets(db, pid, None)
        if last:
            return {"state": last["status"], "job": last, "candidates": len(targets)}
        return {"state": "none", "candidates": len(targets)}
    return {k: v for k, v in job.items() if k != "task"}


_VIEW_JOB = (
    "state", "kind", "dry_run", "passes", "started_at", "finished_at", "candidates", "pre_store",
)  # fmt: skip
_VIEW_PLANNED = ("document_id", "filename", "category", "reasons", "unverified_facts")
_VIEW_RESULT = (
    "document_id", "filename", "result", "confirmed", "date_unconfirmed", "unconfirmed",
    "candidates", "seconds", "engine", "method", "pages", "uncertain_before",
    "uncertain_after", "facts_machine", "facts_unverified",
)  # fmt: skip


def _counts(d) -> dict:
    """Only numbers (and a reason -> count map) survive: no text can leak."""
    if not isinstance(d, dict):
        return {}
    out: dict = {}
    for k, v in d.items():
        if isinstance(v, int | float):  # bool is an int
            out[k] = v
        elif isinstance(v, dict) and all(isinstance(x, int) for x in v.values()):
            out[k] = {str(rk): rv for rk, rv in v.items()}
    return out


def admin_job_view(status: dict) -> dict:
    """``reocr_status`` reduced for the admin dashboard (#573): states, counts,
    filenames and reason names. Never a fact value, date or evidence text —
    ``lost_codes`` (re-OCR, #805; legacy ``lost`` strings) becomes ``lost_count``."""
    job = status.get("job") if isinstance(status.get("job"), dict) else status
    if job is not status:  # a persisted row (#667) after a restart
        job = {"state": status.get("state"), "kind": job.get("trigger"),
               "dry_run": bool(job.get("dry_run")), "started_at": job.get("started_at"),
               "finished_at": job.get("finished_at"),
               **(_error_fields(job["message"]) if job.get("message") else {}),
               "report": job.get("report") or {},
               "pre_store": (job.get("report") or {}).get("pre_store")}  # fmt: skip
    out = {k: job[k] for k in _VIEW_JOB if k in job}
    if "candidates" in status and "candidates" not in out:
        out["candidates"] = status["candidates"]
    if job.get("error"):
        out.update(_error_fields(job["error"]))
    out["documents"] = [
        {k: d[k] for k in _VIEW_PLANNED if k in d}
        for d in job.get("documents") or [] if isinstance(d, dict)
    ]  # fmt: skip
    report = job.get("report") if isinstance(job.get("report"), dict) else {}
    results = []
    for d in report.get("documents") or []:
        if not isinstance(d, dict):
            continue
        r = {k: d[k] for k in _VIEW_RESULT if k in d}
        if d.get("error"):
            r.update(_error_fields(d["error"]))
        if isinstance(d.get("lost_codes"), dict):  # #805: codes only
            r["lost_count"] = sum(int(n) for n in d["lost_codes"].values())
        elif "lost" in d:  # an in-memory legacy shape; never shown, only counted
            r["lost_count"] = len(d.get("lost") or [])
        results.append(r)
    out["results"] = results
    if "verification" in job:
        out["verification"] = _counts(job["verification"])
    if isinstance(job.get("index"), dict):
        out["index"] = _counts(job["index"])
    return out


async def reread_candidates(db, pid: str) -> list[dict]:
    """Curated documents with Cowork-era unverified facts (#573 admin panel):
    id, filename, category and how many facts still carry ``cowork_ocr``.
    Counts only — never a value, a date or evidence text."""
    from oncofiles.curated.reread_verify import CONFIRMABLE

    counts: dict[int, int] = {}
    for r in await db.fact_verification_rows(patient_id=pid):
        if r.get("verification") != "unverified":
            continue
        try:
            reasons = json.loads(r.get("metadata_json") or "{}").get("unverified_reasons") or []
        except (ValueError, AttributeError):
            continue
        if CONFIRMABLE in reasons:
            doc = r["source_document_id"]
            counts[doc] = counts.get(doc, 0) + 1
    out = [
        {"document_id": d["id"], "filename": d["filename"], "category": d.get("category"),
         "cowork_unverified": counts[d["id"]]}
        for d in await db.curated_reocr_candidates(patient_id=pid) if counts.get(d["id"])
    ]  # fmt: skip
    out.sort(key=lambda d: (d["category"] != "labs", -d["cowork_unverified"], d["document_id"]))
    return out


def _birth_dates(pid: str) -> set[str]:
    """The patient's birth date (patient context), never a fact date (#714)."""
    try:
        from oncofiles.patient_context import get_context

        dob = str((get_context(pid) or {}).get("date_of_birth") or "")[:10]
    except Exception:
        return set()
    return {dob} if re.fullmatch(r"\d{4}-\d{2}-\d{2}", dob) else set()


def _source_reason_pages(meta: dict) -> list[int] | None:
    """The pages the source reason covers: a sidecar that lists its
    ``handwritten_pages`` is handwritten on those pages only; None = every
    page (an older sidecar, a Cowork-era one, or an unreadable list)."""
    pages = meta.get("handwritten_pages")
    if meta.get("handwritten") is not True or not isinstance(pages, list) or not pages:
        return None
    engine = str(meta.get("ocr_engine") or "")
    if not any(k in engine.lower() for k in _LOCAL_ENGINES):
        return None  # a Cowork-era transcription is unreliable on every page
    if not all(isinstance(n, int) and not isinstance(n, bool) and n >= 1 for n in pages):
        return None
    return sorted(set(pages))


TYPED_TEXT_REASON = "typed_text"
TYPED_TEXT_ENV = "CURATED_TYPED_TEXT_UNVERIFIED"


def typed_text_unverified() -> bool:
    """Runtime env ``CURATED_TYPED_TEXT_UNVERIFIED`` (#1554): only the exact
    value ``true`` turns it on; default off = every output as before."""
    return os.environ.get(TYPED_TEXT_ENV, "") == "true"


def is_typed_text(meta: dict) -> bool:
    """A text source somebody typed (``.md`` / ``.txt`` read as UTF-8, engine
    ``utf-8``, or a text note indexed as its own text, ``text_source``): its
    lines were never printed by a lab or a hospital, whatever its front
    matter says about an engine."""
    engine = str(meta.get("ocr_engine") or "").strip().lower()
    return engine == "utf-8" or meta.get("text_source") is True


def _source_reason(meta: dict, category=None) -> str | None:
    """Same source rule as ``_extract_facts``: a visit transcript (speech to
    text, ``category`` transcript), a handwritten page or a non-local
    (Cowork-era) transcription is never trusted as machine
    (``_source_reason_pages``: on which pages a handwritten one is). With
    ``CURATED_TYPED_TEXT_UNVERIFIED`` on, a typed text source that is not a
    visit transcript is ``typed_text`` (#1554)."""
    from oncofiles.curated import transcript

    if str(category or "") == transcript.CATEGORY:
        return transcript.SOURCE_REASON
    engine = str(meta.get("ocr_engine") or "")
    if typed_text_unverified() and is_typed_text(meta):
        return TYPED_TEXT_REASON
    if meta.get("handwritten") is True:
        return "handwritten"
    if not any(k in engine.lower() for k in _LOCAL_ENGINES):
        return "cowork_ocr"
    return None


def _overrides(
    thinking, sampling, timeout_s, reasoning_marker, parallel_docs=None, model=None,
    reasoning_effort=None, code_proposals=None, answer_budget=None,
) -> dict:  # fmt: skip
    """The per-job A/B overrides as echoed in job and report (#767, #770);
    ``parallel_docs`` (#773), ``model`` and ``reasoning_effort`` (scorecards
    only) and ``code_proposals`` (#814) only when given (the effective values
    are in ``settings``)."""
    out = {"thinking": thinking, "sampling": sampling, "timeout_s": timeout_s,
           "reasoning_marker": reasoning_marker}  # fmt: skip
    for key, value in (("parallel_docs", parallel_docs), ("model", model),
                       ("reasoning_effort", reasoning_effort),
                       ("code_proposals", code_proposals),
                       ("answer_budget", answer_budget)):  # fmt: skip
        if value is not None:
            out[key] = value
    return out


def _extract_route_label() -> str | None:
    """#1162: the extraction scorecard's model when an extractor is routed
    (``LOCAL_LLM_MODEL_EXTRACT_LAB`` / ``_CLINICAL``): the one model, or
    ``extract_lab=<a>;extract_clinical=<b>`` when they differ; None while
    neither is routed (so ``versions`` and earlier baselines are unchanged)."""
    from oncofiles.curated import llm

    lab, clinical = llm.routed_model("extract_lab"), llm.routed_model("extract_clinical")
    if lab is None and clinical is None:
        return None
    lab, clinical = lab or llm.model_id(), clinical or llm.model_id()
    return lab if lab == clinical else f"extract_lab={lab};extract_clinical={clinical}"


_SHADOW_DOC_KEYS = (
    "method", "pages", "pages_used", "pages_not_assessed", "pages_truncated", "page_errors",
    "finish_reasons", "page_diagnostics", "warnings", "dob_known", "birth_date_guard",
    "dates_unchecked_no_dob", "facts_from_content", "facts_from_reasoning", "dropped", "seconds",
    "date_shapes_unverified", *DATE_NULL_KEYS,
)  # fmt: skip
# #1363: ``date_mismatch`` by the LLM fact's own date (``shadow_compare``
# counts, sum = date_mismatch); must equal ``llm_extract.DATE_MISMATCH_KEYS``
_DATE_MISMATCH_KEYS = (
    "date_mismatch_no_date", "date_mismatch_document_date", "date_mismatch_report_role",
    "date_mismatch_unparsed", "date_mismatch_unverified_date", "date_mismatch_printed",
)  # fmt: skip
# #1364: value-shift counts of the in-memory reports (``llm_extract.value_shift``)
_VALUE_SHIFT_KEYS = ("value_shift_suspects", "value_shift_none", "value_shift_ambiguous")


def _sum_counts(dicts) -> dict[str, int]:
    """Sum of ``{code: n}`` dicts, sorted by key. Codes and counts only."""
    out: dict[str, int] = {}
    for d in dicts:
        for k, n in (d or {}).items():
            out[k] = out.get(k, 0) + int(n or 0)
    return dict(sorted(out.items()))


# ── bounded document-level parallelism of the LLM extractors (#773) ──────
#
# A job runs in three phases: (1) on the event loop, one DB call after the
# other, everything the model calls need is fetched (birth dates, vocabulary,
# stored facts, then each document's page text); (2) up to ``parallel_docs``
# documents run their model calls in worker threads, each document's pages
# one after another, with NO DB call and no Drive client; (3) on the event
# loop, results are assembled in input order. A real write STREAMS phase 3:
# document i is stored as soon as its model work is done and 0..i-1 are
# stored, while later documents may still be extracting, so a kill midway
# keeps every document already stored. The app holds ONE aiosqlite
# connection: never move a DB call into a worker thread.


@dataclass
class _DocWork:
    """One document of an LLM extraction job. ``blocking`` is the model work
    for a worker thread (``None`` when ``final`` decided the entry without a
    model call); ``out`` / ``error`` / ``stopped`` are what phase 2 left."""

    d: dict
    entry: dict
    pages: list = field(default_factory=list)
    blocking: object = None
    final: dict | None = None
    out: dict | None = None
    error: str | None = None
    stopped: bool = False
    done: asyncio.Event = field(default_factory=asyncio.Event)  # model work ended
    consumed: asyncio.Event = field(default_factory=asyncio.Event)  # caller handled it


def _stopping_entry(d: dict) -> dict:
    return {"document_id": d["id"], "category": d.get("category"),
            "result": "skipped", "error": "stopping"}  # fmt: skip


async def _doc_work(db, pid: str, d: dict, make_blocking) -> _DocWork:
    """Phase 1 for one document (event loop, DB): its stored page text,
    loaded ONLY through ``llm_input.load_for_llm`` — the one chokepoint that
    keeps raw genotype data away from the model (#815): an excluded document
    gets no model work and the entry ``skipped`` / ``raw_genotype_excluded``.
    ``make_blocking(pages, meta, day)`` returns the model work, which must
    not touch the DB."""
    from oncofiles.curated import llm_input

    w = _DocWork(d=d, entry={"document_id": d["id"], "category": d.get("category")})
    if _stopping.is_set():
        w.final = _stopping_entry(d)
        return w
    loaded = await llm_input.load_for_llm(db, pid, d)
    if isinstance(loaded, llm_input.Excluded):
        w.final = llm_input.skipped_entry(d, loaded.reason)
        return w
    w.pages = loaded
    if not any(t.strip() for _, t in w.pages):
        w.final = {**w.entry, "result": "skipped", "error": "no_text"}
        return w
    meta = d.get("structured_metadata") or {}
    day = _lendable_day(meta, str(d.get("document_date") or "")[:10] or None)
    w.blocking = make_blocking(w.pages, meta, day)
    return w


def _start_extractions(
    works: list[_DocWork], *, parallel: int, hold_until_consumed: bool = False
) -> list[asyncio.Task]:
    """Phase 2: start the model work of up to ``parallel`` documents at once,
    in input order (the semaphore is FIFO). Each work's ``done`` event is set
    when its model work ended (or was never started). NO DB access in here:
    the tasks only wait on worker threads. ``local_only`` follows into every
    worker (``asyncio.to_thread`` copies the context, and the work re-enters
    it). A shutdown (``request_stop``) lets in-flight documents finish their
    current page (the extractors check ``stop`` before each page) and starts
    no further document.

    ``hold_until_consumed`` (a real write): a document keeps its slot until
    the caller has handled it (``consumed``), so with one slot the order is
    exactly extract → store → next document, and the store of document i
    runs (on the event loop) while later documents may still be extracting."""
    gate = asyncio.Semaphore(max(1, int(parallel)))

    async def one(w: _DocWork) -> None:
        async with gate:
            try:
                if _stopping.is_set():
                    w.stopped = True
                    return
                try:
                    w.out = await asyncio.to_thread(w.blocking)
                except Exception as exc:
                    logger.exception("LLM extraction of doc %s failed", w.d["id"])
                    w.error = type(exc).__name__
            finally:
                w.done.set()
            if hold_until_consumed:
                await w.consumed.wait()

    return [asyncio.create_task(one(w)) for w in works if w.blocking is not None]


async def _wait_done(w: _DocWork) -> None:
    """Until document ``w``'s model work has ended (no-op without model work)."""
    if w.blocking is not None:
        await w.done.wait()


async def _extract_documents(works: list[_DocWork], *, parallel: int) -> None:
    """Phase 2 for a dry run: all model work, then return (see
    ``_start_extractions``)."""
    tasks = _start_extractions(works, parallel=parallel)
    try:
        for t in tasks:
            await t
    finally:
        for t in tasks:  # a no-op unless this job itself was cancelled
            t.cancel()


def _timing(started: float, entries: list[dict], parallel: int) -> dict:
    """Wall-clock seconds of the whole job next to the summed model seconds of
    its documents (= the sum of per-page seconds); their ratio is the speed-up."""
    wall = round(time.monotonic() - started, 1)
    pages = round(sum(float(e.get("seconds") or 0) for e in entries), 1)
    return {"parallel_docs": parallel, "wall_seconds": wall, "page_seconds_total": pages,
            "speedup": round(pages / wall, 2) if wall > 0 else None}  # fmt: skip


async def _persist_dry_report(db, pid: str, job: dict) -> None:
    """A FINISHED dry clinical / lab / shadow job leaves one ``curated_runs``
    row (trigger ``dry_report``, #1240) so a deploy does not lose its report:
    codes, counts and document ids only (``dry_report.persisted``). A job cut
    while running (cancelled, state still ``running``) writes nothing. On the
    event loop (the job's own task), never in a worker thread; never raises."""
    from oncofiles.curated import dry_report

    kind = job.get("kind")
    if kind not in dry_report.KINDS or not job.get("dry_run", True):
        return
    if job.get("state") not in ("done", "failed"):
        return
    docs = (job.get("report") or {}).get("documents") or []
    stopped = any(isinstance(d, dict) and d.get("error") == "stopping" for d in docs)
    status = "failed"
    if job.get("state") == "done":
        status = "partial" if stopped else "ok"
    try:
        row_id = await db.insert_curated_run(
            patient_id=pid, dry_run=True, trigger=dry_report.TRIGGER
        )
        await db.finish_curated_run(
            row_id,
            patient_id=pid,
            status=status,
            message=dry_report.code_or_empty(job.get("error")),
            report=dry_report.persisted(kind, job),
        )
        job["run_row_id"] = row_id
    except Exception as exc:  # noqa: BLE001 - logged by class only
        # Kind + exception class only: never the patient id or the message.
        logger.warning("could not persist a dry %s report (%s)", kind, type(exc).__name__)


async def _lab_shadow_work(
    db, pid: str, d: dict, *, vocab, births, cfg, job_name: str = "curated LLM extract shadow"
) -> _DocWork:
    """Phase 1 of ONE document of the LLM-extract shadow (#714 phase 2a) and of
    the LLM lab write (``curated_lab_extract``, same model work)."""

    def make(pages, meta, day):
        def _blocking():
            from oncofiles.cloud_guard import local_only
            from oncofiles.curated import llm_extract

            with local_only(job_name):
                return llm_extract.extract_document(
                    pages, vocab=vocab, report_date=day, birth_dates=births,
                    source_reason=_source_reason(meta, d.get("category")),
                    stop=_stopping.is_set, cfg=cfg, document_category=d.get("category"),
                    source_reason_pages=_source_reason_pages(meta),
                )  # fmt: skip

        return _blocking

    return await _doc_work(db, pid, d, make)


_TRANSCRIPT_CATEGORY = "transcript"  # ``curated.transcript.CATEGORY``


def _span(meta: dict, occurred_at) -> tuple[str, str] | None:
    """(first day, last day) of a fact: a printed range is its whole window
    (#826), else its own day; None without a day."""
    lo, hi = meta.get("date_range_start"), meta.get("date_range_end")
    day = str(occurred_at or "")[:10]
    if lo and hi:
        return str(lo)[:10], str(hi)[:10]
    if day:
        return day, day
    return None


def printed_duplicates(facts: list[dict], stored, document_id: int) -> int:
    """How many coded lab facts a visit transcript yields that a printed value
    would hide at read time (``_dedupe`` reason ``printed_preferred``, #1495):
    another document holds a value of the same code that was not spoken, on a
    day of the spoken fact's span. ``stored`` = the patient's rule / manual
    facts (``fact_verification_rows``). Counts only; nothing is compared by
    value (a printed value wins whatever the numbers)."""
    from oncofiles.curated import transcript

    def meta_of(r) -> dict:
        m = r.get("metadata")
        if isinstance(m, dict):
            return m
        try:
            return json.loads(r.get("metadata_json") or "{}") or {}
        except ValueError:
            return {}

    printed: dict[str, list[tuple[str, str]]] = {}
    for r in stored:
        if r["source_document_id"] == document_id or not r.get("code"):
            continue
        m = meta_of(r)
        if transcript.SOURCE_REASON in (m.get("unverified_reasons") or ()):
            continue
        span = _span(m, r.get("occurred_at"))
        if span:
            printed.setdefault(r["code"], []).append(span)
    n = 0
    for f in facts:
        span = _span(meta_of(f), f.get("occurred_at"))
        if not f.get("code") or span is None:
            continue
        if any(lo <= span[1] and span[0] <= hi for lo, hi in printed.get(f["code"], ())):
            n += 1
    return n


def _lab_shadow_entry(w: _DocWork, stored) -> dict:
    """Phase 3 of ONE lab shadow document: extractor + generic verifier output
    compared with the stored rule facts (``stored`` = the patient's
    ``fact_verification_rows``, fetched before dispatch). Pure, no DB. Shared
    by the shadow preview and the extraction scorecard (#773)."""
    from oncofiles.curated import llm_extract, verifier

    if w.final is not None:
        return w.final
    if w.stopped:
        return _stopping_entry(w.d)
    if w.error is not None or w.out is None:
        return {**w.entry, "result": "failed", "error": "internal",
                "error_type": w.error or "no_result"}  # fmt: skip
    out, d = w.out, w.d
    meta = d.get("structured_metadata") or {}
    rows = [r for r in stored if r["source_document_id"] == d["id"]]
    # text-only extraction never upgrades a transcription (#714 rule)
    verifier.inherit_transcription_reasons(out["facts"], rows)
    cross = verifier.transcription_pages(
        rows, _source_reason(meta, d.get("category")), [n for n, _ in w.pages],
        _source_reason_pages(meta),
    )  # fmt: skip
    from oncofiles.curated import llm_code_proposals

    # #814: counts only here (this entry may be persisted by the lab write job);
    # the review list rides only in ``_add_label_review``
    proposals = llm_code_proposals.counts(out.get("code_proposals"))
    spoken = {}
    if str(d.get("category") or "") == _TRANSCRIPT_CATEGORY:  # #1495: counts only
        spoken = {"printed_duplicates": printed_duplicates(out["facts"], stored, d["id"])}
    return {
        **w.entry, "result": "compared", **{k: out[k] for k in _SHADOW_DOC_KEYS},
        **({"code_proposals": proposals} if proposals is not None else {}),
        **spoken,
        **llm_extract.shadow_compare(
            rows, out["facts"], not_assessed_pages=out["pages_not_assessed"],
            crosscheck_pages=cross,
        ),
    }  # fmt: skip


def _add_label_review(entry: dict, w: _DocWork) -> None:
    """Attach the label review list (#814) to a compared lab entry, in place.
    Only the in-memory reports of the shadow preview and the scorecard call
    this; the lab write job, whose report is persisted, never does."""
    from oncofiles.curated import llm_extract

    if entry.get("result") != "compared" or w.out is None:
        return
    labels, omitted = llm_extract.unmapped_labels(w.out["facts"])
    entry["unmapped_labels"] = labels
    entry["unmapped_labels_omitted"] = omitted
    proposals = w.out.get("code_proposals") or {}
    if "list" in proposals:  # #814 promotion list: masked labels and codes only
        entry["code_proposal_list"] = proposals["list"]
        entry["code_proposal_list_omitted"] = proposals.get("list_omitted", 0)


def _add_evidence_diag(
    entry: dict, w: _DocWork, stored, rule_evidence, vocab, diag_reasons=None
) -> None:
    """Attach the masked per-item evidence diagnostics (#1313 / #1324 follow-up)
    to a compared lab entry, in place: ``unverified_items_masked`` (each
    unverified LLM item's page, reason codes, code and masked evidence shape)
    and ``value_mismatch_masked`` (each value_mismatch pair's masked quotes and
    units). Masked by ``llm_extract.mask`` (digits → 9, words outside the lab
    vocabulary → a's). Like ``_add_label_review`` only the in-memory reports
    of the shadow preview and the scorecard call this; the persisted lab write
    report never does, and nothing here is logged."""
    from oncofiles.curated import llm_extract, verifier

    if entry.get("result") != "compared" or w.out is None:
        return
    out, d = w.out, w.d
    facts = out["facts"]
    items, omitted, by_reason = llm_extract.unverified_items_masked(
        facts, out.get("evidence_shapes") or [], diag_reasons=diag_reasons
    )
    entry["unverified_items_masked"] = items
    entry["unverified_items_masked_omitted"] = omitted
    entry["unverified_items_masked_omitted_by_reason"] = by_reason
    meta = d.get("structured_metadata") or {}
    rows = [r for r in stored if r["source_document_id"] == d["id"]]
    cross = verifier.transcription_pages(
        rows, _source_reason(meta, d.get("category")), [n for n, _ in w.pages],
        _source_reason_pages(meta),
    )  # fmt: skip
    pairs, omitted = llm_extract.value_mismatch_masked(
        rows, facts, known=llm_extract.known_words(vocab), rule_evidence=rule_evidence,
        not_assessed_pages=out["pages_not_assessed"], crosscheck_pages=cross,
    )  # fmt: skip
    entry["value_mismatch_masked"] = pairs
    entry["value_mismatch_masked_omitted"] = omitted
    # #1364: value-shift suspects of the value_mismatch pairs (codes and counts)
    entry.update(llm_extract.value_shift(
        rows, facts, not_assessed_pages=out["pages_not_assessed"], crosscheck_pages=cross,
    ))  # fmt: skip


def _proposal_totals(entries: list[dict]) -> dict:
    """Sum of the documents' ``code_proposals`` counts (#814): labels asked,
    accepted and rejected per reason. Counts only."""
    out: dict = {"documents": 0, "facts": 0, "labels": 0, "labels_asked": 0, "accepted": 0,
                 "rejected": {}, "calls_failed": 0}  # fmt: skip
    for e in entries:
        p = e.get("code_proposals")
        if not isinstance(p, dict) or "facts" not in p:
            continue
        out["documents"] += 1
        for k in ("facts", "labels", "labels_asked", "accepted"):
            out[k] += int(p.get(k) or 0)
        for r, n in (p.get("rejected") or {}).items():
            out["rejected"][r] = out["rejected"].get(r, 0) + int(n)
        out["calls_failed"] += int(bool((p.get("call") or {}).get("error_kind")))
    out["rejected"] = dict(sorted(out["rejected"].items()))
    return out


async def _llm_shadow_job(
    db,
    pid: str,
    docs: list[dict],
    *,
    thinking: str | None = None,
    sampling: str | None = None,
    timeout_s: int | None = None,
    reasoning_marker: str | None = None,
    parallel_docs: int | None = None,
    code_proposals: str | None = None,
    diag_reasons: list[str] | None = None,
) -> None:
    """LLM extractor + generic verifier on stored page text, compared with the
    stored rule facts (#714 phase 2a). Writes NOTHING: no facts, no Drive, no
    run row. One model call at a time per document, up to ``parallel_docs``
    documents at once (#773; default ``LLM_EXTRACT_PARALLEL_DOCS`` = 1, i.e.
    one LM Studio slot); local only. ``thinking`` / ``sampling`` (#767),
    ``timeout_s`` (#770) and ``parallel_docs`` override the env for this job only."""
    from oncofiles.curated import llm_extract, llm_extract_call, verifier
    from oncofiles.curated.facts_rules import Vocabulary

    started = time.monotonic()
    job = _reocr_jobs[pid]
    cfg = llm_extract_call.settings(thinking, sampling, timeout_s, reasoning_marker,
                                    code_proposals=code_proposals)  # fmt: skip
    parallel = llm_extract_call.parallel_docs(parallel_docs)
    overrides = _overrides(thinking, sampling, timeout_s, reasoning_marker, parallel_docs,
                           code_proposals=code_proposals)  # fmt: skip
    report: list[dict] = []
    try:
        vocab = Vocabulary.from_rows(await db.fact_code_vocabulary())
        # same DOB resolution as the clinical path: context + README (#778)
        births = await _all_birth_dates(db, pid)
        stored = await db.fact_verification_rows(patient_id=pid)
        # rule evidence + unit for the masked value-mismatch diagnostics (in memory)
        evidence = await db.fact_evidence_rows(patient_id=pid, document_ids=[d["id"] for d in docs])
        works = [await _lab_shadow_work(db, pid, d, vocab=vocab, births=births, cfg=cfg)
                 for d in docs]  # fmt: skip
        await _extract_documents(works, parallel=parallel)
        report = [_lab_shadow_entry(w, stored) for w in works]
        for w, entry in zip(works, report, strict=True):
            _add_label_review(entry, w)
            _add_evidence_diag(entry, w, stored, evidence, vocab, diag_reasons)  # in memory only
        done = [r for r in report if r.get("result") == "compared"]
        totals = {k: sum(int(r.get(k) or 0) for r in done) for k in
                  ("rule_facts", "llm_facts", "llm_machine", "agree", "agree_machine",
                   "parser_crosscheck", "value_mismatch", "date_mismatch", "rule_only",
                   "llm_only", "llm_no_value", "llm_uncoded", "pages_used", "pages_truncated",
                   "dates_unchecked_no_dob", *_DATE_MISMATCH_KEYS, *_VALUE_SHIFT_KEYS)}  # fmt: skip
        totals["pages_not_assessed"] = sum(len(r["pages_not_assessed"]) for r in done)
        if cfg.code_proposals:
            totals["code_proposals"] = _proposal_totals(done)
        job.update(state="done", report={
            "dry_run": True, "extractor": llm_extract.EXTRACTOR_VERSION,
            "verifier": verifier.VERIFIER_VERSION,
            "settings": {**cfg.report(), "parallel_docs": parallel, "overrides": overrides},
            **({"diag_reasons": diag_reasons} if diag_reasons else {}),
            "timing": _timing(started, report, parallel),
            "warnings": llm_extract_call.merge_warnings(done),
            "totals": totals,
            # #1364: code pairs of the value-shift suspects; in memory only
            # (not a ``dry_report`` top-level key, so never persisted)
            "value_shift_pairs": _sum_counts(r.get("value_shift_pairs") for r in done),
            "documents": report,
        })  # fmt: skip
    except Exception as exc:
        logger.exception("llm shadow job failed for %s", pid)
        job.update(state="failed", error=type(exc).__name__, report={"documents": report})
    finally:
        job["finished_at"] = datetime.now(UTC).isoformat()
        await _persist_dry_report(db, pid, job)


async def curated_llm_extract_preview(
    ctx: Context,
    document_ids: list[int],
    patient_slug: str | None = None,
    dry_run: bool = True,
    thinking: str | None = None,
    sampling: str | None = None,
    timeout_s: int | None = None,
    reasoning_marker: str | None = None,
    parallel_docs: int | None = None,
    code_proposals: str | None = None,
    diag_reasons: list[str] | None = None,
) -> str:
    """SHADOW mode of LLM-first fact extraction (#714): compare, never store.

    For each listed curated document, the LOCAL model reads the stored page
    text and lists the printed results; a generic verifier (no layout rules)
    accepts each as machine or unverified with reason codes. The result is
    compared with the facts currently stored for that document and reported
    as keys and counts only (agreement on code + date + value hash, codes
    found by only one side, unverified reasons, seconds) — never values.
    Each document also lists ``unmapped_labels`` (#814): the labels that map
    to no ``fact_codes`` alias (or only fuzzily, with ``near_code``), digits
    masked as 9, at most 60 characters, with counts — the review list for new
    aliases; in this report only, never stored or logged.
    Writes nothing: no facts, no Drive. Off-switch: LLM_EXTRACT_SHADOW_DISABLED=true.
    Explicit ``document_ids`` only (max 10). Runs in the background; poll
    curated_reocr_status. Slow: about a minute per page.

    Args:
        thinking: "on" / "off" overrides LLM_EXTRACT_THINKING for this job
            only (A/B, #767); null keeps the env setting.
        sampling: "greedy" / "qwen" overrides LLM_EXTRACT_SAMPLING for this
            job only; null keeps the env setting. Also the dry-only
            "qwen_pp0" (the non-thinking profile with presence_penalty 0;
            never an env value).
        timeout_s: per-call timeout in seconds (int, 30-900) for this job only;
            null keeps LLM_EXTRACT_TIMEOUT_S.
        reasoning_marker: "on" / "off" overrides LLM_EXTRACT_REASONING_MARKER for this
            job only (#770): with thinking off, the system message ends with
            the reasoning-off marker (for the LM Studio Prompt Template rule)
            and no /no_think is sent; with thinking on, no marker.
        parallel_docs: documents extracted at once (int, 1-3) for this job
            only (#773); null keeps LLM_EXTRACT_PARALLEL_DOCS (default 1).
            Each running document holds one LM Studio slot.
        code_proposals: "on" / "off" overrides LLM_LAB_CODE_PROPOSALS for this
            job only (#814): one extra local model call per document proposes
            a code for the labels no alias maps; an accepted proposal is coded
            but always unverified (``code_proposed_by_model``); each document
            lists ``code_proposal_list`` (masked label, proposed code,
            accepted or reason) for promotion to real aliases.
        diag_reasons: reason codes (e.g. ["evidence_not_found"]) whose items
            are listed first in each document's masked ``unverified_items_masked``
            (at most 60 items); null = items interleaved by reason, reasons by
            frequency descending. ``unverified_items_masked_omitted_by_reason``
            counts what the cap left out. Validated against the verifier's
            reason codes; in-memory report only.
        All of these are echoed in the report (``settings``) and refused (error)
        with dry_run=false. The report's ``timing`` has the job's wall-clock
        seconds next to the summed per-page seconds.
    """
    from oncofiles import config
    from oncofiles.curated import llm, llm_extract_call

    llm_extract_call.refuse_overrides_on_write(
        write=not dry_run, thinking=thinking, sampling=sampling, timeout_s=timeout_s,
        reasoning_marker=reasoning_marker, parallel_docs=parallel_docs,
        code_proposals=code_proposals,
    )  # fmt: skip
    if config.LLM_EXTRACT_SHADOW_DISABLED:
        return json.dumps({"error": "feature_disabled", "switch": "LLM_EXTRACT_SHADOW_DISABLED"})
    if not dry_run:
        return json.dumps({"error": "invalid_input", "param": "dry_run"})
    from oncofiles.curated.llm_extract import diag_reasons_error

    if diag_reasons_error(diag_reasons):
        return json.dumps({"error": "invalid_value", "param": "diag_reasons"})
    if not llm.configured():
        return json.dumps({"error": "local_model_not_configured"})
    pid = await _resolve_patient_id(patient_slug, ctx)
    db = _get_db(ctx)
    ids = list(dict.fromkeys(int(i) for i in (document_ids or [])))[:10]
    if not ids:
        return json.dumps({"error": "missing_field", "param": "document_ids"})
    from oncofiles.curated.llm_extract import EXTRACTOR_VERSION

    if running := _running_job_kind(pid):
        logger.info("llm shadow preview refused: busy kind=%s", running)
        return json.dumps({"error": "busy", "busy_reason": running})
    # Reserve the patient's job slot BEFORE any await (no await between the
    # busy check and this line), so a job starting during the candidates read
    # sees busy instead of being overwritten; released on every early return.
    job = {
        "state": "running", "kind": "llm_shadow", "dry_run": True,
        "extractor": EXTRACTOR_VERSION, "started_at": datetime.now(UTC).isoformat(),
        "overrides": _overrides(thinking, sampling, timeout_s, reasoning_marker, parallel_docs,
                                code_proposals=code_proposals),
        "parallel_docs": llm_extract_call.parallel_docs(parallel_docs),
        "documents": [],
    }  # fmt: skip
    with _job_slot(pid, job):
        docs = [r for r in await db.curated_reocr_candidates(patient_id=pid) if r["id"] in ids]
        if not docs:
            return json.dumps({"status": "nothing to do"})
        job["documents"] = [{"document_id": d["id"], "category": d.get("category")} for d in docs]
        with llm_usage.patient_scope(pid):  # #1423 attribution
            _reocr_jobs[pid]["task"] = asyncio.create_task(
                _llm_shadow_job(db, pid, docs, thinking=thinking, sampling=sampling,
                                timeout_s=timeout_s, reasoning_marker=reasoning_marker,
                                parallel_docs=parallel_docs, code_proposals=code_proposals,
                                diag_reasons=diag_reasons)
            )  # fmt: skip
        return json.dumps(
            {k: v for k, v in _reocr_jobs[pid].items() if k != "task"}, ensure_ascii=False
        )


# ── LLM-first extraction of the non-lab kinds (#726 item 4, #711 phase 2b) ──

CLINICAL_MAX_DOCS = 10


async def _all_birth_dates(db, pid: str) -> set[str]:
    """Every birth date known for the patient (ISO): patient context plus the
    README contract (cached by the last index; read from Drive, read-only,
    when not cached yet). Never used as a fact date. The one DOB resolution
    of every LLM extractor: lab shadow and clinical alike (#778)."""
    try:
        from oncofiles import patient_context

        await patient_context.load_from_db(db.db, pid)
    except Exception:
        logger.warning("llm extract: patient context not loaded")
    if pid not in _readme_births:
        try:
            from oncofiles.curated import indexer
            from oncofiles.curated.drive_ops import DriveOps
            from oncofiles.server import _create_patient_clients

            clients = await _create_patient_clients(db, pid)
            if clients and clients[0] is not None:
                gdrive, folder_id = clients[0], clients[3]

                def _blocking():
                    own = gdrive.dedicated_copy()
                    try:
                        return indexer.readme_birth_dates(DriveOps(own), folder_id)
                    finally:
                        own.close()

                _readme_births[pid] = set(await asyncio.to_thread(_blocking))
        except Exception:
            logger.warning("llm extract: README birth dates not read")
    return set(_birth_dates(pid)) | _readme_births.get(pid, set())


_CLINICAL_DOC_KEYS = (
    "method", "profile", "pages", "pages_used", "pages_not_assessed", "pages_truncated",
    "page_errors", "error_kinds", "answer_sources", "page_diagnostics", "warnings", "dob_known",
    "birth_date_guard", "counts", "unverified_reasons", "dropped", "imaging", "calls_by_profile",
    "seconds",
    *DATE_NULL_KEYS,
)  # fmt: skip


# = clinical_store.RERUN_FIELDS (#819, #1100; locked by a test, not imported
# here so this read path never imports the clinical store)
_RERUN_TOTAL_FIELDS = ("inserted", "removed", "kept_missing", "removed_stale_transcription")


def _clinical_totals(report: list[dict]) -> dict:
    """Sums over the documents: counts per kind, reasons, stored rows — no values."""
    counts: dict[str, dict[str, int]] = {}
    reasons: dict[str, int] = {}
    stored: dict[str, dict[str, int]] = {}
    rerun: dict[str, dict[str, int]] = {}
    for r in report:
        for target, c in (r.get("rerun") or {}).items():
            tot = rerun.setdefault(target, dict.fromkeys(_RERUN_TOTAL_FIELDS, 0))
            for k, n in c.items():
                tot[k] = tot.get(k, 0) + n
        for kind, c in (r.get("counts") or {}).items():
            tot = counts.setdefault(kind, {"machine": 0, "unverified": 0})
            for k, n in c.items():
                tot[k] = tot.get(k, 0) + n
        for reason, n in (r.get("unverified_reasons") or {}).items():
            reasons[reason] = reasons.get(reason, 0) + n
        for target, c in (r.get("stored") or {}).items():
            tot = stored.setdefault(target, {})
            for k, n in c.items():
                tot[k] = tot.get(k, 0) + n
    out = {
        "documents": len(report),
        "stored_documents": sum(1 for r in report if r.get("result") == "stored"),
        "pages_not_assessed": sum(len(r.get("pages_not_assessed") or []) for r in report),
        "counts": counts,
        "unverified_reasons": dict(sorted(reasons.items())),
        "stored": stored,
        "rerun": rerun,
        # #1158: imaging items of no imaging examination, dropped (counts only)
        "not_imaging_examination": sum(
            int(((r.get("imaging") or {}).get("not_imaging_examination")) or 0) for r in report
        ),
    }
    # the atomic replace mode only: absent otherwise, so a default run reports
    # exactly what it reported before
    if any("replace" in r for r in report):
        out["replace"] = _replace_totals(report)
    return out


def _replace_totals(report: list[dict]) -> dict:
    """Atomic replace (``curated_clinical_extract(replace=true)``): documents
    per replace outcome and code, rows removed (or that would be removed) per
    target — counts only."""
    results: dict[str, int] = {}
    codes: dict[str, int] = {}
    sums: dict[str, dict[str, int]] = {
        "replaced_removed": {},
        "would_remove": {},
        "would_remove_machine": {},
    }
    for r in report:
        if "replace" not in r:
            continue
        results[r["replace"]] = results.get(r["replace"], 0) + 1
        if r.get("replace_code"):
            codes[r["replace_code"]] = codes.get(r["replace_code"], 0) + 1
        for key, src in (("replaced_removed", "replaced_removed"),
                           ("would_remove", "replace_would_remove"),
                           ("would_remove_machine", "replace_would_remove_machine")):  # fmt: skip
            for target, n in (r.get(src) or {}).items():
                sums[key][target] = sums[key].get(target, 0) + n
    return {"results": results, "codes": dict(sorted(codes.items())), **sums}


def _replace_kept(entry: dict, code: str, *, write: bool) -> None:
    """A document the atomic replace leaves alone: its old rows stay."""
    entry["replace"] = "kept_old_rows" if write else "would_keep_old_rows"
    entry["replace_code"] = code


async def _patient_type(db, pid: str) -> str:
    """``oncology`` or ``general`` from the patient context (hydrated from the
    DB when not cached); ``oncology`` when unknown."""
    from oncofiles import patient_context

    try:
        await patient_context.ensure_loaded(db.db, pid)
    except Exception:
        logger.warning("clinical extraction: patient context not loaded for %s", pid)
    try:
        return str((patient_context.get_context(pid) or {}).get("patient_type") or "oncology")
    except Exception:
        return "oncology"


async def _clinical_work(db, pid: str, d: dict, *, vocab, births, cfg) -> _DocWork:
    """Phase 1 of ONE document of the clinical extraction (#726): its page
    text (DB, event loop) and the model work for a worker thread (local-only,
    no DB). The request profile (#815) follows the patient type and the
    document category (``llm_extract_clinical.profile_for``). Raw genotype
    data is excluded in ``_doc_work`` (``llm_input.load_for_llm``)."""
    from oncofiles.curated import llm_extract_clinical as lx

    profile = lx.profile_for(await _patient_type(db, pid), d.get("category"))

    def make(pages, meta, day):
        def _blocking():
            from oncofiles.cloud_guard import local_only

            with local_only("curated clinical extraction"):
                return lx.extract_document(
                    pages, vocab=vocab, report_date=day, birth_dates=births,
                    source_reason=_source_reason(meta, d.get("category")),
                    stop=_stopping.is_set, cfg=cfg, profile=profile,
                    source_reason_pages=_source_reason_pages(meta),
                    document_category=d.get("category"),
                )  # fmt: skip

        return _blocking

    w = await _doc_work(db, pid, d, make)
    if w.final is None:
        w.entry["profile"] = profile
    return w


def _clinical_entry(w: _DocWork) -> tuple[dict, dict | None]:
    """Phase 3 of ONE clinical document: the report entry and the extractor
    output (``None`` when the document was skipped, stopped or failed). Pure,
    stores nothing; shared by the preview / write job and the extraction
    scorecard (#773)."""
    if w.final is not None:
        return w.final, None
    if w.stopped:
        return _stopping_entry(w.d), None
    if w.error is not None or w.out is None:
        return {**w.entry, "result": "failed", "error": "internal",
                "error_type": w.error or "no_result"}, None  # fmt: skip
    entry = {**w.entry, **{k: w.out[k] for k in _CLINICAL_DOC_KEYS}, "result": "previewed"}
    return entry, w.out


async def _clinical_job(
    db,
    pid: str,
    docs: list[dict],
    *,
    write: bool,
    thinking: str | None = None,
    sampling: str | None = None,
    timeout_s: int | None = None,
    reasoning_marker: str | None = None,
    parallel_docs: int | None = None,
    auto_parallel: int | None = None,
    replace: bool = False,
) -> None:
    """Extract the non-lab kinds of each document with the LOCAL model and
    verify them (#726 item 4). Preview (``write=False``) writes NOTHING; a
    write holds the patient lock, refuses without a known birth date, and
    stores nothing for a document with a page that was not assessed. One
    model call at a time per document, up to ``parallel_docs`` documents at
    once (#773; default ``LLM_EXTRACT_PARALLEL_DOCS`` = 1, one LM Studio
    slot); all DB reads before the model phase, every store on the event loop
    in input order as soon as that document is done (never in a worker
    thread); local only. ``thinking`` / ``sampling`` (#767), ``timeout_s``
    (#770) and ``parallel_docs`` override the env for a PREVIEW only.
    ``auto_parallel`` is set only by the automatic post-filing stage (#1137,
    ``AUTO_EXTRACT_PARALLEL_DOCS``, within [1, 3]); every other rule of a
    write (lock, DOB, pre-store copy by the caller, audit) is the same.

    ``replace`` (atomic replace): a fully assessed and stored document loses
    every unprotected row it had before (``store_document(replace=True)``);
    a skipped, failed or partly assessed one keeps its old rows
    (``replace: kept_old_rows`` + ``replace_code``). A preview with
    ``replace`` only reports what would be removed (read only)."""
    from oncofiles import config
    from oncofiles.curated import (
        clinical_store,
        llm,
        llm_extract_call,
        verifier,
        verifier_clinical,
    )
    from oncofiles.curated import llm_extract_clinical as lx
    from oncofiles.curated.facts_rules import Vocabulary

    # refused at the tool already; the job itself stays safe too
    llm_extract_call.refuse_overrides_on_write(
        write=write,
        thinking=thinking,
        sampling=sampling,
        timeout_s=timeout_s,
        reasoning_marker=reasoning_marker,
        parallel_docs=parallel_docs,
    )
    started = time.monotonic()
    cfg = llm_extract_call.settings(thinking, sampling, timeout_s, reasoning_marker)
    parallel = _job_parallel(parallel_docs, auto_parallel)
    job = _reocr_jobs[pid]
    row_id = (
        await db.insert_curated_run(patient_id=pid, dry_run=False, trigger="clinical")
        if write
        else None
    )
    if row_id is not None:
        job["run_row_id"] = row_id  # read an older batch by id
    report: list[dict] = []
    births: set[str] = set()
    try:
        async with patient_lock(pid) if write else contextlib.nullcontext():
            births = await _all_birth_dates(db, pid)
            if write:
                verifier.require_dob_for_write(births)
            vocab = Vocabulary.from_rows(await db.fact_code_vocabulary())
            # #1162: the model the clinical extractor is routed to (extracted_by)
            model = llm.model_for("extract_clinical") if config.LOCAL_LLM_MODEL else None
            works = [await _clinical_work(db, pid, d, vocab=vocab, births=births, cfg=cfg)
                     for d in docs]  # fmt: skip
            # a write streams: document i is stored (event loop, in input order)
            # as soon as its model work is done, while later documents may still
            # be extracting in worker threads; with one slot: extract → store → next
            tasks = _start_extractions(works, parallel=parallel, hold_until_consumed=write)
            try:
                for w in works:
                    await _wait_done(w)
                    d = w.d
                    entry, out = _clinical_entry(w)
                    if out is None:
                        if replace:
                            _replace_kept(entry, "not_extracted", write=write)
                        report.append(entry)
                        w.consumed.set()
                        continue
                    if not write:
                        # masked per-item diagnostics: in-memory preview report
                        # only (not in dry_report.DOC_KEYS), never logged, never
                        # in a write job's report
                        masked, omitted, by_reason = lx.unverified_items_masked(
                            out.get("items") or [], w.pages, lx.clinical_known_words(vocab)
                        )
                        entry.update(
                            unverified_items_masked=masked,
                            unverified_items_masked_omitted=omitted,
                            unverified_items_masked_omitted_by_reason=by_reason,
                        )
                    day = _lendable_day(
                        d.get("structured_metadata"), str(d.get("document_date") or "")[:10] or None
                    )
                    if replace and out["pages_not_assessed"]:
                        _replace_kept(entry, "page_not_assessed", write=write)
                    elif replace and not write:  # read only: what a replace would remove
                        entry["replace"] = "would_replace"
                        would = await clinical_store.replace_preview_detail(
                            db, patient_id=pid, document_id=d["id"], items=out["items"]
                        )
                        entry["replace_would_remove"] = would["remove"]
                        # machine-verified rows among them a NEW machine item
                        # replaces; the others stay (the replace guard)
                        entry["replace_would_remove_machine"] = would["machine"]
                        entry["replace_kept_machine"] = would["kept_machine"]
                    if write and out["pages_not_assessed"]:
                        entry.update(
                            result="skipped", error="a page was not assessed: nothing stored"
                        )
                    elif write:
                        verifier.require_dob_for_write(births)
                        try:
                            meta = d.get("structured_metadata") or {}
                            res = await clinical_store.store_document(
                                db, patient_id=pid, document_id=d["id"], items=out["items"],
                                document_date=day, birth_dates=births, model=model,
                                # #1100: rows unverified for a reason the source
                                # no longer reports are not kept as missing
                                source=clinical_store.source_state(
                                    _source_reason(meta, d.get("category")),
                                    _source_reason_pages(meta), w.pages,
                                ),
                                **({"replace": True} if replace else {}),
                            )  # fmt: skip
                        except Exception as exc:  # re-running the document replaces it again
                            logger.exception("storing clinical items of doc %s failed", d["id"])
                            entry.update(result="failed", error=type(exc).__name__)
                            if replace:  # removals come last: nothing old was removed
                                _replace_kept(entry, "store_failed", write=True)
                        else:
                            entry.update(
                                result="stored",
                                stored=res["stored"],
                                store_dropped=res["dropped"],
                                rerun=res["rerun"],  # #819 inserted/removed/kept_missing
                            )
                            if res.get("warnings"):  # #819 rerun_lost_many (counts + doc id)
                                entry["warnings"] = [*(entry.get("warnings") or []),
                                                     *res["warnings"]]  # fmt: skip
                            if replace:
                                entry["replace"] = "replaced"
                                entry["replaced_removed"] = {
                                    k: c["replaced_removed"] for k, c in res["stored"].items()
                                    if c.get("replaced_removed")
                                }  # fmt: skip
                    report.append(entry)
                    w.consumed.set()
            finally:
                for w in works:
                    w.consumed.set()
                for t in tasks:  # a no-op unless the job failed or was cancelled
                    t.cancel()
            if write and any(r.get("result") == "stored" for r in report):
                # #1108: lesion rows exist now; journaled decisions find them again
                try:
                    await db.apply_lesion_link_journal(patient_id=pid)
                except Exception as exc:
                    logger.warning("clinical extraction: lesion link journal not applied (%s)",
                                   type(exc).__name__)  # fmt: skip
        job.update(state="done", report={
            "dry_run": not write, "extractor": lx.EXTRACTOR_VERSION,
            "verifier": verifier_clinical.CLINICAL_VERIFIER_VERSION, "dob_known": bool(births),
            "settings": {**cfg.report(), "parallel_docs": parallel,
                         "overrides": _overrides(thinking, sampling, timeout_s, reasoning_marker,
                                                 parallel_docs)},
            "timing": _timing(started, report, parallel),
            "warnings": llm_extract_call.merge_warnings(report) + [
                w for r in report for w in r.get("warnings") or []
                if w.get("warning") == "rerun_lost_many"
            ],
            "totals": _clinical_totals(report), "documents": report,
            **({"replace": True} if replace else {}),
        })  # fmt: skip
    except verifier.NoBirthDateError:
        job.update(state="failed", error="no_birth_date", report={
            "dry_run": not write, "documents": report,
            "message": "no birth date known (README contract or patient context): nothing stored",
        })  # fmt: skip
    except Exception as exc:
        logger.exception("clinical extraction job failed for %s", pid)
        job.update(state="failed", error=type(exc).__name__, report={"documents": report})
    finally:
        job["finished_at"] = datetime.now(UTC).isoformat()
        if job.get("pre_store"):  # the safety copy is part of the record
            job["report"] = {**(job.get("report") or {}), "pre_store": job["pre_store"]}
        if row_id is not None:
            try:
                await db.finish_curated_run(
                    row_id, patient_id=pid,
                    status="ok" if job.get("state") == "done" else "failed",
                    message=job.get("error") or "", report=job.get("report") or {},
                )  # fmt: skip
            except Exception:
                logger.exception("could not persist the clinical extraction job for %s", pid)
        if write:
            await _audit_clinical_write(db, pid, job)
        else:
            await _persist_dry_report(db, pid, job)


async def _audit_clinical_write(db, pid: str, job: dict) -> None:
    """One activity_log row per REAL clinical extraction (as for re-read stores,
    #573): caller, document ids, the pre-store copy, counts per kind and the
    stored rows per target. Counts only — never a value or evidence text."""
    from oncofiles.models import ActivityLogEntry

    report = job.get("report") or {}
    totals = report.get("totals") or {}
    replaced = (totals.get("replace") or {}).get("replaced_removed") or {}
    docs = [d for d in report.get("documents") or [] if isinstance(d, dict)]
    actor = str(job.get("actor") or "unknown")[:120]
    try:
        await db.insert_activity_log(
            ActivityLogEntry(
                patient_id=pid,
                session_id="curated-clinical",
                agent_id=actor,
                tool_name="curated_clinical_extract",
                input_summary=json.dumps(
                    {
                        "by": actor,
                        # keyed hash, never the email itself (#590/#604, migration 085)
                        "caller_email_hash": job.get("caller_email_hash"),
                        "dry_run": False,
                        "pre_store": job.get("pre_store"),
                        "document_ids": [d.get("document_id") for d in job.get("documents") or []],
                        "started_at": job.get("started_at"),
                        "extractor": job.get("extractor"),
                        **({"replace": True} if job.get("replace") else {}),
                    }
                ),  # fmt: skip
                output_summary=json.dumps(
                    {
                        "state": job.get("state"),
                        "results": {
                            r: sum(1 for d in docs if d.get("result") == r)
                            for r in {str(d.get("result")) for d in docs}
                        },
                        "counts": totals.get("counts") or {},
                        "stored": totals.get("stored") or {},
                        **({"replaced_removed": replaced} if job.get("replace") else {}),
                    }
                ),  # fmt: skip
                status="ok" if job.get("state") == "done" else "error",
                error_message=job.get("error"),
                tags=json.dumps(
                    ["curated", "clinical", "real", "pre-store"]
                    + (["auto"] if job.get("auto") else [])
                ),  # fmt: skip
            )
        )
    except Exception:
        logger.exception("could not write the activity_log row for a clinical extraction")


async def _start_clinical(
    ctx: Context,
    document_ids,
    patient_slug,
    *,
    write: bool,
    thinking: str | None = None,
    sampling: str | None = None,
    timeout_s: int | None = None,
    reasoning_marker: str | None = None,
    parallel_docs: int | None = None,
    replace: bool = False,
) -> str:
    from oncofiles import config
    from oncofiles.curated import llm, llm_extract_call
    from oncofiles.curated.llm_extract_clinical import EXTRACTOR_VERSION

    # A/B overrides are for a dry run only: a write never takes them (#767, #770, #773).
    llm_extract_call.refuse_overrides_on_write(
        write=write,
        thinking=thinking,
        sampling=sampling,
        timeout_s=timeout_s,
        reasoning_marker=reasoning_marker,
        parallel_docs=parallel_docs,
    )
    if not isinstance(replace, bool):  # checked on the dry run as well
        return json.dumps({"error": "invalid_value", "param": "replace"})
    if config.LLM_CLINICAL_EXTRACT_DISABLED:
        return json.dumps({"error": "feature_disabled", "switch": "LLM_CLINICAL_EXTRACT_DISABLED"})
    if not llm.configured():
        return json.dumps({"error": "local_model_not_configured"})
    pid = await _resolve_patient_id(patient_slug, ctx)
    db = _get_db(ctx)
    ids = list(dict.fromkeys(int(i) for i in (document_ids or [])))
    if not ids:
        return json.dumps({"error": "missing_field", "param": "document_ids"})
    if len(ids) > CLINICAL_MAX_DOCS:
        return json.dumps({"error": "too_many", "param": "document_ids",
                           "max": CLINICAL_MAX_DOCS, "got": len(ids)})  # fmt: skip
    docs = [r for r in await db.curated_reocr_candidates(patient_id=pid) if r["id"] in ids]
    if not docs:
        return json.dumps({"status": "nothing to do"})

    def busy() -> bool:
        return (
            _reocr_jobs.get(pid, {}).get("state") == "running"
            or (pid in _runs and _runs[pid].get("state") == "running")
            or (write and patient_lock(pid).locked())
        )

    busy_error = json.dumps({"error": "busy"})
    if busy():
        return busy_error
    # Reserve the patient's job slot before any further await, so two calls can
    # never both start a job; released again on every refusal below.
    job = {
        "state": "running", "kind": "clinical_extract" if write else "clinical_preview",
        **({"replace": True} if replace else {}),
        "dry_run": not write, "extractor": EXTRACTOR_VERSION,
        "started_at": datetime.now(UTC).isoformat(), "actor": "mcp",
        "caller_email_hash": caller_email_hash(_caller_email()),
        "overrides": _overrides(thinking, sampling, timeout_s, reasoning_marker, parallel_docs),
        "parallel_docs": llm_extract_call.parallel_docs(parallel_docs),
        "documents": [{"document_id": d["id"], "category": d.get("category")} for d in docs],
    }  # fmt: skip
    with _job_slot(pid, job):
        if write:
            if not await _all_birth_dates(db, pid):
                return json.dumps({"error": "no_birth_date"})
            # Same safety bar as the re-read / re-OCR stores (#573): a verified copy
            # of the DB before anything is written, or no write at all.
            from oncofiles.pre_store import PreStoreError, make_copy

            try:
                job["pre_store"] = await asyncio.to_thread(make_copy, db, "clinical")
            except Exception as exc:
                reason = str(exc) if isinstance(exc, PreStoreError) else type(exc).__name__
                logger.error(
                    "pre-store copy failed for %s (%s): extraction refused", pid[:8], reason
                )
                return json.dumps({"error": "pre_store_failed", "error_type": type(exc).__name__})
        from oncofiles.cloud_guard import local_only

        # The task copies the current context: the WHOLE job (DB writes included,
        # not only the model calls) runs local-only.
        with local_only("curated clinical extraction"), llm_usage.patient_scope(pid):
            _reocr_jobs[pid]["task"] = asyncio.create_task(
                _clinical_job(
                    db,
                    pid,
                    docs,
                    write=write,
                    thinking=thinking,
                    sampling=sampling,
                    timeout_s=timeout_s,
                    reasoning_marker=reasoning_marker,
                    parallel_docs=parallel_docs,
                    **({"replace": True} if replace else {}),
                )
            )
        return json.dumps(
            {k: v for k, v in _reocr_jobs[pid].items() if k != "task"}, ensure_ascii=False
        )


async def curated_clinical_extract_preview(
    ctx: Context,
    document_ids: list[int],
    patient_slug: str | None = None,
    thinking: str | None = None,
    sampling: str | None = None,
    timeout_s: int | None = None,
    reasoning_marker: str | None = None,
    parallel_docs: int | None = None,
) -> str:
    """DRY RUN: what the LOCAL model would extract from curated documents (#726).

    Kinds: diagnoses (ICD code, stage, primary/metastasis), biomarker and
    genomic results, treatment courses, cycles (incl. postponements), medication
    doses, procedures / imaging / radiotherapy, CT lesion sizes and planned dates.
    Each item is checked by a generic verifier (evidence verbatim on the page,
    key tokens inside it, dates printed and not a birth date): machine or
    unverified with reasons. The verifier checks only that the text is printed
    on the page: the interpretation (which line is the diagnosis, a current vs
    a historical regimen) is the model's and is NOT verified. Writes NOTHING.
    Reports per document only counts per kind and reason codes — never values.
    Explicit ``document_ids`` (max 10). Runs in the background; poll
    curated_reocr_status. About a minute per page.

    Args:
        thinking: "on" / "off" overrides LLM_EXTRACT_THINKING for this preview
            only (A/B, #767); null keeps the env setting.
        sampling: "greedy" / "qwen" overrides LLM_EXTRACT_SAMPLING for this
            preview only; null keeps the env setting. Also the dry-only
            "qwen_pp0" (the non-thinking profile with presence_penalty 0;
            never an env value).
        timeout_s: per-call timeout in seconds (int, 30-900) for this preview
            only; null keeps LLM_EXTRACT_TIMEOUT_S.
        reasoning_marker: "on" / "off" overrides LLM_EXTRACT_REASONING_MARKER for this
            preview only (#770): with thinking off, the system message ends
            with the reasoning-off marker (for the LM Studio Prompt Template rule)
            and no /no_think is sent; with thinking on, no marker.
        parallel_docs: documents extracted at once (int, 1-3) for this preview
            only (#773); null keeps LLM_EXTRACT_PARALLEL_DOCS (default 1).
            Each running document holds one LM Studio slot.
        All five are echoed in the report (``settings``), with per-page token
        counts, warnings and ``timing`` (wall-clock seconds of the job next to
        the summed per-page seconds).
    """
    return await _start_clinical(
        ctx, document_ids, patient_slug, write=False, thinking=thinking, sampling=sampling,
        timeout_s=timeout_s, reasoning_marker=reasoning_marker, parallel_docs=parallel_docs,
    )  # fmt: skip


async def curated_clinical_extract(
    ctx: Context,
    document_ids: list[int],
    patient_slug: str | None = None,
    dry_run: bool = True,
    thinking: str | None = None,
    sampling: str | None = None,
    timeout_s: int | None = None,
    reasoning_marker: str | None = None,
    parallel_docs: int | None = None,
    replace: bool = False,
) -> str:
    """Extract diagnoses, biomarkers, treatments, procedures, lesion sizes and
    planned dates from curated documents with the LOCAL model and store them (#726).

    dry_run=true (default) is the same as curated_clinical_extract_preview and
    writes nothing. dry_run=false stores the verified items as conditions,
    stages, biomarker / genomic observations, treatment courses, cycles,
    medication events, procedures, lesion sizes and planned encounters, each
    with its document, page, evidence, verification and a provenance row.
    Stored rows are shown everywhere with ``method = llm-clinical`` and their
    own verification label: the verifier checks only that the text is printed
    on the page, while the interpretation (which line is the diagnosis, a
    current vs a historical regimen) is the model's and is NOT verified.
    Re-running a document replaces only rows this extractor wrote and never
    touches verified or corrected rows. Before writing, a verified safety copy
    of the database is made (pre-store); no copy, no write. Every real run
    leaves an activity_log row (caller, ids, copy, counts). Refused while
    another curated run, re-OCR or extraction is active, or when no birth date
    is known; holds the patient lock; a document with a page the model did not
    assess is not stored. Explicit ``document_ids`` (max 10). Runs in the
    background; poll curated_reocr_status. About a minute per page.

    ``thinking`` / ``sampling`` / ``timeout_s`` / ``reasoning_marker`` /
    ``parallel_docs`` overrides (see curated_clinical_extract_preview) are
    accepted with dry_run=true only; with dry_run=false they are refused
    (error): a write always uses the configured env settings.

    ``replace=true`` (atomic replace, for re-running documents with a newer
    extractor instead of retract + extract): a document whose every page was
    assessed and whose items were stored loses EVERY unprotected row this
    extractor wrote for it before (the set curated_clinical_retract would
    remove; verified / corrected rows and the rows they point to stay). A
    document with a page not assessed, a store error or a skip keeps its old
    rows untouched (``replace: kept_old_rows`` + ``replace_code``). With
    dry_run=true it only reports per document what would be removed
    (``replace_would_remove``) and how many of those rows are machine-verified
    (``replace_would_remove_machine``). Counts only.
    """
    return await _start_clinical(
        ctx, document_ids, patient_slug, write=not dry_run, thinking=thinking, sampling=sampling,
        timeout_s=timeout_s, reasoning_marker=reasoning_marker, parallel_docs=parallel_docs,
        replace=replace,
    )  # fmt: skip


# ── rollback of the clinical extractor's rows (#773 / #726) ───────────────

RETRACT_MAX_DOCS = 50
RETRACT_REASON_MAX = 200
_RETRACT_ANNOTATIONS = {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False}


def _sum_stored(report: list[dict]) -> dict[str, dict[str, int]]:
    totals: dict[str, dict[str, int]] = {}
    for d in report:
        for target, c in (d.get("stored") or {}).items():
            tot = totals.setdefault(target, {})
            for k, n in c.items():
                tot[k] = tot.get(k, 0) + n
    return totals


async def _audit_retract(db, pid: str, job: dict, report: list[dict], *, family: str) -> None:
    """One activity_log row per REAL retract: caller (keyed hash), ids, the
    pre-store copy and counts per target. Never a value, an email or the
    free-text reason (only its length)."""
    from oncofiles.models import ActivityLogEntry

    try:
        await db.insert_activity_log(
            ActivityLogEntry(
                patient_id=pid,
                session_id=f"curated-{family}",
                agent_id="mcp",
                tool_name=f"curated_{family}_retract",
                input_summary=json.dumps(
                    {
                        "by": "mcp",
                        # keyed hash, never the email itself (#590/#604, migration 085)
                        "caller_email_hash": job.get("caller_email_hash"),
                        "dry_run": False,
                        "pre_store": job.get("pre_store"),
                        "document_ids": job.get("document_ids"),
                        "reason_chars": job.get("reason_chars"),
                        "started_at": job.get("started_at"),
                    }
                ),
                output_summary=json.dumps(
                    {
                        "results": {
                            r: sum(1 for d in report if d.get("result") == r)
                            for r in {str(d.get("result")) for d in report}
                        },
                        "stored": _sum_stored(report),
                    }
                ),
                status="ok" if all(d.get("result") == "retracted" for d in report) else "error",
                tags=json.dumps(["curated", family, "retract", "real", "pre-store"]),
            )
        )
    except Exception:
        logger.exception("could not write the activity_log row for a %s retract", family)


async def _retract(
    ctx: Context,
    document_ids,
    patient_slug: str | None,
    dry_run: bool,
    reason: str,
    *,
    family: str,
    retract,
) -> str:
    """Shared body of the user-invoked rollbacks (``curated_clinical_retract``,
    ``curated_lab_retract``): ``retract`` is the store's ``retract_document``,
    ``family`` names the job kind, the pre-store copy and the audit row."""
    from oncofiles.tools._helpers import _is_admin_caller

    if _is_admin_caller() and not patient_slug:
        return json.dumps({"error": "patient_slug_required"})
    pid = await _resolve_patient_id(patient_slug, ctx)
    db = _get_db(ctx)
    try:
        ids = list(dict.fromkeys(int(i) for i in (document_ids or [])))
    except (TypeError, ValueError):
        return json.dumps({"error": "invalid_value", "param": "document_ids"})
    if not ids:
        return json.dumps({"error": "missing_field", "param": "document_ids"})
    if len(ids) > RETRACT_MAX_DOCS:
        return json.dumps({"error": "too_many", "param": "document_ids",
                           "max": RETRACT_MAX_DOCS, "got": len(ids)})  # fmt: skip
    reason = (reason or "").strip()
    if not dry_run:
        if not reason:
            return json.dumps({"error": "missing_field", "param": "reason"})
        if len(reason) > RETRACT_REASON_MAX:
            return json.dumps({"error": "too_long", "param": "reason",
                               "max": RETRACT_REASON_MAX})  # fmt: skip
    owned = await db.get_documents_by_ids(set(ids), patient_id=pid)
    missing = [i for i in ids if i not in owned]
    if missing:  # another patient's id looks exactly like an unknown one
        return json.dumps({"error": "not_found", "document_ids": missing,
                           "message": "nothing was changed"})  # fmt: skip

    if dry_run:
        report = []
        for i in ids:
            res = await retract(db, patient_id=pid, document_id=i, reason="", dry_run=True)
            report.append({"document_id": i, "result": "would_retract", **res})
        return json.dumps(
            {"dry_run": True, "totals": _sum_stored(report), "documents": report},
            ensure_ascii=False,
        )

    if (
        _reocr_jobs.get(pid, {}).get("state") == "running"
        or (pid in _runs and _runs[pid].get("state") == "running")
        or patient_lock(pid).locked()
    ):
        return json.dumps({"error": "busy"})
    # Reserve the patient's job slot before any await (CI deploys wait on it,
    # other jobs see busy); the previous job's record is restored afterwards.
    job = {
        "state": "running", "kind": f"{family}_retract", "dry_run": False,
        "started_at": datetime.now(UTC).isoformat(), "actor": "mcp",
        "caller_email_hash": caller_email_hash(_caller_email()),
        "document_ids": ids, "reason_chars": len(reason),
    }  # fmt: skip
    with _job_slot(pid, job):
        async with patient_lock(pid):
            from oncofiles.pre_store import PreStoreError, make_copy

            try:
                job["pre_store"] = await asyncio.to_thread(make_copy, db, family)
            except Exception as exc:
                why = str(exc) if isinstance(exc, PreStoreError) else type(exc).__name__
                logger.error("pre-store copy failed for %s (%s): retract refused", pid[:8], why)
                return json.dumps({"error": "pre_store_failed", "error_type": type(exc).__name__})
            who = (job["caller_email_hash"] or "mcp")[:12]
            audit_reason = f"retract by {who}: {reason}"
            report = []
            for i in ids:
                try:
                    res = await retract(
                        db, patient_id=pid, document_id=i, reason=audit_reason, dry_run=False
                    )
                except Exception as exc:  # idempotent: calling again retracts the rest
                    logger.exception("%s retract of doc %s failed", family, i)
                    report.append({"document_id": i, "result": "failed", "error": "internal",
                                   "error_type": type(exc).__name__})  # fmt: skip
                else:
                    report.append({"document_id": i, "result": "retracted", **res})
            logger.info(
                "%s retract for %s: %d documents (reason %d chars)",
                family, pid[:8], len(ids), len(reason),
            )  # fmt: skip
            await _audit_retract(db, pid, job, report, family=family)
            return json.dumps(
                {"dry_run": False, "pre_store": job["pre_store"],
                 "totals": _sum_stored(report), "documents": report},
                ensure_ascii=False,
            )  # fmt: skip


async def curated_clinical_retract(
    ctx: Context,
    document_ids: list[int],
    patient_slug: str | None = None,
    dry_run: bool = True,
    reason: str = "",
) -> str:
    """Roll back what curated_clinical_extract stored for documents (#773 / #726).

    Soft-deletes exactly the rows a re-extraction of each document would
    remove: every condition, stage, treatment course, cycle, medication
    event, procedure, biomarker / lesion fact and planned encounter written
    by the clinical LLM extractor (``llm-clinical*``) for that document.
    Verified and corrected rows stay, and so does every row they point to
    (a verified cycle keeps its course). Lab rule facts and anything another
    extractor or a person wrote are never touched. Nothing is hard-deleted;
    running curated_clinical_extract again stores the document anew.

    dry_run=true (default) writes nothing and returns, per document and per
    target, how many rows would be ``removed`` and how many are ``kept``.
    dry_run=false needs a short ``reason`` (max 200 characters), holds the
    patient lock, is refused while a curated run, re-OCR, re-read or
    extraction is active for the patient, makes a verified safety copy of the
    database first (no copy, no change) and leaves one activity_log row
    (ids and counts only). Returns counts only, never values. Works also
    while LLM_CLINICAL_EXTRACT_DISABLED is set and without the local model.

    Args:
        document_ids: 1-50 document ids of this patient. An id that is not
            this patient's is reported as not_found and nothing is changed.
        patient_slug: required for admin callers.
        dry_run: false to actually retract.
        reason: why (required with dry_run=false); kept in the rows' deletion
            audit, never logged.
    """
    from oncofiles.curated import clinical_store

    return await _retract(
        ctx, document_ids, patient_slug, dry_run, reason, family="clinical",
        retract=clinical_store.retract_document,
    )  # fmt: skip


async def curated_clinical_undo_replace(
    ctx: Context,
    document_id: int,
    patient_slug: str | None = None,
    dry_run: bool = True,
    expect_replaced_at: str | None = None,
    reason: str = "",
) -> str:
    """Undo the newest atomic replace (curated_clinical_extract replace=true)
    of ONE document: the exact inverse, never a hard delete.

    The rows that replace inserted (same extractor, created in its run) are
    soft-deleted and the rows it soft-deleted (``replace by …``) are
    restored, in every table: conditions, stages, courses, cycles,
    medication events, procedures, biomarker / lesion facts with their
    codings, planned encounters. Verified / corrected new rows stay.

    dry_run=true (default) writes nothing and returns ``replaced_at`` (the
    run), what would be restored and removed per target. dry_run=false needs
    ``expect_replaced_at`` = that ``replaced_at`` (so an older replace is
    never undone by mistake) and a short ``reason`` (max 200 characters);
    it holds the patient lock, is refused while a curated run, re-OCR,
    re-read or extraction is active, makes a verified safety copy of the
    database first (no copy, no change) and leaves one activity_log row.
    Counts only.

    Args:
        document_id: The document of this patient (else not_found).
        patient_slug: required for admin callers.
        dry_run: false to undo.
        expect_replaced_at: required with dry_run=false: the dry run's
            ``replaced_at``.
        reason: why (required with dry_run=false); kept in the deletion audit.
    """
    from oncofiles.curated import clinical_store

    if dry_run:
        return await _retract(
            ctx, [document_id], patient_slug, True, reason, family="clinical",
            retract=_undo_call(clinical_store, None),
        )  # fmt: skip
    if not expect_replaced_at:
        return json.dumps({"error": "missing_field", "param": "expect_replaced_at"})
    return await _retract(
        ctx, [document_id], patient_slug, False, reason, family="clinical",
        retract=_undo_call(clinical_store, str(expect_replaced_at)),
    )  # fmt: skip


def _undo_call(clinical_store, expect: str | None):
    """``undo_replace_document`` shaped as a ``_retract`` callback (same
    patient scope, busy check, lock, pre-store copy and audit row)."""

    async def call(db, *, patient_id: str, document_id: int, reason: str, dry_run: bool) -> dict:
        res = await clinical_store.undo_replace_document(
            db, patient_id=patient_id, document_id=document_id, reason=reason,
            dry_run=dry_run, expect_replaced_at=expect,
        )  # fmt: skip
        return {"undo": res, "stored": {}}

    return call


# ── WRITE path for LLM lab facts (#714 phase 2b for labs), OFF by default ──
#
# ``curated_lab_extract`` runs the same model work as the lab shadow
# (``_lab_shadow_work``) and, on a real run, stores the verified facts through
# ``curated.lab_store`` — the ONLY caller of ``lab_store.store_document``
# (lock test in tests/test_llm_lab_write.py). A real run is refused unless
# ``LLM_LAB_WRITE_ENABLED=true``; enabling it is a maintainer decision after
# the dry-run agreement scorecard (``gate``) is good on the rule-parser formats.

LAB_MAX_DOCS = 10
# one bucket per fact (``llm_extract.bucket_facts``, #826)
_LAB_GATE_KEYS = ("agree", "value_mismatch", "date_mismatch", "rule_only", "llm_only",
                  "parser_crosscheck")  # fmt: skip
_LAB_SUM_KEYS = (
    "rule_facts", "llm_facts", "llm_machine", "llm_unverified", "agree_machine",
    "pages_used", "pages_truncated", "dates_unchecked_no_dob", *_LAB_GATE_KEYS,
    # the LLM-only buckets: not comparable, but every bucket is summed (#933)
    "llm_no_value", "llm_uncoded",
    # #1363: date_mismatch by the LLM fact's own date (sum = date_mismatch)
    *_DATE_MISMATCH_KEYS,
)  # fmt: skip


def _add_counts(into: dict, counts: dict | None) -> None:
    for k, n in (counts or {}).items():
        into[k] = into.get(k, 0) + int(n or 0)


def _lab_totals(report: list[dict]) -> dict:
    """Sums over the documents: agreement with the rule facts (the write gate),
    stored / would-store / skipped counts per document. Counts and codes only."""
    compared = [r for r in report if "agree" in r]
    totals: dict = {k: sum(int(r.get(k) or 0) for r in compared) for k in _LAB_SUM_KEYS}
    totals["pages_not_assessed"] = sum(len(r.get("pages_not_assessed") or []) for r in compared)
    # the gate: only documents that hold rule facts can show agreement
    gated = [r for r in compared if r.get("rule_facts")]
    gate: dict = {k: sum(int(r.get(k) or 0) for r in gated) for k in _LAB_GATE_KEYS}
    rule_facts = sum(int(r.get("rule_facts") or 0) for r in gated)
    by_code: dict[str, dict] = {}
    for r in gated:
        for code, c in (r.get("agreement_by_code") or {}).items():
            _add_counts(by_code.setdefault(code, {}), c)
    gate.update(
        documents_with_rule_facts=len(gated), rule_facts=rule_facts,
        agreement_rate=round(gate["agree"] / rule_facts, 3) if rule_facts else None,
        value_mismatch_rate=round(gate["value_mismatch"] / rule_facts, 3) if rule_facts else None,
        by_code=dict(sorted(by_code.items())),
    )  # fmt: skip
    stored: dict = {}
    would: dict = {}
    skipped: dict = {}
    for r in report:
        _add_counts(stored, r.get("stored"))
        _add_counts(would, r.get("would_store"))
        _add_counts(skipped, r.get("skipped"))
    return {
        "documents": len(report),
        "stored_documents": sum(1 for r in report if r.get("result") == "stored"),
        **totals, "gate": gate, "would_store": would, "skipped": skipped, "stored": stored,
    }  # fmt: skip


def _lab_write_allowed(*, auto: bool) -> bool:
    """May a lab job write? The manual tool needs ``LLM_LAB_WRITE_ENABLED``;
    the automatic post-filing stage (#1137) needs ``AUTO_EXTRACT_ENABLED``."""
    from oncofiles import auto_extract_loop, config

    if auto:
        return auto_extract_loop.settings().enabled
    return config.LLM_LAB_WRITE_ENABLED


def _job_parallel(parallel_docs: int | None, auto_parallel: int | None) -> int:
    """Documents extracted at once: the automatic stage's own setting (#1137),
    else the preview override / ``LLM_EXTRACT_PARALLEL_DOCS`` (#773); [1, 3]."""
    from oncofiles.curated import llm_extract_call

    if auto_parallel is not None:
        lo, hi = llm_extract_call.PARALLEL_DOCS_MIN, llm_extract_call.PARALLEL_DOCS_MAX
        return max(lo, min(hi, int(auto_parallel)))
    return llm_extract_call.parallel_docs(parallel_docs)


async def _lab_job(
    db,
    pid: str,
    docs: list[dict],
    *,
    write: bool,
    thinking: str | None = None,
    sampling: str | None = None,
    timeout_s: int | None = None,
    reasoning_marker: str | None = None,
    parallel_docs: int | None = None,
    auto: bool = False,
    auto_parallel: int | None = None,
    code_proposals: str | None = None,
) -> None:
    """LLM lab extraction of each document + the generic verifier, compared with
    the stored rule facts (the shadow metrics), and on a write stored through
    ``lab_store``. A dry run writes NOTHING. A write holds the patient lock,
    refuses without a known birth date or with ``LLM_LAB_WRITE_ENABLED`` off,
    and stores nothing for a document with a page that was not assessed. All
    DB reads before the model phase; every store on the event loop in input
    order (never in a worker thread); local only.

    ``auto`` (#1137, maintainer decision 2026-12-04): the automatic post-filing
    stage writes while ``AUTO_EXTRACT_ENABLED`` is on, whatever
    ``LLM_LAB_WRITE_ENABLED`` says (that switch keeps gating the manual tool);
    ``auto_parallel`` is its ``AUTO_EXTRACT_PARALLEL_DOCS``."""
    from oncofiles import config
    from oncofiles.curated import lab_store, llm, llm_extract, llm_extract_call, verifier
    from oncofiles.curated.facts_rules import Vocabulary

    llm_extract_call.refuse_overrides_on_write(
        write=write, thinking=thinking, sampling=sampling, timeout_s=timeout_s,
        reasoning_marker=reasoning_marker, parallel_docs=parallel_docs,
        code_proposals=code_proposals,
    )  # fmt: skip
    started = time.monotonic()
    cfg = llm_extract_call.settings(thinking, sampling, timeout_s, reasoning_marker,
                                    code_proposals=code_proposals)  # fmt: skip
    parallel = _job_parallel(parallel_docs, auto_parallel if auto else None)
    job = _reocr_jobs[pid]
    if write and not _lab_write_allowed(auto=auto):  # refused at the tool already
        job.update(state="failed", error="write_disabled",
                   finished_at=datetime.now(UTC).isoformat())  # fmt: skip
        return
    row_id = (
        await db.insert_curated_run(patient_id=pid, dry_run=False, trigger="lab") if write else None
    )
    if row_id is not None:
        job["run_row_id"] = row_id  # read an older batch by id
    report: list[dict] = []
    births: set[str] = set()
    try:
        async with patient_lock(pid) if write else contextlib.nullcontext():
            births = await _all_birth_dates(db, pid)
            if write:
                verifier.require_dob_for_write(births)
            vocab = Vocabulary.from_rows(await db.fact_code_vocabulary())
            # #1162: the model the lab extractor is routed to (extracted_by)
            model = llm.model_for("extract_lab") if config.LOCAL_LLM_MODEL else None
            # rule facts only: the LLM lab rows are not part of the comparison
            stored = await db.fact_verification_rows(patient_id=pid)
            name = "curated LLM lab write" if write else "curated LLM lab preview"
            works = [await _lab_shadow_work(db, pid, d, vocab=vocab, births=births, cfg=cfg,
                                            job_name=name) for d in docs]  # fmt: skip
            tasks = _start_extractions(works, parallel=parallel, hold_until_consumed=write)
            try:
                for w in works:
                    await _wait_done(w)
                    d = w.d
                    entry = _lab_shadow_entry(w, stored)  # adds transcription reasons in place
                    if entry.get("result") != "compared":
                        report.append(entry)
                        w.consumed.set()
                        continue
                    rows = [r for r in stored if r["source_document_id"] == d["id"]]
                    smeta = d.get("structured_metadata") or {}
                    cross = verifier.transcription_pages(
                        rows, _source_reason(smeta, d.get("category")), [n for n, _ in w.pages],
                        _source_reason_pages(smeta),
                    )  # fmt: skip
                    entry["agreement_by_code"] = llm_extract.agreement_by_code(
                        rows, w.out["facts"], not_assessed_pages=w.out["pages_not_assessed"],
                        crosscheck_pages=cross,
                    )  # fmt: skip
                    source = lab_store.SourceState(
                        frozenset(births), _source_reason(smeta, d.get("category")),
                        _source_reason_pages(smeta), d.get("category"), dict(w.pages),
                    )  # fmt: skip
                    plan = await lab_store.plan_document(
                        db, patient_id=pid, document_id=d["id"], facts=w.out["facts"], source=source
                    )
                    entry.update(result="previewed", would_store=plan["would_store"],
                                 skipped=plan["skipped"], rerun=plan["rerun"])  # fmt: skip
                    if write and w.out["pages_not_assessed"]:
                        entry.update(
                            result="skipped", error="a page was not assessed: nothing stored"
                        )
                    elif write:
                        verifier.require_dob_for_write(births)
                        try:
                            res = await lab_store.store_document(
                                db, patient_id=pid, document_id=d["id"], facts=w.out["facts"],
                                birth_dates=births, model=model, source=source,
                            )  # fmt: skip
                        except Exception as exc:  # re-running the document replaces it again
                            logger.exception("storing LLM lab facts of doc %s failed", d["id"])
                            entry.update(result="failed", error=type(exc).__name__)
                        else:
                            entry.update(result="stored", stored=res["stored"],
                                         skipped=res["skipped"])  # fmt: skip
                    report.append(entry)
                    w.consumed.set()
            finally:
                for w in works:
                    w.consumed.set()
                for t in tasks:  # a no-op unless the job failed or was cancelled
                    t.cancel()
        job.update(state="done", report={
            "dry_run": not write, "extractor": llm_extract.EXTRACTOR_VERSION,
            "writer": lab_store.WRITER_VERSION, "verifier": verifier.VERIFIER_VERSION,
            "dob_known": bool(births), "write_enabled": config.LLM_LAB_WRITE_ENABLED,
            "automatic": auto,
            "settings": {**cfg.report(), "parallel_docs": parallel,
                         "overrides": _overrides(thinking, sampling, timeout_s, reasoning_marker,
                                                 parallel_docs)},
            "timing": _timing(started, report, parallel),
            "warnings": llm_extract_call.merge_warnings(
                [r for r in report if r.get("result") != "failed"]
            ),
            "totals": _lab_totals(report), "documents": report,
        })  # fmt: skip
    except verifier.NoBirthDateError:
        job.update(state="failed", error="no_birth_date", report={
            "dry_run": not write, "documents": report,
            "message": "no birth date known (README contract or patient context): nothing stored",
        })  # fmt: skip
    except Exception as exc:
        logger.exception("LLM lab job failed for %s", pid)
        job.update(state="failed", error=type(exc).__name__, report={"documents": report})
    finally:
        job["finished_at"] = datetime.now(UTC).isoformat()
        if job.get("pre_store"):  # the safety copy is part of the record
            job["report"] = {**(job.get("report") or {}), "pre_store": job["pre_store"]}
        if row_id is not None:
            try:
                await db.finish_curated_run(
                    row_id, patient_id=pid,
                    status="ok" if job.get("state") == "done" else "failed",
                    message=job.get("error") or "", report=job.get("report") or {},
                )  # fmt: skip
            except Exception:
                logger.exception("could not persist the LLM lab job for %s", pid)
        if write:
            await _audit_lab_write(db, pid, job)
        else:
            await _persist_dry_report(db, pid, job)


async def _audit_lab_write(db, pid: str, job: dict) -> None:
    """One activity_log row per REAL lab write: caller (keyed hash), document
    ids, the pre-store copy, results and stored / skipped counts. Counts only —
    never a value, a label or evidence text."""
    from oncofiles.models import ActivityLogEntry

    report = job.get("report") or {}
    totals = report.get("totals") or {}
    docs = [d for d in report.get("documents") or [] if isinstance(d, dict)]
    actor = str(job.get("actor") or "unknown")[:120]
    try:
        await db.insert_activity_log(
            ActivityLogEntry(
                patient_id=pid,
                session_id="curated-lab",
                agent_id=actor,
                tool_name="curated_lab_extract",
                input_summary=json.dumps(
                    {
                        "by": actor,
                        "caller_email_hash": job.get("caller_email_hash"),
                        "dry_run": False,
                        "pre_store": job.get("pre_store"),
                        "document_ids": [d.get("document_id") for d in job.get("documents") or []],
                        "started_at": job.get("started_at"),
                        "extractor": job.get("extractor"),
                        "writer": job.get("writer"),
                    }
                ),  # fmt: skip
                output_summary=json.dumps(
                    {
                        "state": job.get("state"),
                        "results": {
                            r: sum(1 for d in docs if d.get("result") == r)
                            for r in {str(d.get("result")) for d in docs}
                        },
                        "stored": totals.get("stored") or {},
                        "skipped": totals.get("skipped") or {},
                    }
                ),  # fmt: skip
                status="ok" if job.get("state") == "done" else "error",
                error_message=job.get("error"),
                tags=json.dumps(
                    ["curated", "lab", "real", "pre-store"] + (["auto"] if job.get("auto") else [])
                ),  # fmt: skip
            )
        )
    except Exception:
        logger.exception("could not write the activity_log row for an LLM lab write")


# ── automatic post-filing extraction (#1137) ────────────────────────────
#
# Maintainer decision 2026-12-04: LLM lab facts and clinical facts are written
# automatically after filing, labelled by the verifiers, on the LOCAL model.
# The loop and its flags live in ``oncofiles.auto_extract_loop`` (off by
# default); the document work goes through the very write jobs of the manual
# tools (``_lab_job`` / ``_clinical_job``), so every write rule holds: the
# pre-store copy (one per pass, before the first write), the patient lock,
# ``require_dob_for_write``, a ``curated_runs`` row and one ``activity_log``
# row per job (actor ``auto``, tag ``auto``).

_AUTO_ACTOR = "auto (#1137)"
_AUTO_NO_DOB_RECHECK_S = 3600
_auto_no_dob: dict[str, float] = {}  # pid -> monotonic time of the last "no DOB"


def _auto_code(text: str | None) -> str:
    """A job-report error → a short code (never text from a document)."""
    raw = str(text or "").strip()
    if raw.startswith("a page was not assessed"):
        return "page_not_assessed"
    code = re.sub(r"[^a-z0-9_]+", "_", raw.lower()).strip("_")[:40]
    return code or "unknown"


MODEL_UNAVAILABLE = "model_unavailable"  # result code of a model outage (no attempt)


def _auto_outage(entry: dict) -> bool:
    """Was every failed model call of this document a model outage
    (``llm_extract_call.model_unavailable``: unreachable, timeout, lane busy,
    HTTP 5xx), so the document itself was never really tried?"""
    diags = [v for v in (entry.get("page_diagnostics") or {}).values()
             if isinstance(v, dict) and v.get("error_kind")]  # fmt: skip
    return bool(diags) and all(v.get("model_unavailable") is True for v in diags)


def _auto_outcome(entry: dict | None, job: dict) -> tuple[str, str] | None:
    """(state, code) of one document after a job; None = not attempted (stopping)."""
    if entry is None:
        return "failed", _auto_code(job.get("error") or "no_result")
    result, error = entry.get("result"), entry.get("error")
    if result == "stored":
        return "done", "stored"
    if result == "skipped" and error == "stopping":
        return None
    if result == "skipped" and _auto_code(error) == "page_not_assessed":
        return "failed", MODEL_UNAVAILABLE if _auto_outage(entry) else "page_not_assessed"
    if result == "skipped":
        return "skipped", _auto_code(entry.get("reason") or error)
    return "failed", _auto_code(error or result)


def _auto_patient_reason(pid: str) -> str | None:
    """Why the automatic stage leaves this patient alone right now, or None:
    any curated work of the patient (run, job, restore, lock), or settled inbox
    work that the curated run has not filed yet (filing goes first)."""
    if patient_work_reason(pid):
        return "patient_busy"
    st = _probe_stats.get(pid)
    if st is not None and (st.pending_inbox_count or 0) - (st.parked_count or 0) > 0:
        return "curated_pending"
    return None


def _auto_due(row: dict | None, now: datetime, *, in_window: bool = True) -> bool:
    """Does this stage still need a run (no row, or a failed row that is due)?

    A document indexed before ``AUTO_EXTRACT_SINCE`` (``in_window`` false) runs
    a stage only while an operator requeued it (``requeued_at``, see
    ``auto_extract_requeue``)."""
    from oncofiles import auto_extract_loop as ax

    if row is None:
        return in_window
    if not in_window and not row.get("requeued_at"):
        return False
    if row.get("state") != "failed" or int(row.get("attempts") or 0) >= ax.MAX_ATTEMPTS:
        return False
    return str(row.get("next_attempt_at") or "") <= now.strftime("%Y-%m-%dT%H:%M:%SZ")


async def _auto_job(db, pid: str, docs: list[dict], stage: str, *, pre_store: str,
                    parallel: int) -> dict:  # fmt: skip
    """Run ONE write job of ``stage`` for ``docs`` of one patient through the
    manual tools' job function; returns the finished job record."""
    from oncofiles.cloud_guard import local_only
    from oncofiles.curated import lab_store
    from oncofiles.curated import llm_extract_clinical as lx

    version = lab_store.WRITER_VERSION if stage == "lab" else lx.EXTRACTOR_VERSION
    _reocr_jobs[pid] = job = {
        "state": "running", "kind": f"auto_{stage}", "dry_run": False, "auto": True,
        "extractor": version, "writer": version if stage == "lab" else None,
        "started_at": datetime.now(UTC).isoformat(), "actor": _AUTO_ACTOR,
        "caller_email_hash": None, "pre_store": pre_store, "parallel_docs": parallel,
        "documents": [{"document_id": d["id"], "category": d.get("category")} for d in docs],
    }  # fmt: skip
    with local_only("curated auto extraction"), llm_usage.patient_scope(pid):
        if stage == "lab":
            await _lab_job(db, pid, docs, write=True, auto=True, auto_parallel=parallel)
        else:
            await _clinical_job(db, pid, docs, write=True, auto_parallel=parallel)
    job["version"] = version
    return job


async def _auto_record(db, pid: str, docs: list[dict], stage: str, job: dict, counts) -> None:
    """Persist each document's outcome of one job (codes only)."""
    from oncofiles import auto_extract_loop as ax

    entries = {e.get("document_id"): e for e in (job.get("report") or {}).get("documents") or []
               if isinstance(e, dict)}  # fmt: skip
    now = datetime.now(UTC)
    for d in docs:
        outcome = _auto_outcome(entries.get(d["id"]), job)
        if outcome is None:
            counts["stopped"] += 1
            continue
        state, code = outcome
        before = (await db.auto_extract_states(patient_id=pid, document_id=d["id"])).get(stage)
        tries = int((before or {}).get("attempts") or 0)
        outage = code == MODEL_UNAVAILABLE
        await db.record_auto_extract(
            patient_id=pid, document_id=d["id"], stage=stage, state=state, result_code=code,
            extractor_version=job.get("version"),
            next_attempt_at=ax.next_attempt_at(tries, now) if state == "failed" else None,
            count_attempt=not outage,  # a model outage is not the document's attempt
        )  # fmt: skip
        if outage:
            counts[MODEL_UNAVAILABLE] += 1
        else:
            counts[f"{stage}_{state}"] += 1
        logger.info("auto_extract %s doc %s %s: %s/%s", pid[:8], d["id"], stage, state, code)


async def _extract_calls_today(db, pid: str) -> int:
    """Extraction calls that count against this patient's daily budget."""
    from oncofiles import auto_extract_loop as ax
    from oncofiles import llm_usage

    async def used(one: str) -> int:
        return await llm_usage.calls_today(db, one, ax.EXTRACT_CALLERS)

    return await _with_account_share(db, pid, used)


async def _over_call_budget(db, patient_ids: set[str]) -> set[str]:
    """The patients whose extraction calls of this UTC day are used up. No state
    row is written for them, their documents are due again the next day."""
    from oncofiles import auto_extract_loop as ax

    budget = ax.daily_call_budget()
    if budget <= 0:
        return set()
    return {pid for pid in sorted(patient_ids) if await _extract_calls_today(db, pid) >= budget}


async def _auto_ready_patients(db, plan: list, counts) -> list[tuple[str, list[dict]]]:
    """The planned patients that may run now (not busy, a birth date known)."""
    ready: list[tuple[str, list[dict]]] = []
    for pid, picked in plan:
        if reason := _auto_patient_reason(pid):
            counts[f"deferred_{reason}"] += 1
            continue
        seen = _auto_no_dob.get(pid)
        if seen is not None and time.monotonic() - seen < _AUTO_NO_DOB_RECHECK_S:
            counts["deferred_no_birth_date"] += 1
            continue
        if not await _all_birth_dates(db, pid):
            _auto_no_dob[pid] = time.monotonic()
            counts["deferred_no_birth_date"] += 1
            continue
        _auto_no_dob.pop(pid, None)
        ready.append((pid, picked))
    return ready


async def _auto_patient(db, pid: str, picked: list[dict], *, pre_store: str, parallel: int,
                        now: datetime, counts) -> bool:  # fmt: skip
    """One patient of a pass: a lab job, then a clinical job, for the picked
    documents still due. False when the pass must stop (shutdown, or the local
    model was unavailable)."""
    from oncofiles import auto_extract_loop as ax
    from oncofiles import config
    from oncofiles.curated import llm_lanes

    ids = {r["document_id"] for r in picked}
    in_window = {r["document_id"]: bool(r.get("in_window", 1)) for r in picked}
    docs = [d for d in await db.curated_reocr_candidates(patient_id=pid) if d["id"] in ids]
    counts["documents"] += len(docs)
    for stage in ax.STAGES:
        if _stopping.is_set():
            counts["stopped"] += 1
            return False
        if stage == "clinical" and config.LLM_CLINICAL_EXTRACT_DISABLED:
            counts["clinical_disabled"] += 1
            continue
        todo = []
        for d in docs:
            if stage in ax.stages_for(d.get("category")):
                row = (await db.auto_extract_states(patient_id=pid, document_id=d["id"])).get(stage)
                if _auto_due(row, now, in_window=in_window.get(d["id"], True)):
                    todo.append(d)
        if not todo:
            continue
        await asyncio.to_thread(llm_lanes.yield_to_interactive)  # a waiting chat goes first
        if reason := _auto_patient_reason(pid):
            counts[f"deferred_{reason}"] += 1
            return True
        budget = ax.daily_call_budget()
        if budget > 0:  # asked again before every job: the earlier one spent calls
            used = await _extract_calls_today(db, pid)
            if used >= budget:
                counts["deferred_daily_call_budget"] += 1
                return True
            if used * 2 >= budget:
                # Past half of the day one document at a time; the rest is due in
                # the next pass. A document is never cut in the middle: it would
                # start over (its size is bounded by ``llm_input.MAX_MODEL_PAGES``).
                todo = todo[:1]
        job = await _auto_job(db, pid, todo, stage, pre_store=pre_store, parallel=parallel)
        outages_before = counts[MODEL_UNAVAILABLE]
        await _auto_record(db, pid, todo, stage, job, counts)
        if counts[MODEL_UNAVAILABLE] > outages_before:  # the model is down: try again later
            counts["stopped_model_unavailable"] += 1
            return False
    return True


async def auto_extract_pass(db) -> Counter:
    """One pass of the automatic post-filing extraction (#1137); see
    ``oncofiles.auto_extract_loop``. Patients one after another, new users
    first. Returns counts and codes only."""
    from oncofiles import auto_extract_loop as ax
    from oncofiles.curated import llm

    counts: Counter = Counter()
    cfg = ax.settings()
    if not cfg.enabled:
        counts["disabled"] += 1
        return counts
    if cfg.since is None:
        counts["since_missing"] += 1
        return counts
    if not llm.configured():
        counts["no_model"] += 1
        return counts
    if _stopping.is_set():
        counts["stopped"] += 1
        return counts
    from oncofiles.curated import quiet_window

    if quiet_window.active():  # no state row is written: no attempt, no backoff
        counts[quiet_window.REASON] += 1
        return counts
    patient_ids = None
    if cfg.patients:
        patient_ids = []
        for slug in cfg.patients:
            p = await db.get_patient_by_slug(slug)
            if p is not None:
                patient_ids.append(p.patient_id)
    now = datetime.now(UTC)
    over: set[str] = set()
    while True:  # the patients over their day's calls never fill the candidate list
        rows = await db.auto_extract_candidates(
            since=cfg.since, now=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            lab_categories=ax.LAB_CATEGORIES, clinical_skip_categories=ax.CLINICAL_SKIP_CATEGORIES,
            max_attempts=ax.MAX_ATTEMPTS, patient_ids=patient_ids, without_patient_ids=sorted(over),
        )  # fmt: skip
        found = await _over_call_budget(db, {r["patient_id"] for r in rows})
        if not found:
            break
        over |= found
    if over:
        counts["deferred_daily_call_budget"] = len(over)
    counts["candidates"] = len(rows)
    # documents whose stage gave up (out of attempts): counted every pass, so
    # the operator sees them on /readiness (they are never candidates again)
    for stage, n in (await db.auto_extract_gave_up_counts(max_attempts=ax.MAX_ATTEMPTS)).items():
        counts[f"gave_up_{stage}"] = n
    if not rows:
        return counts
    plan = ax.plan(rows, now=now, active_onboarding=_onboarding_active, onboarding=set(_onboarding))
    ready = await _auto_ready_patients(db, plan, counts)
    if not ready:
        return counts
    from oncofiles.pre_store import PreStoreError, make_copy

    try:  # one verified copy before the pass writes anything, or no write at all
        pre_store = await asyncio.to_thread(make_copy, db, "auto")
    except Exception as exc:
        reason = str(exc) if isinstance(exc, PreStoreError) else type(exc).__name__
        logger.error("auto_extract: pre-store copy failed (%s): nothing written", reason)
        counts["pre_store_failed"] += 1
        return counts
    for pid, picked in ready:
        if not await _auto_patient(db, pid, picked, pre_store=pre_store,
                                   parallel=cfg.parallel_docs, now=now, counts=counts):  # fmt: skip
            break
    return counts


# ── explicit requeue of the automatic stage (#1137 follow-up) ──────────
#
# Nothing re-runs a finished automatic stage by itself (the stored extractor
# version is never compared). After a vocabulary or extractor improvement a
# maintainer sends chosen documents back with this operator tool; the
# old-document backfill (documents indexed before AUTO_EXTRACT_SINCE) is a
# separate, explicit choice per call. Rows only change state (#734).

REQUEUE_MAX_DOCS = 50
REQUEUE_BACKFILL_MAX = 200
REQUEUE_REASON_MAX = 200


async def _audit_auto_extract_requeue(db, pid: str, out: dict, *, caller_hash) -> None:
    from oncofiles.models import ActivityLogEntry

    try:
        await db.insert_activity_log(
            ActivityLogEntry(
                patient_id=pid,
                session_id="auto-extract-requeue",
                agent_id="mcp",
                tool_name="auto_extract_requeue",
                input_summary=json.dumps(
                    {
                        "caller_email_hash": caller_hash,
                        "dry_run": False,
                        "mode": out.get("mode"),
                        "stages": out.get("stages"),
                    }
                ),  # fmt: skip
                output_summary=json.dumps({k: out.get(k) for k in ("counts", "remaining")}),
                duration_ms=0,
                status="ok",
                tags='["auto_extract","curated","1137"]',
            )
        )
    except Exception:
        logger.exception("could not write the activity_log row for an auto extract requeue")


async def auto_extract_requeue_for(
    db, pid: str, *, document_ids: list[int] | None = None, stages=("lab", "clinical"),
    include_before_since: bool = False, dry_run: bool = True, caller_hash: str | None = None,
) -> dict:  # fmt: skip
    """Plan (and with ``dry_run`` false apply) a requeue of the automatic
    post-filing extraction for ONE patient; see ``auto_extract_requeue``.
    Returns counts and document ids only."""
    from oncofiles import auto_extract_loop as ax

    cfg = ax.settings()
    wanted = tuple(dict.fromkeys(str(x).strip().lower() for x in (stages or ())))
    if not wanted or any(x not in ax.STAGES for x in wanted):
        return {"error": "invalid_value", "param": "stages", "allowed": list(ax.STAGES)}
    out: dict = {"dry_run": dry_run, "stages": list(wanted),
                 "auto_extract": {"enabled": cfg.enabled, "since": cfg.since}}  # fmt: skip
    if document_ids is not None:
        try:
            ids = list(dict.fromkeys(int(i) for i in document_ids))
        except (TypeError, ValueError):
            return {"error": "invalid_value", "param": "document_ids"}
        if not ids:
            return {"error": "missing_field", "param": "document_ids"}
        if len(ids) > REQUEUE_MAX_DOCS:
            return {"error": "too_many", "param": "document_ids",
                    "max": REQUEUE_MAX_DOCS, "got": len(ids)}  # fmt: skip
        rows, _ = await db.auto_extract_requeue_targets(patient_id=pid, document_ids=ids)
        missing = sorted(set(ids) - {r["document_id"] for r in rows})
        if missing:  # another patient's id looks exactly like an unknown one
            return {"error": "not_found", "document_ids": missing,
                    "message": "nothing was changed"}  # fmt: skip
        out["mode"] = "documents"
        remaining = 0
    else:
        if not include_before_since:
            return {"error": "missing_field", "param": "document_ids"}
        if cfg.since is None:
            return {"error": "since_missing", "message": "nothing was changed"}
        rows, total = await db.auto_extract_requeue_targets(
            patient_id=pid, before=cfg.since, limit=REQUEUE_BACKFILL_MAX
        )
        out["mode"] = "backfill_before_since"
        remaining = max(0, total - len(rows))
    per_stage = {st: {"requeue": [], "insert": []} for st in wanted}
    not_curated: list[int] = []
    not_applicable: list[int] = []
    items: list[tuple[int, str]] = []
    for r in rows:
        doc_id = int(r["document_id"])
        if not r.get("curated"):
            not_curated.append(doc_id)
            continue
        stages_here = [st for st in wanted if st in ax.stages_for(r.get("category"))]
        if not stages_here:
            not_applicable.append(doc_id)
            continue
        existing = await db.auto_extract_states(patient_id=pid, document_id=doc_id)
        for st in stages_here:
            per_stage[st]["requeue" if st in existing else "insert"].append(doc_id)
            items.append((doc_id, st))
    out["per_stage"] = {st: {"requeue": len(v["requeue"]), "insert": len(v["insert"]),
                             "document_ids": sorted(set(v["requeue"] + v["insert"]))}
                        for st, v in per_stage.items()}  # fmt: skip
    out["not_curated"] = not_curated
    out["not_applicable"] = not_applicable
    out["remaining"] = remaining
    out["counts"] = {
        "documents": len({d for d, _ in items}),
        "stage_rows": len(items),
        "not_curated": len(not_curated),
        "not_applicable": len(not_applicable),
    }
    if dry_run:
        out["result"] = "previewed"
        return out
    if reason := patient_work_reason(pid):
        return {**out, "error": "busy", "busy_reason": reason, "message": "nothing was changed"}
    applied = await db.requeue_auto_extract(patient_id=pid, items=items) if items else {
        "requeued": 0, "inserted": 0}  # fmt: skip
    out["counts"].update(applied)
    out["result"] = "requeued"
    # counts only: the patient is in the activity_log row, not the log line
    logger.info("auto_extract requeue: %s", out["counts"])
    await _audit_auto_extract_requeue(db, pid, out, caller_hash=caller_hash)
    return out


async def auto_extract_requeue(
    ctx: Context,
    patient_slug: str,
    document_ids: list[int] | None = None,
    stages: list[str] | None = None,
    include_before_since: bool = False,
    dry_run: bool = True,
    reason: str = "",
) -> str:
    """ADMIN: send curated documents back to the automatic post-filing
    extraction (#1137), e.g. after a vocabulary or extractor improvement.

    Nothing re-runs a finished automatic stage by itself; this is the explicit
    way. With ``document_ids`` (at most 50): those documents of THIS patient
    (an id of another patient is ``not_found`` and nothing changes). Without
    them the call is refused unless ``include_before_since=true``, which takes
    the patient's curated documents indexed before AUTO_EXTRACT_SINCE that the
    automatic stage never touched (at most 200 per call, ``remaining`` says
    how many more): the old-document backfill, a maintainer decision per call.

    Each applicable stage (``stages``, default lab and clinical; a stage the
    document's category does not get is skipped) is set to state ``failed``,
    code ``requeued``, attempts 0, due now; a missing row is inserted. No row
    is ever deleted. The loop still runs only with AUTO_EXTRACT_ENABLED=true
    and still waits while the patient is busy. Dry run (default) reports
    counts per stage and the document ids; a real run (dry_run=false) needs
    ``reason`` (at most 200 characters, never stored or logged), is refused
    while any curated work of the patient runs, and writes one activity_log
    row (counts, stages, caller hash). ``patient_slug`` is required.
    """
    from oncofiles.tools._helpers import _require_admin_or_raise

    try:
        _require_admin_or_raise("auto_extract_requeue")
    except ValueError:
        return json.dumps({"error": "forbidden"})
    if not (patient_slug or "").strip():
        return json.dumps({"error": "patient_slug_required"})
    reason = (reason or "").strip()
    if not dry_run:
        if not reason:
            return json.dumps({"error": "missing_field", "param": "reason"})
        if len(reason) > REQUEUE_REASON_MAX:
            return json.dumps({"error": "too_long", "param": "reason",
                               "max": REQUEUE_REASON_MAX})  # fmt: skip
    pid = await _resolve_patient_id(patient_slug, ctx)
    out = await auto_extract_requeue_for(
        _get_db(ctx), pid, document_ids=document_ids,
        stages=tuple(stages) if stages is not None else ("lab", "clinical"),
        include_before_since=bool(include_before_since), dry_run=bool(dry_run),
        caller_hash=caller_email_hash(_caller_email()),
    )  # fmt: skip
    return json.dumps(out, ensure_ascii=False, default=str)


async def curated_lab_extract(
    ctx: Context,
    document_ids: list[int],
    patient_slug: str | None = None,
    dry_run: bool = True,
    thinking: str | None = None,
    sampling: str | None = None,
    timeout_s: int | None = None,
    reasoning_marker: str | None = None,
    parallel_docs: int | None = None,
    code_proposals: str | None = None,
) -> str:
    """LLM lab facts for curated documents whose lab layout has no rule parser (#714).

    The LOCAL model reads each document's stored page text and lists the printed
    results; the generic verifier marks each machine or unverified with reasons.

    dry_run=true (default) writes NOTHING and reports, per document, the agreement
    with the rule facts already stored (agree / value_mismatch / rule_only /
    llm_only by code, day and value hash, also per code), what a write would store
    and what it would skip. ``totals.gate`` sums the documents that hold rule
    facts: that is the scorecard a maintainer reads before enabling writes.

    dry_run=false is OFF unless the server has LLM_LAB_WRITE_ENABLED=true (a
    maintainer decision). It stores the verified facts in the facts model with
    ``method = llm-lab`` (machine or unverified, never verified), page, evidence
    and a provenance row; a fact whose code and day the document already holds
    from a rule parser is never stored (``skipped_rule_exists``), nor an uncoded
    or non-lab one. Re-running a document replaces only this writer's rows and
    never verified or corrected ones; rule re-extraction never touches them.
    Before writing, a verified safety copy of the database is made (no copy, no
    write); every real run leaves an activity_log row with counts only. Refused
    while another curated run, re-OCR or extraction is active, or when no birth
    date is known; holds the patient lock; a document with a page the model did
    not assess is not stored. Explicit ``document_ids`` (max 10). Runs in the
    background; poll curated_reocr_status. Reports counts and codes only, never
    values. Roll back with curated_lab_retract.

    ``thinking`` / ``sampling`` / ``timeout_s`` / ``reasoning_marker`` /
    ``parallel_docs`` / ``code_proposals`` (see curated_llm_extract_preview)
    are accepted with dry_run=true only; with dry_run=false they are refused
    (error). A write proposes codes only while LLM_LAB_CODE_PROPOSALS=true
    (#814); such facts are stored unverified (``code_proposed_by_model``).
    """
    from oncofiles import config
    from oncofiles.curated import lab_store, llm, llm_extract_call
    from oncofiles.curated.llm_extract import EXTRACTOR_VERSION

    write = not dry_run
    llm_extract_call.refuse_overrides_on_write(
        write=write, thinking=thinking, sampling=sampling, timeout_s=timeout_s,
        reasoning_marker=reasoning_marker, parallel_docs=parallel_docs,
        code_proposals=code_proposals,
    )  # fmt: skip
    if write and not config.LLM_LAB_WRITE_ENABLED:
        return json.dumps({"error": "feature_disabled", "switch": "LLM_LAB_WRITE_ENABLED",
                           "message": "nothing was written"})  # fmt: skip
    if not llm.configured():
        return json.dumps({"error": "local_model_not_configured"})
    pid = await _resolve_patient_id(patient_slug, ctx)
    db = _get_db(ctx)
    try:
        ids = list(dict.fromkeys(int(i) for i in (document_ids or [])))
    except (TypeError, ValueError):
        return json.dumps({"error": "invalid_value", "param": "document_ids"})
    if not ids:
        return json.dumps({"error": "missing_field", "param": "document_ids"})
    if len(ids) > LAB_MAX_DOCS:
        return json.dumps({"error": "too_many", "param": "document_ids",
                           "max": LAB_MAX_DOCS, "got": len(ids)})  # fmt: skip
    owned = await db.get_documents_by_ids(set(ids), patient_id=pid)
    missing = [i for i in ids if i not in owned]
    if missing:  # another patient's id looks exactly like an unknown one
        return json.dumps({"error": "not_found", "document_ids": missing,
                           "message": "nothing was changed"})  # fmt: skip
    docs = [r for r in await db.curated_reocr_candidates(patient_id=pid) if r["id"] in ids]
    if not docs:
        return json.dumps({"status": "nothing to do"})
    if (
        _reocr_jobs.get(pid, {}).get("state") == "running"
        or (pid in _runs and _runs[pid].get("state") == "running")
        or (write and patient_lock(pid).locked())
    ):
        return json.dumps({"error": "busy"})
    # Reserve the patient's job slot before any further await; released on refusal.
    job = {
        "state": "running", "kind": "lab_extract" if write else "lab_preview",
        "dry_run": not write, "extractor": EXTRACTOR_VERSION,
        "writer": lab_store.WRITER_VERSION, "started_at": datetime.now(UTC).isoformat(),
        "actor": "mcp", "caller_email_hash": caller_email_hash(_caller_email()),
        "overrides": _overrides(thinking, sampling, timeout_s, reasoning_marker, parallel_docs,
                                code_proposals=code_proposals),
        "parallel_docs": llm_extract_call.parallel_docs(parallel_docs),
        "documents": [{"document_id": d["id"], "category": d.get("category")} for d in docs],
    }  # fmt: skip
    with _job_slot(pid, job):
        if write:
            if not await _all_birth_dates(db, pid):
                return json.dumps({"error": "no_birth_date"})
            from oncofiles.pre_store import PreStoreError, make_copy

            try:
                job["pre_store"] = await asyncio.to_thread(make_copy, db, "lab")
            except Exception as exc:
                reason = str(exc) if isinstance(exc, PreStoreError) else type(exc).__name__
                logger.error(
                    "pre-store copy failed for %s (%s): lab write refused", pid[:8], reason
                )
                return json.dumps({"error": "pre_store_failed", "error_type": type(exc).__name__})
        from oncofiles.cloud_guard import local_only

        # the WHOLE job (DB writes included, not only the model calls) runs local-only
        with (
            local_only("curated LLM lab write" if write else "curated LLM lab preview"),
            llm_usage.patient_scope(pid),
        ):
            job["task"] = asyncio.create_task(
                _lab_job(
                    db, pid, docs, write=write, thinking=thinking, sampling=sampling,
                    timeout_s=timeout_s, reasoning_marker=reasoning_marker,
                    parallel_docs=parallel_docs, code_proposals=code_proposals,
                )
            )  # fmt: skip
        return json.dumps({k: v for k, v in job.items() if k != "task"}, ensure_ascii=False)


async def curated_lab_retract(
    ctx: Context,
    document_ids: list[int],
    patient_slug: str | None = None,
    dry_run: bool = True,
    reason: str = "",
) -> str:
    """Roll back what curated_lab_extract stored for documents (#714).

    Soft-deletes exactly the rows a re-extraction of each document would remove:
    every lab fact written by the LLM lab writer (``llm-lab*``) for that
    document that is not verified or corrected. Rule-parser lab facts, the
    clinical extractor's rows and anything a person wrote are never touched.
    Nothing is hard-deleted; running curated_lab_extract again stores the
    document anew.

    dry_run=true (default) writes nothing and returns, per document, how many
    rows would be ``removed`` and how many are ``kept``. dry_run=false needs a
    short ``reason`` (max 200 characters), holds the patient lock, is refused
    while a curated run, re-OCR, re-read or extraction is active for the
    patient, makes a verified safety copy of the database first (no copy, no
    change) and leaves one activity_log row (ids and counts only). Returns
    counts only, never values. Works also while LLM_LAB_WRITE_ENABLED is off
    and without the local model.

    Args:
        document_ids: 1-50 document ids of this patient. An id that is not
            this patient's is reported as not_found and nothing is changed.
        patient_slug: required for admin callers.
        dry_run: false to actually retract.
        reason: why (required with dry_run=false); kept in the rows' deletion
            audit, never logged.
    """
    from oncofiles.curated import lab_store

    return await _retract(
        ctx, document_ids, patient_slug, dry_run, reason, family="lab",
        retract=lab_store.retract_document,
    )  # fmt: skip


# ── extraction scorecard (#773): fixed page set, counts only ──────────────


async def _model_override_refusal(model: str | None) -> dict | None:
    """A scorecard's per-job ``model`` must be in the LiteLLM model list of
    ``LOCAL_LLM_API_KEY`` (``GET {LOCAL_LLM_BASE_URL}/models``, #1088; same
    host and key as every call) before anything starts: no slot, no run row.
    Infra's LiteLLM allowlist keeps an override from JIT-loading a large
    model next to the production one; an unreadable list refuses (fail
    closed)."""
    if model is None:
        return None
    from oncofiles.curated import llm

    code = await asyncio.to_thread(llm.model_refusal, model)
    if code is None:
        return None
    return {"error": _reason_code(code), "model": model}


SCORECARD_MAX_DOCS = 25
_SCORECARD_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,59}")


async def _scorecard_job(
    db,
    pid: str,
    clinical_docs: list[dict],
    lab_docs: list[dict],
    *,
    row_id: int,
    label: str,
    compare_to_label: str | None,
    requested: int,
    missing: int,
    thinking: str | None = None,
    sampling: str | None = None,
    timeout_s: int | None = None,
    reasoning_marker: str | None = None,
    parallel_docs: int | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    code_proposals: str | None = None,
    imaging_crop: str | None = None,
    diag_reasons: list[str] | None = None,
    answer_budget: int | None = None,
) -> None:
    """Run the existing extractors + verifiers over a fixed document set and
    score them (#773). DRY RUN: no facts, no Drive; the only write is the
    job's own ``curated_runs`` row (trigger ``scorecard``) with the
    aggregated counts. Up to ``parallel_docs`` documents at once (default
    ``LLM_EXTRACT_PARALLEL_DOCS`` = 1, one LM Studio slot), each document's
    pages one after another; every DB read happens before the model phase;
    the task runs inside ``local_only()``. ``totals.speed.wall_seconds`` sits
    next to ``seconds_total`` (summed per-page seconds). ``model`` /
    ``reasoning_effort`` (validated by the tool) ride in this job's
    ``CallSettings`` to every call of this job only."""
    from oncofiles.curated import (
        llm,
        llm_extract,
        llm_extract_call,
        scorecard,
        verifier,
        verifier_clinical,
    )
    from oncofiles.curated import llm_extract_clinical as lx
    from oncofiles.curated.facts_rules import Vocabulary

    started = time.monotonic()
    job = _reocr_jobs[pid]
    cfg = llm_extract_call.settings(thinking, sampling, timeout_s, reasoning_marker,
                                    model=model, reasoning_effort=reasoning_effort,
                                    code_proposals=code_proposals,
                                    answer_budget=answer_budget)  # fmt: skip
    if imaging_crop is not None:  # #1137 v21, this dry job only
        cfg = dataclasses.replace(cfg, imaging_crop=imaging_crop == "on")
    crop_on = lx.IMAGING_CROP_DEFAULT if imaging_crop is None else imaging_crop == "on"
    clinical_version = lx.extractor_version(crop_on)
    parallel = llm_extract_call.parallel_docs(parallel_docs)
    cards: list[dict] = []
    stopped = False
    try:
        births = await _all_birth_dates(db, pid)
        vocab = Vocabulary.from_rows(await db.fact_code_vocabulary())
        stored = await db.fact_verification_rows(patient_id=pid) if lab_docs else []
        evidence = (await db.fact_evidence_rows(patient_id=pid,
                                                document_ids=[d["id"] for d in lab_docs])
                    if lab_docs else {})  # fmt: skip
        plan = [("clinical", d) for d in clinical_docs] + [("lab", d) for d in lab_docs]
        # phase 1 (event loop, DB one call at a time): every document's page text
        works = []
        for extractor, d in plan:
            prepare = _clinical_work if extractor == "clinical" else _lab_shadow_work
            works.append(await prepare(db, pid, d, vocab=vocab, births=births, cfg=cfg))
        # phase 2: model calls only, up to ``parallel`` documents at once
        await _extract_documents(works, parallel=parallel)
        # phase 3: cards in input order
        for (extractor, _d), w in zip(plan, works, strict=True):
            if extractor == "clinical":
                cards.append(scorecard.clinical_card(_clinical_entry(w)[0]))
            else:
                entry = _lab_shadow_entry(w, stored)
                _add_label_review(entry, w)  # in-memory card only; never persisted
                _add_evidence_diag(
                    entry, w, stored, evidence, vocab, diag_reasons
                )  # in-memory card
                cards.append(scorecard.lab_card(entry))
        stopped = any(w.stopped or (w.final or {}).get("error") == "stopping" for w in works)
        stopped = stopped or _stopping.is_set()  # a stop inside a document: pages unread
        totals = scorecard.totals(cards, requested=requested, missing=missing)
        totals["speed"]["wall_seconds"] = round(time.monotonic() - started, 1)
        prev = await db.get_last_scorecard(
            patient_id=pid, label_prefix=compare_to_label, before_id=row_id
        )
        prev_report = (prev or {}).get("report") or {}
        versions = scorecard.versions(
            extractor=llm_extract.EXTRACTOR_VERSION, verifier=verifier.VERIFIER_VERSION,
            clinical_extractor=clinical_version,
            clinical_verifier=verifier_clinical.CLINICAL_VERIFIER_VERSION,
            # #1162: a routed extraction model is another definition, like an override
            model=model if model is not None else _extract_route_label(),
            reasoning_effort=reasoning_effort, reasoning_marker=reasoning_marker,
            # #814: proposals on (env or override) are another definition
            code_proposals="on" if cfg.code_proposals and lab_docs else None,
            # the sampling arms: another definition only when the job set them
            sampling=sampling, answer_budget=answer_budget,
        )  # fmt: skip
        if cfg.code_proposals and lab_docs:
            totals["code_proposals"] = _proposal_totals(cards)
        job.update(state="done", report={
            "dry_run": True, "scorecard": scorecard.SCORECARD_VERSION, "label": label,
            "partial": stopped, "versions": versions,
            "extractors": {"clinical": clinical_version,
                           "clinical_verifier": verifier_clinical.CLINICAL_VERIFIER_VERSION,
                           "lab": llm_extract.EXTRACTOR_VERSION,
                           "lab_verifier": verifier.VERIFIER_VERSION},
            "settings": {**cfg.report(), "parallel_docs": parallel,
                         "imaging_crop": "on" if crop_on else "off",
                         "model": model or _extract_route_label() or llm.model_id(),
                         "reasoning_effort": reasoning_effort or llm.DEFAULT_REASONING_EFFORT,
                         "overrides": {**_overrides(thinking, sampling, timeout_s,
                                                    reasoning_marker, parallel_docs, model,
                                                    reasoning_effort, code_proposals,
                                                    answer_budget),
                                       **({"imaging_crop": imaging_crop}
                                          if imaging_crop is not None else {})}},
            "totals": totals,
            "compared_to": {"row_id": prev["id"], "label": prev_report.get("label"),
                            "finished_at": prev.get("finished_at")} if prev else None,
            # never a delta or a regression flag across versions (#826)
            **scorecard.compare(prev_report if prev else None, versions, totals),
            # #1364: code pairs of the value-shift suspects; in memory only
            # (``scorecard.persisted`` keeps totals, whose counts suffice)
            "value_shift_pairs": scorecard.value_shift_pairs(cards),
            "documents": cards,
        })  # fmt: skip
    except Exception as exc:
        logger.exception("extraction scorecard failed for %s", pid)
        job.update(state="failed", error=type(exc).__name__,
                   report={"dry_run": True, "label": label, "documents": cards})  # fmt: skip
    finally:
        job["finished_at"] = datetime.now(UTC).isoformat()
        status = "failed"
        if job.get("state") == "done":
            status = "partial" if stopped else "ok"  # only "ok" is a delta baseline
        try:
            from oncofiles.curated import scorecard

            await db.finish_curated_run(
                row_id, patient_id=pid, status=status, message=job.get("error") or "",
                report=scorecard.persisted(job.get("report") or {}),
            )  # fmt: skip
        except Exception:
            logger.exception("could not persist the extraction scorecard for %s", pid)


async def curated_extraction_scorecard(
    ctx: Context,
    document_ids: list[int],
    patient_slug: str | None = None,
    lab_document_ids: list[int] | None = None,
    label: str = "scorecard",
    compare_to_label: str | None = None,
    thinking: str | None = None,
    sampling: str | None = None,
    timeout_s: int | None = None,
    reasoning_marker: str | None = None,
    parallel_docs: int | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    code_proposals: str | None = None,
    imaging_crop: str | None = None,
    diag_reasons: list[str] | None = None,
    answer_budget: int | None = None,
) -> str:
    """DRY RUN extraction scorecard (#773): measure the LOCAL-model extractors
    on a fixed set of curated documents, as counts and codes only.

    ``document_ids`` run through the clinical extractor (diagnoses, biomarkers,
    treatments, procedures, lesions, planned dates); ``lab_document_ids``
    through the lab extractor, compared with the stored rule facts. Both use
    the same extractor + verifier code as curated_clinical_extract_preview and
    curated_llm_extract_preview. Writes NO facts and nothing to Drive; only a
    summary row (trigger ``scorecard``: label, settings, aggregated totals, no
    values) that never counts as a curated run or preview.

    The report (poll curated_reocr_status, kind ``extraction_scorecard``) has,
    per document: pages; per page finish / seconds / completion and reasoning
    tokens; items per kind as machine / unverified / dropped; unverified and
    drop reason codes; for lab documents agree / value_mismatch /
    date_mismatch / rule_only / llm_only / llm_no_value / llm_uncoded.
    Totals: stability (% finish=stop, timeouts, truncations, % pages with
    reasoning_tokens > 50), speed (p50/p95 seconds and completion tokens per page),
    trust (% machine), lab agreement (% agree of comparable =
    agree + value_mismatch), the settings used, and ``delta`` metric by metric
    against the previous ok scorecard of this patient (or the newest one whose
    label starts with ``compare_to_label``), with a ``regressions`` list.
    ``versions`` holds the scorecard, extractor and verifier versions (lab:
    ``extractor_version`` / ``verifier_version``, plus the clinical pair). A
    baseline of other or unrecorded versions is not compared:
    ``baseline_comparable`` is false, ``definition_changed`` lists
    ``{field: [baseline, current]}`` and there is no ``delta`` and no
    regression flag.
    Never values, labels or evidence text.

    Refused while a curated run, re-OCR, re-read, extraction or other preview
    is active for the patient. Max 25 documents in total; one model call at a
    time per document, ``parallel_docs`` documents at once; about a minute per
    page. ``totals.speed.wall_seconds`` (the whole job) sits next to
    ``seconds_total`` (summed per-page seconds).

    Args:
        document_ids: clinical documents (explicit ids).
        lab_document_ids: lab documents (explicit ids), optional.
        label: short name of this scorecard, e.g. "v1-baseline"
            (letters, digits, ``. _ : -``; max 60).
        compare_to_label: compare with the newest scorecard whose label starts
            with this; null = the previous scorecard.
        thinking / sampling / timeout_s / reasoning_marker: per-job overrides,
            as in curated_clinical_extract_preview; echoed in ``settings``.
        parallel_docs: documents scored at once (int, 1-3, #773); null keeps
            LLM_EXTRACT_PARALLEL_DOCS (default 1). Each running document holds
            one LM Studio slot; echoed in ``settings.parallel_docs``.
        model: model id (LiteLLM alias) for this job only (dry run; 1-200 of
            ``A-Za-z0-9._:/@-``); null = LOCAL_LLM_MODEL. Refused
            (``model_not_allowed``) unless it is in the LiteLLM model list of
            this key (``/models``, the infra allowlist; ``model_state_unknown``
            when that list is unavailable).
        reasoning_effort: "none" | "low" | "medium" | "high", sent for this
            job only; null = the default request. Both are echoed in
            ``settings`` and, when given, recorded in ``versions``: a baseline
            with another (or no) override is not comparable. So is
            ``reasoning_marker`` (#1059): ``settings.reasoning_marker`` is the
            effective "on" / "off", ``settings.overrides`` says whether the
            job set it, and a set marker is recorded in ``versions``.
        code_proposals: "on" / "off" overrides LLM_LAB_CODE_PROPOSALS for the
            lab documents of this job (#814, see curated_llm_extract_preview).
            While effectively on, ``versions.code_proposals`` is "on" (another
            definition) and ``totals.code_proposals`` sums the counts.
        imaging_crop: "on" | "off" | null (#1137 v21, this dry job only): the
            clinical extractor's imaging crop with its whole-page fallback.
            null = the deployed default (``LLM_CLINICAL_IMAGING_CROP``, off =
            the v19 request). ``versions.clinical_extractor_version`` is the
            version of the request the job sent (v21 with the crop), so a v19
            baseline is another definition; echoed in ``settings``.
        diag_reasons: reason codes whose items lead each lab card's masked
            ``unverified_items_masked`` (see curated_llm_extract_preview);
            null = interleaved by reason. In-memory cards only; not a
            definition change.
        answer_budget: int, 1000-8000, for this dry job only: the
            ``max_tokens`` of every thinking-off extraction call instead of
            LLM_EXTRACT_ANSWER_BUDGET (default 4000). Refused when thinking
            is effectively on (``thinking: "on"`` or LLM_EXTRACT_THINKING).
            The lab code-proposal step keeps the configured budget. Echoed as
            ``settings.max_tokens`` and ``settings.overrides.answer_budget``;
            recorded in ``versions.answer_budget`` (another definition).

    ``sampling`` here also takes the dry-only profile "qwen_pp0" = the
    model-card non-thinking profile with presence_penalty 0 (T 0.7, top_p 0.8,
    top_k 20), whatever the thinking mode; never a value of
    LLM_EXTRACT_SAMPLING. A ``sampling`` override ("greedy" | "qwen" |
    "qwen_pp0") is echoed in ``settings.sampling`` with its parameters
    (``temperature``, ``top_p``, ``top_k``, ``presence_penalty``) and
    ``settings.overrides.sampling``, and recorded in ``versions.sampling``:
    a baseline with another (or no) override is not comparable.
    """
    from oncofiles import config
    from oncofiles.curated import llm, llm_extract_call

    llm_extract_call.validate_overrides(
        thinking,
        sampling,
        timeout_s,
        reasoning_marker,
        parallel_docs,
        model,
        reasoning_effort,
        code_proposals,
        answer_budget,
    )
    # the effective settings must resolve before any slot or run row (an
    # ``answer_budget`` with thinking effectively on raises here)
    llm_extract_call.settings(thinking, sampling, timeout_s, reasoning_marker,
                              model=model, reasoning_effort=reasoning_effort,
                              code_proposals=code_proposals,
                              answer_budget=answer_budget)  # fmt: skip
    from oncofiles.curated.llm_extract import diag_reasons_error

    if diag_reasons_error(diag_reasons):
        return json.dumps({"error": "invalid_value", "param": "diag_reasons"})
    if imaging_crop is not None and imaging_crop not in ("on", "off"):
        return json.dumps({"error": "invalid_value", "param": "imaging_crop"})
    for name, value in (("label", label), ("compare_to_label", compare_to_label)):
        if value is not None and not _SCORECARD_LABEL.fullmatch(str(value)):
            return json.dumps({"error": "invalid_value", "param": name})
    clinical_ids = list(dict.fromkeys(int(i) for i in (document_ids or [])))
    lab_ids = list(dict.fromkeys(int(i) for i in (lab_document_ids or [])))
    requested = len(clinical_ids) + len(lab_ids)
    if not requested:
        return json.dumps({"error": "missing_field", "param": "document_ids"})
    if requested > SCORECARD_MAX_DOCS:
        return json.dumps({"error": "too_many", "param": "document_ids",
                           "max": SCORECARD_MAX_DOCS, "got": requested})  # fmt: skip
    if clinical_ids and config.LLM_CLINICAL_EXTRACT_DISABLED:
        return json.dumps({"error": "feature_disabled", "switch": "LLM_CLINICAL_EXTRACT_DISABLED"})
    if lab_ids and config.LLM_EXTRACT_SHADOW_DISABLED:
        return json.dumps({"error": "feature_disabled", "switch": "LLM_EXTRACT_SHADOW_DISABLED"})
    if not llm.configured():
        return json.dumps({"error": "local_model_not_configured"})
    if refused := await _model_override_refusal(model):
        return json.dumps(refused)
    pid = await _resolve_patient_id(patient_slug, ctx)
    db = _get_db(ctx)
    known = {r["id"]: r for r in await db.curated_reocr_candidates(patient_id=pid)}
    clinical_docs = [known[i] for i in clinical_ids if i in known]
    lab_docs = [known[i] for i in lab_ids if i in known]
    missing = sorted({i for i in clinical_ids + lab_ids if i not in known})
    if not clinical_docs and not lab_docs:
        return json.dumps({"status": "nothing to do", "error": "no_matching_documents",
                           "missing_document_ids": missing})  # fmt: skip
    if _busy(pid):
        return json.dumps({"error": "busy"})
    # Reserve the patient's job slot before any further await (one job per patient).
    job = {
        "state": "running", "kind": "extraction_scorecard", "dry_run": True, "label": label,
        "compare_to_label": compare_to_label, "started_at": datetime.now(UTC).isoformat(),
        "overrides": _overrides(thinking, sampling, timeout_s, reasoning_marker, parallel_docs,
                                model, reasoning_effort, code_proposals, answer_budget),
        "parallel_docs": llm_extract_call.parallel_docs(parallel_docs),
        "documents": [{"document_id": d["id"], "category": d.get("category"),
                       "extractor": "clinical"} for d in clinical_docs]
        + [{"document_id": d["id"], "category": d.get("category"), "extractor": "lab"}
           for d in lab_docs],
        "missing_document_ids": missing,
    }  # fmt: skip
    with _job_slot(pid, job):
        try:
            row_id = await db.insert_curated_run(patient_id=pid, dry_run=True, trigger="scorecard")
        except Exception as exc:
            logger.exception("could not start the extraction scorecard for %s", pid)
            return json.dumps({"error": "store_failed", "error_type": type(exc).__name__})
        job["run_row_id"] = row_id
        from oncofiles.cloud_guard import local_only

        # The task copies the current context: the WHOLE job runs local-only.
        with local_only("curated extraction scorecard"), llm_usage.patient_scope(pid):
            job["task"] = asyncio.create_task(
                _scorecard_job(
                    db, pid, clinical_docs, lab_docs, row_id=row_id, label=label,
                    compare_to_label=compare_to_label, requested=requested, missing=len(missing),
                    thinking=thinking, sampling=sampling, timeout_s=timeout_s,
                    reasoning_marker=reasoning_marker, parallel_docs=parallel_docs,
                    model=model, reasoning_effort=reasoning_effort, code_proposals=code_proposals,
                    imaging_crop=imaging_crop, diag_reasons=diag_reasons,
                    answer_budget=answer_budget,
                )
            )  # fmt: skip
        return json.dumps(_public_job(pid), ensure_ascii=False)


# ── classification scorecard (#926): stored sidecar texts, counts only ────

CLASSIFY_SCORECARD_MAX_DOCS = 25
CLASSIFY_SCORECARD_MAX_REPEAT = 3


async def _patient_contract(db, pid: str):
    """The patient's README contract, read from Drive (read-only, own
    connection in a worker thread). Raises when there is none."""
    from oncofiles.curated import indexer
    from oncofiles.curated.drive_ops import DriveOps
    from oncofiles.server import _create_patient_clients

    clients = await _create_patient_clients(db, pid)
    if not clients or clients[0] is None:
        raise RuntimeError("no Drive client for the patient")
    gdrive, folder_id = clients[0], clients[3]

    def _blocking():
        own = gdrive.dedicated_copy()
        try:
            return indexer.read_contract(DriveOps(own), folder_id)
        finally:
            own.close()

    return await asyncio.to_thread(_blocking)


async def _classify_scorecard_job(
    db,
    pid: str,
    docs: list[dict],
    *,
    row_id: int,
    label: str,
    compare_to_label: str | None,
    requested: int,
    missing: int,
    repeat: int,
    sampling: str | None = None,
    prompt_variant: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    reasoning_marker: str | None = None,
) -> None:
    """Re-run ``classify.propose`` + ``validate`` on each document's stored
    sidecar text (#926). DRY RUN: no Drive write, no filing, no sidecar, no
    fact; the only write is the job's own ``curated_runs`` row (trigger
    ``scorecard``, report ``kind: classification``). DB reads first, then the
    model calls one at a time in a worker thread (one LM Studio slot); the
    task runs inside ``local_only()``. ``model`` / ``reasoning_effort`` /
    ``reasoning_marker`` (validated by the tool) are passed explicitly to
    every call of this job only; never config or module state."""
    from oncofiles.curated import classify_scorecard as csc
    from oncofiles.curated import llm, llm_input
    from oncofiles.curated import vocabulary as vocab_mod

    started = time.monotonic()
    job = _reocr_jobs[pid]
    request = csc.request_settings(sampling, prompt_variant, reasoning_marker)
    variant = request["prompt_variant"]
    auto_vocab = vocab_mod.enabled()
    cards: list[dict] = []
    stopped = False
    try:
        contract = await _patient_contract(db, pid)
        # phase 1 (event loop, DB one call at a time): every document's text
        work: list[tuple[dict, str | None, str | None]] = []
        for d in docs:
            loaded = await llm_input.load_for_llm(db, pid, d)
            if isinstance(loaded, llm_input.Excluded):
                work.append((d, None, loaded.reason))
                continue
            text = "\n\n".join(t for _, t in loaded if t and t.strip())
            work.append((d, text, None if text.strip() else "no_page_text"))
        # phase 2: model calls only, one document and one run at a time.
        # Progress (#942 follow-up): counts in the job (curated_reocr_status)
        # and one INFO line per document — ids, counts and seconds only.
        runnable = sum(1 for _, _, skip in work if not skip)
        progress = job["progress"] = {
            "docs_total": len(work), "docs_done": 0, "docs_skipped": 0,
            "calls_total": runnable * repeat, "calls_done": 0,
        }  # fmt: skip
        for d, text, skip in work:
            if skip:
                cards.append(csc.skipped_card(d["id"], d.get("category"), skip))
                progress["docs_skipped"] += 1
                progress["docs_done"] += 1
                continue
            if _stopping.is_set():
                stopped = True
                break
            runs = []
            doc_started = time.monotonic()
            for _ in range(repeat):
                runs.append(await asyncio.to_thread(
                    csc.run_once, contract, text, d.get("filename") or "",
                    prompt_variant=variant,
                    # v2: the effective mode (env or override); v1: only the
                    # job's own override (none = the legacy request)
                    sampling=request["sampling"] if variant == "v2" else sampling,
                    auto_vocab=auto_vocab, model=model, reasoning_effort=reasoning_effort,
                    reasoning_marker=reasoning_marker,
                ))  # fmt: skip
                progress["calls_done"] += 1
            cards.append(csc.card(d["id"], d.get("category"), runs))
            progress["docs_done"] += 1
            logger.info(
                "classification scorecard row=%s doc=%s %d/%d calls=%d/%d errors=%d seconds=%.0f",
                row_id, d["id"], progress["docs_done"], progress["docs_total"],
                progress["calls_done"], progress["calls_total"],
                sum(1 for r in runs if r.get("error_kind")), time.monotonic() - doc_started,
            )  # fmt: skip
        totals = csc.totals(cards, requested=requested, missing=missing)
        totals["speed"]["wall_seconds"] = round(time.monotonic() - started, 1)
        prev = await db.get_last_scorecard(
            patient_id=pid, label_prefix=compare_to_label, before_id=row_id, kind=csc.KIND
        )
        prev_report = (prev or {}).get("report") or {}
        versions = csc.versions(sampling=request["sampling"], prompt_variant=variant,
                                model=model, reasoning_effort=reasoning_effort,
                                reasoning_marker=reasoning_marker)  # fmt: skip
        job.update(state="done", report={
            "kind": csc.KIND, "dry_run": True, "scorecard": csc.SCORECARD_VERSION,
            "label": label, "partial": stopped, "versions": versions,
            "settings": {**request, "repeat": repeat, "auto_vocab": auto_vocab,
                         "max_age_days": None, "model": model or llm.model_for("classify"),
                         "reasoning_effort": reasoning_effort or llm.DEFAULT_REASONING_EFFORT,
                         # effective (#1059): override, else CURATED_CLASSIFY_REASONING_MARKER
                         "reasoning_marker": request.get("reasoning_marker") or "off",
                         # effective request parameters (None = not sent)
                         "sampling_params": csc.sampling_params(sampling, variant),
                         "overrides": {k: v for k, v in (("prompt_variant", prompt_variant),
                                                         ("sampling", sampling),
                                                         ("model", model),
                                                         ("reasoning_effort",
                                                          reasoning_effort),
                                                         ("reasoning_marker",
                                                          reasoning_marker)) if v}},
            "totals": totals,
            "compared_to": {"row_id": prev["id"], "label": prev_report.get("label"),
                            "finished_at": prev.get("finished_at")} if prev else None,
            **csc.compare(prev_report if prev else None, versions, totals,
                          csc.per_document(cards)),
            "documents": cards,
        })  # fmt: skip
    except Exception as exc:
        logger.exception("classification scorecard failed for %s", pid)
        job.update(state="failed", error=type(exc).__name__,
                   report={"kind": csc.KIND, "dry_run": True, "label": label,
                           "documents": cards})  # fmt: skip
    finally:
        job["finished_at"] = datetime.now(UTC).isoformat()
        status = "failed"
        if job.get("state") == "done":
            status = "partial" if stopped else "ok"  # only "ok" is a delta baseline
        try:
            await db.finish_curated_run(
                row_id, patient_id=pid, status=status, message=job.get("error") or "",
                report=csc.persisted(job.get("report") or {}),
            )  # fmt: skip
        except Exception:
            logger.exception("could not persist the classification scorecard for %s", pid)


async def curated_classify_scorecard(
    ctx: Context,
    document_ids: list[int],
    patient_slug: str | None = None,
    label: str = "classify",
    compare_to_label: str | None = None,
    repeat: int = 1,
    sampling: str | None = None,
    prompt_variant: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    reasoning_marker: str | None = None,
) -> str:
    """DRY RUN classification scorecard (#926): re-run the curated
    classification (LOCAL model, ``classify.propose`` + ``validate``) on the
    stored sidecar texts of filed curated documents, as counts and codes only.

    Nothing is filed, renamed, written to Drive or stored as a fact; the
    README is only read. The only write is a summary row (trigger
    ``scorecard``, report ``kind: classification``: label, settings, versions,
    totals and ``per_document`` rows of ids and codes only) that never counts
    as a curated run or preview. The report (poll
    curated_reocr_status, kind ``classify_scorecard``) has per document its
    runs: review yes/no, review reason codes, agreement of doc type / date /
    institution with the currently filed name, truncation, retry, seconds,
    tokens, the ``metadata_unverified`` codes; totals: review share, reason
    histogram, agreement %, truncations, p50/p95 seconds, and with
    ``repeat`` ≥ 2 the share of documents whose runs all agreed. ``delta``
    against the previous ok classification scorecard (or the newest whose
    label starts with ``compare_to_label``), with ``regressions``, and
    ``per_document_delta``: documents whose review state or doc type
    agreement flipped (counts and ids). Never a
    filename, value or text. The age rule of new scans is not applied
    (filed documents are old by nature).

    Refused while a curated run, re-OCR, re-read, extraction or preview is
    active for the patient. Max 25 documents; each run holds one LM Studio
    slot, one at a time (about a minute per run with reasoning on).

    Args:
        document_ids: filed curated documents (explicit ids, at most 25).
        patient_slug: the patient (admins must pass it).
        label: short name, e.g. "before-926" (letters, digits, ``. _ : -``; max 60).
        compare_to_label: compare with the newest classification scorecard
            whose label starts with this; null = the previous one.
        repeat: runs per document (1-3); 2 measures stability.
        sampling: "thinking" | "greedy" | "non_thinking" for this job (dry
            run only), with either prompt variant; null = the request's own
            (v1: legacy = temperature 0; v2: CURATED_CLASSIFY_SAMPLING).
            "thinking" = model-card thinking profile (T 1.0, top_p 0.95,
            top_k 20); "non_thinking" = model-card non-thinking profile
            (T 0.7, top_p 0.8, top_k 20, presence_penalty 1.5), scorecard
            only, never a value of the env; "greedy" = temperature 0 (under
            v1 exactly today's request, reported as ``legacy``). Under v1 it
            changes only the sampling parameters; whether the model reasons
            is ``reasoning_marker``. Echoed in ``settings.sampling``,
            ``settings.sampling_params`` (temperature, top_p, top_k,
            presence_penalty; null = not sent), ``settings.overrides`` and
            ``versions.sampling`` (listed in ``definition_changed``, the
            delta and ``per_document_delta`` are still given).
        prompt_variant: "v1" | "v2" for this job (dry run only); null =
            CURATED_CLASSIFY_PROMPT. v1 = the request before #926, v2 =
            reasoning + sampling + worked examples. Echoed in ``settings``
            and ``versions`` (with its ``prompt_version``), so a before (v1)
            and an after (v2) run on the same deployed code.
        model: model id (LiteLLM alias) for this job only (dry run; 1-200 of
            ``A-Za-z0-9._:/@-``); null = LOCAL_LLM_MODEL. Refused
            (``model_not_allowed``) unless it is in the LiteLLM model list of
            this key (``/models``, the infra allowlist; ``model_state_unknown``
            when that list is unavailable). In ``settings``
            and ``versions``: a baseline of another model is not comparable
            (no aggregate ``delta``), ``per_document_delta`` is still given
            with ``across_definitions: true``.
        reasoning_effort: "none" | "low" | "medium" | "high", sent for this
            job only; null = the default request. Same versions rule.
        reasoning_marker: "on" | "off" | null, for this job only (#1059; dry
            run). "on" = classification WITHOUT reasoning: every call is sent
            with thinking off plus the #770 marker ``REASONING_OFF_MARKER`` (v1:
            instead of ``/no_think``; v2: instead of reasoning on, sampling
            profile and examples unchanged); it works only while the model's
            LM Studio Prompt Template holds the marker rule. "off" = the
            marker explicitly off (v1: ``/no_think``, which Qwen3.x ignores,
            so it reasons; v2: reasoning on), the production body while
            LLM_REASONING_MARKER is off. null = the production request. In
            ``settings`` (effective value, ``thinking``, ``overrides``) and,
            when given, in ``versions``: another definition, so no aggregate
            ``delta`` against a baseline without it.
    """
    from oncofiles.curated import classify, llm, llm_extract_call
    from oncofiles.curated import classify_scorecard as csc

    for name, value in (("label", label), ("compare_to_label", compare_to_label)):
        if value is not None and not _SCORECARD_LABEL.fullmatch(str(value)):
            return json.dumps({"error": "invalid_value", "param": name})
    if prompt_variant is not None and prompt_variant not in classify.PROMPT_VARIANTS:
        return json.dumps({"error": "invalid_value", "param": "prompt_variant"})
    if sampling is not None and sampling not in classify.SCORECARD_SAMPLING_MODES:
        return json.dumps({"error": "invalid_value", "param": "sampling"})
    if (
        isinstance(repeat, bool)
        or not isinstance(repeat, int)
        or not 1 <= repeat <= CLASSIFY_SCORECARD_MAX_REPEAT
    ):
        return json.dumps({"error": "invalid_value", "param": "repeat",
                           "max": CLASSIFY_SCORECARD_MAX_REPEAT})  # fmt: skip
    if llm.model_override_error(model, None):
        return json.dumps({"error": "invalid_value", "param": "model"})
    if llm.model_override_error(None, reasoning_effort):
        return json.dumps({"error": "invalid_value", "param": "reasoning_effort"})
    try:
        llm_extract_call.validate_overrides(reasoning_marker=reasoning_marker)
    except ValueError:
        return json.dumps({"error": "invalid_value", "param": "reasoning_marker"})
    ids = list(dict.fromkeys(int(i) for i in (document_ids or [])))
    if not ids:
        return json.dumps({"error": "missing_field", "param": "document_ids"})
    if len(ids) > CLASSIFY_SCORECARD_MAX_DOCS:
        return json.dumps({"error": "too_many", "param": "document_ids",
                           "max": CLASSIFY_SCORECARD_MAX_DOCS, "got": len(ids)})  # fmt: skip
    if not llm.configured():
        return json.dumps({"error": "local_model_not_configured"})
    if refused := await _model_override_refusal(model):
        return json.dumps(refused)
    pid = await _resolve_patient_id(patient_slug, ctx)
    db = _get_db(ctx)
    known = {r["id"]: r for r in await db.curated_reocr_candidates(patient_id=pid)}
    docs = [known[i] for i in ids if i in known]
    missing = sorted(i for i in ids if i not in known)
    if not docs:
        return json.dumps({"status": "nothing to do", "error": "no_matching_documents",
                           "missing_document_ids": missing})  # fmt: skip
    if _busy(pid):
        return json.dumps({"error": "busy"})
    job = {
        "state": "running", "kind": "classify_scorecard", "dry_run": True, "label": label,
        "compare_to_label": compare_to_label, "started_at": datetime.now(UTC).isoformat(),
        "repeat": repeat, **csc.request_settings(sampling, prompt_variant, reasoning_marker),
        "overrides": {k: v for k, v in (("model", model), ("reasoning_effort", reasoning_effort),
                                        ("reasoning_marker", reasoning_marker))
                      if v is not None},
        "documents": [{"document_id": d["id"], "category": d.get("category")} for d in docs],
        "missing_document_ids": missing,
    }  # fmt: skip
    with _job_slot(pid, job):
        try:
            row_id = await db.insert_curated_run(patient_id=pid, dry_run=True, trigger="scorecard")
        except Exception as exc:
            logger.exception("could not start the classification scorecard for %s", pid)
            return json.dumps({"error": "store_failed", "error_type": type(exc).__name__})
        job["run_row_id"] = row_id
        from oncofiles.cloud_guard import local_only

        with local_only("curated classification scorecard"), llm_usage.patient_scope(pid):
            job["task"] = asyncio.create_task(
                _classify_scorecard_job(
                    db, pid, docs, row_id=row_id, label=label, compare_to_label=compare_to_label,
                    requested=len(ids), missing=len(missing), repeat=repeat, sampling=sampling,
                    prompt_variant=prompt_variant, model=model, reasoning_effort=reasoning_effort,
                    reasoning_marker=reasoning_marker,
                )
            )  # fmt: skip
        return json.dumps(_public_job(pid), ensure_ascii=False)


# ── chat scorecard (#1025): the chat's quality gate, counts only ──────────

CHAT_SCORECARD_PRINCIPAL = "chat-scorecard"


async def _chat_citation_checks(db, pid: str, shown: str, citations: list[dict]) -> dict[int, str]:
    """Per cited document: does its detail (re-read through the chat's own
    ``document_detail`` tool, in the chat scope) hold a number or date of the
    answer? ``found`` | ``missing`` | ``unavailable``."""
    from oncofiles.chat import grounding
    from oncofiles.chat import scorecard as chs
    from oncofiles.chat import tools as chat_tools
    from oncofiles.chat.scope import chat_scope

    answer_tokens = set(grounding.tokens(shown))
    out: dict[int, str] = {}
    for doc_id in sorted({c["document_id"] for c in citations
                          if isinstance(c.get("document_id"), int)}):  # fmt: skip
        with chat_scope(pid):
            result = await chat_tools.run_tool(db, "document_detail", {"document_id": doc_id})
        detail = json.dumps(result.data, ensure_ascii=False, default=str) if result.ok else None
        out[doc_id] = chs.citation_value_found(answer_tokens, detail)
    return out


async def _chat_scorecard_job(
    db,
    pid: str,
    qset,
    *,
    row_id: int,
    label: str,
    compare_to_label: str | None,
    repeat: int,
    model: str | None,
    live: bool = False,
) -> None:
    """Run every question of ``qset`` through the REAL chat core
    (``chat.core.answer_text``, chat scope, local model) ``repeat`` times.
    DRY RUN: the chat tools are read-only and nothing is filed or stored as a
    fact; the writes are this job's ``curated_runs`` row and the core's own
    per-turn ``activity_log`` row (counts only). Every model call of the job
    goes to the BACKGROUND lane (``llm.scorecard_call_overrides``), so a
    scorecard never takes the slot reserved for a person in a chat, and gets
    ``model`` (validated by the tool) when given. Question and answer texts
    live in memory for one turn only (the follow-up needs the previous
    answer); the job report and the row hold codes and counts."""
    from oncofiles.chat import core as chat_core
    from oncofiles.chat import scorecard as chs
    from oncofiles.chat import tools as chat_tools
    from oncofiles.curated import llm

    started = time.monotonic()
    job = _reocr_jobs[pid]
    cards: list[dict] = [chs.skipped_card(cat, reason) for cat, reason in qset.skipped]
    # #1020 tuning: the arbiter's active / waiting counts at every question
    # start; only the max per count reaches the totals (diagnosis of a wait)
    lane_snaps: list[dict] = []
    stopped = False
    lang = qset.lang
    principal = f"{CHAT_SCORECARD_PRINCIPAL}:{row_id}"
    try:
        progress = job["progress"] = {"turns_total": len(qset.questions) * repeat,
                                      "turns_done": 0}  # fmt: skip
        for run in range(1, repeat + 1):
            answers: dict[str, tuple[str, str]] = {}  # id → (question, shown answer), in memory
            for q in qset.questions:
                if _stopping.is_set():
                    stopped = True
                    break
                history: list[dict] = []
                if q.follow_up_of:
                    prior = answers.get(q.follow_up_of)
                    if prior is None:
                        cards.append(chs.skipped_card(q.category, "follow_up_base_missing", run))
                        progress["turns_done"] += 1
                        continue
                    history = [{"role": "user", "content": prior[0]},
                               {"role": "assistant", "content": prior[1]}]  # fmt: skip
                messages = [*history, {"role": "user", "content": q.text}]
                # #1162: the lanes of the model the chat is routed to
                lane_snaps.append(chs.lane_snapshot(llm.lane_status_for("chat")))
                t0 = time.monotonic()
                with (
                    chat_tools.record_results() as recorded,
                    llm.scorecard_call_overrides(model=model),
                ):
                    out = await chat_core.answer_text(
                        db, patient_id=pid, principal=principal, messages=messages, lang=lang,
                        **({"live": True} if live else {}),
                    )  # fmt: skip
                seconds = time.monotonic() - t0
                shown = chs.strip_fixed(out.get("text") or "", lang)
                if shown and not out.get("error"):
                    cut = shown.encode()[: chat_core.MAX_MESSAGE_BYTES - 500]
                    answers[q.id] = (q.text, cut.decode("utf-8", "ignore"))
                checks = await _chat_citation_checks(db, pid, shown, out.get("citations") or [])
                c = chs.card(
                    q, out, recorded_texts=[r.text for r in recorded],
                    today=chat_core._today(), lang=lang, citation_checks=checks,
                    seconds=seconds, run=run,
                )  # fmt: skip
                cards.append(c)
                progress["turns_done"] += 1
                logger.info(
                    "chat scorecard row=%s %d/%d category=%s result=%s route=%s model_calls=%d "
                    "seconds=%.1f",
                    row_id, progress["turns_done"], progress["turns_total"], c["category"],
                    c["result"], c["route"], c["model_calls"], c["seconds"],
                )  # fmt: skip
            if stopped:
                break
        totals = chs.totals(cards, repeat=repeat, lane_peak=chs.lane_peaks(lane_snaps))
        totals["speed"]["wall_seconds"] = round(time.monotonic() - started, 1)
        versions = chs.versions(question_set=qset.name, model=model or llm.model_for("chat"))
        prev = await db.get_last_scorecard(
            patient_id=pid, label_prefix=compare_to_label, before_id=row_id, kind=chs.KIND
        )
        prev_report = (prev or {}).get("report") or {}
        job.update(state="done", report={
            "kind": chs.KIND, "dry_run": True, "scorecard": chs.SCORECARD_VERSION,
            "label": label, "partial": stopped, "versions": versions,
            "settings": {"question_set": qset.name, "lang": lang, "repeat": repeat,
                         "model": model or llm.model_for("chat"), "lane": "background",
                         "overrides": {**({"model": model} if model else {}),
                                       **({"live": True} if live else {})}},
            "totals": totals, "gate": chs.gate(totals),
            "compared_to": {"row_id": prev["id"], "label": prev_report.get("label"),
                            "finished_at": prev.get("finished_at")} if prev else None,
            **chs.compare(prev_report if prev else None, versions, totals),
            "questions": cards,
        })  # fmt: skip
    except Exception as exc:
        logger.exception("chat scorecard failed for %s", pid[:8])
        job.update(state="failed", error=type(exc).__name__,
                   report={"kind": chs.KIND, "dry_run": True, "label": label,
                           "questions": cards})  # fmt: skip
    finally:
        job["finished_at"] = datetime.now(UTC).isoformat()
        status = "failed"
        if job.get("state") == "done":
            status = "partial" if stopped else "ok"  # only "ok" is a delta baseline
        try:
            await db.finish_curated_run(
                row_id, patient_id=pid, status=status, message=job.get("error") or "",
                report=chs.persisted(job.get("report") or {}),
            )  # fmt: skip
        except Exception:
            logger.exception("could not persist the chat scorecard for %s", pid[:8])


async def _chat_question_set(db, pid: str, question_set: str):
    """The default set built from this patient's own data, or a question file."""
    from oncofiles.chat import core as chat_core
    from oncofiles.chat import scorecard as chs

    if question_set == "default":
        frame = await chat_core._frame(db, pid)
        catalog = await db.fact_catalog_rows(patient_id=pid)
        institutions = await db.document_institution_counts(patient_id=pid)
        today = chat_core._today()
        # #1020: q05 / q06 expectations from the patient's own data
        planned = await db.planned_rows(patient_id=pid, from_day=today, limit=1)
        pages = await db.page_texts_like(patient_id=pid, patterns=chs.BLOOD_GROUP_LIKE)
        # #1353: q15 asks for the exercise program (newest prescription first)
        exercise_rows = await db.list_exercise_prescriptions(patient_id=pid, limit=50)
        exercise_doc = next(
            (r["source_document_id"] for r in exercise_rows if r.get("source_document_id")),
            None,
        )
        return chs.build_default(
            catalog,
            institutions,
            frame.vocab.allowed_names,
            document_days=frame.vocab.doc_days,
            today=today,
            planned_ahead=len(planned),
            blood_group_on_record=chs.mentions_blood_group(pages),
            exercise_document_id=exercise_doc,
        )
    return await asyncio.to_thread(chs.load_file, question_set)


async def curated_chat_scorecard(
    ctx: Context,
    patient_slug: str,
    question_set: str = "default",
    label: str | None = None,
    compare_to_label: str | None = None,
    model: str | None = None,
    repeat: int = 1,
    live: bool = False,
) -> str:
    """DRY RUN chat scorecard (#1025): the quality gate of the chat before
    caregivers get it, and for every later model or prompt change.

    Runs a question set through the REAL chat core for ONE patient (chat
    scope as in production, read-only tools, LOCAL model on the background
    lane, so it never takes the slot reserved for a person in a chat) and
    reports counts and codes only: answered / refused / not found, citations
    present and whether each cited document holds a number or date of the
    answer (re-read through the chat's ``document_detail``), grounding
    regenerations and replacements plus an independent re-check of every
    shown answer, wrong-patient questions refused without a model call,
    empty-answer guard hits, p50/p95 seconds and tokens, route mix (router vs
    JSON loop), and a ``gate`` (0 ungrounded answers, 100 % other-person
    refusals, citations on ≥ 95 % of answered questions, p95 ≤ 30 s; pass /
    fail per item; thresholds to be confirmed by the maintainer).

    Nothing is filed or stored as a fact. The writes are one summary row
    (trigger ``scorecard``, report ``kind: chat``: label, settings, versions,
    totals, gate) and the chat core's own per-turn activity row (counts
    only); no question, answer, name or value is kept. ``delta`` against the
    previous ok chat scorecard (or the newest whose label starts with
    ``compare_to_label``), withheld when the scorecard version, model,
    question set or chat prompt version differs. Poll curated_reocr_status
    (kind ``chat_scorecard``). Admin only; refused while any curated run or a
    job of this patient is active.

    Args:
        patient_slug: the patient (required).
        question_set: "default" (generic questions built from this patient's
            own lab codes, institutions, report and planned dates at run time)
            or an absolute path to a JSON question file on the server (e.g.
            the production questions of the private RUNBOOK; its content is
            never stored or echoed, only a digest).
        label: short name, e.g. "before-1025" (letters, digits, ``. _ : -``;
            max 60); null = "chat".
        compare_to_label: compare with the newest chat scorecard whose label
            starts with this; null = the previous one.
        model: model id (LiteLLM alias) for this job only (dry run); null =
            LOCAL_LLM_MODEL. Refused unless in the LiteLLM model list.
            Another model is another definition (no delta).
        repeat: runs of the whole set (1-3); 2 measures stability.
        live: stream the model's answers as the dashboard does with
            CHAT_LIVE_ANSWER on (#1747), whatever that switch says; adds
            ``totals.live``: seconds to the first shown sentence, how often the
            final text kept it, ungrounded tokens shown (must be 0).
    """
    from oncofiles.chat import scorecard as chs
    from oncofiles.curated import llm
    from oncofiles.tools._helpers import _require_admin_or_raise

    try:
        _require_admin_or_raise("curated_chat_scorecard")
    except ValueError:
        return json.dumps({"error": "forbidden"})
    if not (patient_slug or "").strip():
        return json.dumps({"error": "patient_slug_required"})
    label = "chat" if label is None else label
    for name, value in (("label", label), ("compare_to_label", compare_to_label)):
        if value is not None and not _SCORECARD_LABEL.fullmatch(str(value)):
            return json.dumps({"error": "invalid_value", "param": name})
    if isinstance(repeat, bool) or not isinstance(repeat, int) or not 1 <= repeat <= chs.MAX_REPEAT:
        return json.dumps({"error": "invalid_value", "param": "repeat", "max": chs.MAX_REPEAT})
    if not isinstance(question_set, str) or not question_set:
        return json.dumps({"error": "invalid_value", "param": "question_set"})
    if llm.model_override_error(model, None):
        return json.dumps({"error": "invalid_value", "param": "model"})
    if not llm.configured():
        return json.dumps({"error": "local_model_not_configured"})
    if run_active():
        return json.dumps({"error": "busy", "busy_reason": "run_active"})
    if refused := await _model_override_refusal(model):
        return json.dumps(refused)
    pid = await _resolve_patient_id(patient_slug, ctx)
    db = _get_db(ctx)
    if _busy(pid):
        return json.dumps({"error": "busy"})
    try:
        qset = await _chat_question_set(db, pid, question_set)
    except chs.QuestionFileError as exc:
        return json.dumps({"error": "question_file_invalid", "reason": exc.code})
    if not qset.questions:
        return json.dumps({"status": "nothing to do", "error": "no_matching_questions",
                           "skipped": len(qset.skipped)})  # fmt: skip
    if run_active() or _busy(pid):  # re-checked after the awaits above
        return json.dumps({"error": "busy"})
    job = {
        "state": "running", "kind": "chat_scorecard", "dry_run": True, "label": label,
        "compare_to_label": compare_to_label, "started_at": datetime.now(UTC).isoformat(),
        "repeat": repeat, "question_set": qset.name, "questions": len(qset.questions),
        "skipped": len(qset.skipped), "lane": "background",
        "overrides": {**({"model": model} if model else {}), **({"live": True} if live else {})},
    }  # fmt: skip
    with _job_slot(pid, job):
        try:
            row_id = await db.insert_curated_run(patient_id=pid, dry_run=True, trigger="scorecard")
        except Exception as exc:
            logger.exception("could not start the chat scorecard for %s", pid[:8])
            return json.dumps({"error": "store_failed", "error_type": type(exc).__name__})
        job["run_row_id"] = row_id
        from oncofiles.cloud_guard import local_only

        with local_only("curated chat scorecard"), llm_usage.patient_scope(pid):
            job["task"] = asyncio.create_task(
                _chat_scorecard_job(
                    db, pid, qset, row_id=row_id, label=label, compare_to_label=compare_to_label,
                    repeat=repeat, model=model, live=bool(live),
                )
            )  # fmt: skip
        return json.dumps(_public_job(pid), ensure_ascii=False)


async def curated_reocr_status(
    ctx: Context,
    patient_slug: str | None = None,
    kind: str | None = None,
    run_row_id: int | None = None,
) -> str:
    """State and report of the last re-OCR job for this patient (#660). Read-only.

    ``kind`` (e.g. ``reocr``, ``classify_scorecard``; #1067): answer only for a
    job of that kind; another job (in memory or the last re-OCR row) gives
    ``state: none`` with ``result: kind_mismatch`` and that job's kind. Every
    kind in ``STATUS_KINDS`` is accepted (#1311: also the automatic
    ``auto_lab`` / ``auto_clinical``, the restore / confirm slots and
    ``curated_run``); a finished job a newer one replaced still answers, with
    ``superseded_by``. Any other kind: ``unknown kind``.
    A finished dry ``clinical_preview`` / ``lab_preview`` / ``llm_shadow`` job
    survives a deploy as a persisted report (#1240, codes and counts only),
    returned when memory has no job of that kind.

    Args:
        run_row_id: read one persisted job row of this patient by id (a dry
            job report or a re-OCR / re-read row), e.g. an older batch; the
            id is in the job (``run_row_id``) once its report is persisted."""
    if kind is not None and not _STATUS_KIND_RE.match(kind):
        return json.dumps({"error": "invalid_value", "param": "kind"})
    if kind is not None and kind not in STATUS_KINDS:  # #1311: one list of job kinds
        return json.dumps(
            {"error": "invalid_value", "param": "kind", "kinds": sorted(STATUS_KINDS)}
        )
    if run_row_id is not None and (isinstance(run_row_id, bool) or not isinstance(run_row_id, int)
                                   or run_row_id < 1):  # fmt: skip
        return json.dumps({"error": "invalid_value", "param": "run_row_id"})
    pid = await _resolve_patient_id(patient_slug, ctx)
    out = await reocr_status(_get_db(ctx), pid, kind, run_row_id)
    return json.dumps(out, ensure_ascii=False, default=str)


SCORECARD_KINDS = ("extraction", "classification", "chat")
SCORECARD_REPORT_MAX_LIMIT = 50


def _scorecard_kind(report: dict | None) -> str | None:
    """A row's kind; a finished row without one is an extraction scorecard
    (#773); a row with no report yet (running, cut) has none."""
    if not isinstance(report, dict):
        return None
    return report.get("kind") or "extraction"


def _scorecard_summary(row: dict) -> dict:
    """One listing line: ids, status, times, kind, label and the gate; the
    totals only by their key names (the full report: call with ``label``)."""
    report = row.get("report") if isinstance(row.get("report"), dict) else None
    totals = (report or {}).get("totals")
    gate = (report or {}).get("gate")
    if gate is None and isinstance(totals, dict):
        gate = totals.get("gate")  # the extraction scorecard keeps it in its totals
    return {
        "id": row.get("id"),
        "status": row.get("status"),
        "started_at": row.get("started_at"),
        "finished_at": row.get("finished_at"),
        "kind": _scorecard_kind(report),
        "label": (report or {}).get("label"),
        "partial": (report or {}).get("partial"),
        "gate": gate,
        "totals_keys": sorted(totals) if isinstance(totals, dict) else None,
    }


async def curated_scorecard_report(
    ctx: Context,
    patient_slug: str,
    label: str | None = None,
    kind: str | None = None,
    limit: int = 10,
) -> str:
    """Read stored scorecards of ONE patient (#773). Read-only, admin only.

    With ``label``: every stored scorecard row whose label equals it exactly,
    newest first: ``{"label", "rows": [{id, status, started_at, finished_at,
    kind, label, report}]}``; ``report`` is the stored summary as-is (label,
    settings, versions, totals, gate, delta: counts and codes only, through
    the same redaction as every curated run reader). Without ``label``: the
    newest ``limit`` (1-50) scorecard rows as ``{"rows": [{id, status,
    started_at, finished_at, kind, label, partial, gate, totals_keys}]}``.
    Interrupted and failed rows are listed too (a cut row has no report:
    kind and label null). Writes nothing.

    Args:
        patient_slug: the patient (required).
        label: exact scorecard label, e.g. "before-1025".
        kind: "extraction" (also rows without a kind), "classification" or
            "chat"; null = every kind.
        limit: rows to return (1-50, default 10).
    """
    from oncofiles.tools._helpers import _require_admin_or_raise

    try:
        _require_admin_or_raise("curated_scorecard_report")
    except ValueError:
        return json.dumps({"error": "forbidden"})
    if not (patient_slug or "").strip():
        return json.dumps({"error": "patient_slug_required"})
    if label is not None and not _SCORECARD_LABEL.fullmatch(str(label)):
        return json.dumps({"error": "invalid_value", "param": "label"})
    if kind is not None and kind not in SCORECARD_KINDS:
        return json.dumps({"error": "invalid_value", "param": "kind",
                           "kinds": list(SCORECARD_KINDS)})  # fmt: skip
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= SCORECARD_REPORT_MAX_LIMIT
    ):
        return json.dumps({"error": "invalid_value", "param": "limit",
                           "max": SCORECARD_REPORT_MAX_LIMIT})  # fmt: skip
    pid = await _resolve_patient_id(patient_slug, ctx)
    db = _get_db(ctx)
    if label is not None:
        rows = await db.list_scorecards(
            patient_id=pid, label=label, kind=kind, limit=SCORECARD_REPORT_MAX_LIMIT
        )
        out = {
            "label": label,
            "rows": [
                {
                    "id": r.get("id"),
                    "status": r.get("status"),
                    "started_at": r.get("started_at"),
                    "finished_at": r.get("finished_at"),
                    "kind": _scorecard_kind(r.get("report")),
                    "label": label,
                    "report": r.get("report"),
                }
                for r in rows
            ],
        }
        if not rows:
            out["result"] = "not_found"
        return json.dumps(out, ensure_ascii=False, default=str)
    rows = await db.list_scorecards(patient_id=pid, kind=kind, limit=limit)
    return json.dumps(
        {"rows": [_scorecard_summary(r) for r in rows]}, ensure_ascii=False, default=str
    )


RESTORE_REASON_MAX = 200


async def _audit_restore(db, pid: str, out: dict, *, caller_hash: str | None) -> None:
    """One activity_log row per REAL restore (#806): ids and counts only,
    the caller as a keyed hash; never the reason, a value or the text."""
    from oncofiles.models import ActivityLogEntry

    counts = {k: v for k, v in out.items() if isinstance(v, int) and not isinstance(v, bool)}
    try:
        await db.insert_activity_log(
            ActivityLogEntry(
                patient_id=pid,
                session_id="curated-restore",
                agent_id="mcp",
                tool_name="curated_restore_sidecar",
                input_summary=json.dumps(
                    {
                        "caller_email_hash": caller_hash,
                        "document_id": out.get("document_id"),
                        "backup_id": out.get("backup_id"),
                        "backup_kind": out.get("backup_kind"),
                        "dry_run": False,
                        "pre_store": out.get("pre_store"),
                    }
                ),
                output_summary=json.dumps(
                    {
                        "result": out.get("result"),
                        "restore_backup_id": out.get("restore_backup_id"),
                        "index": (out.get("index") or {}).get("status"),
                        **counts,
                    }
                ),
                status="ok" if out.get("result") == "restored" else "error",
                error_message=out.get("error"),
                tags=json.dumps(["curated", "restore", "real", "pre-store"]),
            )
        )
    except Exception:
        logger.exception("could not write the activity_log row for a sidecar restore")


async def restore_sidecar_for(
    db,
    pid: str,
    document_id: int,
    backup_id: str,
    *,
    dry_run: bool = True,
    caller_hash: str | None = None,
) -> dict:
    """Restore one document's sidecar from its re-OCR backup (#806). The
    caller has resolved ``pid`` and checked admin scope and the reason.

    Holds ``patient_lock(pid)`` for the whole operation and refuses while a
    run, re-OCR/re-read/extraction job, index or another restore is active
    for the patient. A real restore writes only inside ``contract_writes()``
    through ``drive_ops`` (backup of the current sidecar first, then the
    verified update), then re-indexes the patient. Never deletes anything."""
    from oncofiles.cloud_guard import local_only
    from oncofiles.curated.reocr import RestoreRefusedError, restore_sidecar
    from oncofiles.server import _create_patient_clients

    row = next(
        (r for r in await db.curated_reocr_candidates(patient_id=pid) if r["id"] == document_id),
        None,
    )  # SQL-scoped to the patient: a foreign id is simply not found
    sidecar_id = ((row or {}).get("structured_metadata") or {}).get("curated", {}).get("sidecar_id")
    if row is None or not sidecar_id:
        return {"error": "not_found"}
    if (
        _busy(pid)
        or patient_lock(pid).locked()
        or (_restoring.get(pid) or {}).get("state") == "running"
    ):
        return {"error": "busy"}
    # the slot is reserved before any await: two calls can never both start
    _restoring[pid] = job = {
        "kind": "restore", "state": "running", "dry_run": dry_run,
        "document_id": document_id, "backup_id": backup_id,
        "started_at": datetime.now(UTC).isoformat(),
    }  # fmt: skip
    doc = {"document_id": document_id, "filename": row["filename"], "sidecar_id": sidecar_id}
    out: dict = {"document_id": document_id, "backup_id": backup_id, "dry_run": dry_run}
    try:
        if not dry_run:
            # Same safety bar as every other write job (#573): a verified copy of
            # the DB before any Drive write or re-index, or nothing at all.
            from oncofiles.pre_store import PreStoreError, make_copy

            try:
                job["pre_store"] = out["pre_store"] = await asyncio.to_thread(
                    make_copy, db, "restore"
                )
            except Exception as exc:
                reason = str(exc) if isinstance(exc, PreStoreError) else type(exc).__name__
                logger.error("pre-store copy failed for %s (%s): restore refused", pid[:8], reason)
                out.update(error="pre_store_failed", error_type=type(exc).__name__)
                return out
        async with patient_lock(pid):
            clients = await _create_patient_clients(db, pid)
            if not clients or clients[0] is None:
                out["error"] = "drive_not_connected"
                return out
            gdrive, folder_id = clients[0], clients[3]

            def _blocking():
                own = gdrive.dedicated_copy()
                try:
                    with local_only("curated sidecar restore"):
                        from oncofiles.curated.drive_ops import DriveOps

                        kwargs = dict(dry_run=dry_run, now=datetime.now(UTC))
                        if dry_run:
                            return restore_sidecar(DriveOps(own), folder_id, doc, backup_id,
                                                   **kwargs)  # fmt: skip
                        with own.contract_writes():
                            return restore_sidecar(DriveOps(own), folder_id, doc, backup_id,
                                                   **kwargs)  # fmt: skip
                finally:
                    own.close()

            try:
                out.update(await asyncio.to_thread(_blocking))
            except RestoreRefusedError as exc:
                out["error"] = _reason_code(str(exc))  # a reason code; nothing was written
                return out
            except Exception as exc:
                logger.exception("curated sidecar restore failed for doc %s", document_id)
                out.update(result="failed", error="internal", error_type=type(exc).__name__)
            # one INFO line per attempt: ids and the read-back result, never content
            logger.info(
                "curated restore: document_id=%s backup_id=%s dry_run=%s verify=%s result=%s",
                document_id, backup_id, dry_run,
                "skipped" if dry_run else ("ok" if out.get("result") == "restored" else "failed"),
                out.get("result"),
            )  # fmt: skip
            if out.get("result") == "restored":
                out["index"] = await _index_patient_lock_held(db, pid, force_ids={document_id})
    finally:
        job.update(state="failed" if out.get("error") else "done", result=out.get("result"),
                   finished_at=datetime.now(UTC).isoformat())  # fmt: skip
        if not dry_run and out.get("result") in ("restored", "failed"):
            await _audit_restore(db, pid, out, caller_hash=caller_hash)
    return out


# ── #919: a caregiver confirms a reviewed filed document "as is" (dashboard) ──


async def _audit_confirm_review(
    db, pid: str, document_id: int, codes: list[str], result: str, caller_hash: str | None
) -> None:
    """One activity_log row per confirm attempt that reached Drive: the
    document id, the codes set aside, the keyed caller hash and the result.
    Never a filename, the sidecar text or an e-mail."""
    from oncofiles.models import ActivityLogEntry

    try:
        await db.insert_activity_log(
            ActivityLogEntry(
                patient_id=pid,
                session_id="curated-confirm-review",
                agent_id="dashboard",
                tool_name="curated_confirm_review",
                input_summary=json.dumps(
                    {"document_id": document_id, "caller_email_hash": caller_hash}
                ),
                output_summary=json.dumps({"result": result, "codes_set_aside": codes}),
                status="ok" if result == "confirmed" else "error",
                tags=json.dumps(["curated", "confirm_review", "dashboard"]),
            )
        )
    except Exception:
        logger.exception("could not write the activity_log row for a review confirm")


async def confirm_review_for(
    db, pid: str, document_id: int, *, caller_hash: str | None = None
) -> tuple[int, dict]:
    """Confirm a filed curated document in review "as is" (#919): ``(status, body)``.

    The caller has passed the dashboard ACL (caregiver of ``pid``). Checks the
    row (curated mirror row, ``review_needed``, a sidecar, only
    ``confirm_review.CONFIRMABLE_CODES``), refuses while a run, job, index or
    restore is active for the patient, then holds ``patient_lock`` and writes
    the #900 override line into the sidecar inside ``contract_writes()``
    through ``drive_ops`` (``confirm_review.confirm``: the sidecar's current
    text is checked again first), and re-indexes that one document. A second
    confirm is idempotent (200 ``already_resolved``, nothing written). Any
    Drive error → 502, nothing else changed.
    """
    from oncofiles import document_stage
    from oncofiles.curated import confirm_review
    from oncofiles.server import _create_patient_clients

    doc = await db.get_document(document_id, patient_id=pid)  # SQL-scoped: foreign = None
    if doc is None or doc.deleted_at is not None:
        return 404, {"error": "not_found"}
    meta = document_stage._metadata(doc.structured_metadata)
    if not doc.gdrive_id or not document_stage.is_curated_row(doc.file_id, meta) or not meta:
        return 409, {"error": "not_curated"}
    curated = document_stage._curated(meta)
    if curated.get("review_override") is True:
        return 200, {"result": "already_resolved", "already_resolved": True}
    if not document_stage._review_needed(meta):
        return 409, {"error": "not_in_review"}
    sidecar_id = curated.get("sidecar_id")
    if not sidecar_id or meta.get("text_source"):
        return 409, {"error": "no_sidecar"}
    codes = document_stage.review_reason_codes(meta)
    if confirm_review.hard_codes(codes):
        return 409, {"error": "hard_check", "codes": confirm_review.hard_codes(codes)}
    if _confirm_blocked(pid):
        return 409, {"error": "busy"}
    # the slot is reserved before any await: two calls can never both start,
    # and run_active() counts it (CI deploys wait for the write + index)
    _restoring[pid] = job = {
        "kind": "confirm_review", "state": "running", "document_id": document_id,
        "started_at": datetime.now(UTC).isoformat(),
    }  # fmt: skip
    status, out = 500, {"error": "internal"}
    try:
        async with patient_lock(pid):
            try:
                clients = await _create_patient_clients(db, pid)
            except Exception as exc:
                logger.warning("curated confirm-review: Drive client failed (%s)",
                               type(exc).__name__)  # fmt: skip
                status, out = 502, {"error": "drive_failed"}
                return status, out
            if not clients or clients[0] is None:
                status, out = 409, {"error": "drive_not_connected"}
                return status, out
            gdrive = clients[0]
            today = datetime.now(UTC).date()

            def _blocking():
                from oncofiles.curated.drive_ops import DriveOps

                own = gdrive.dedicated_copy()
                try:
                    with own.contract_writes():
                        return confirm_review.confirm(DriveOps(own), sidecar_id, today)
                finally:
                    own.close()

            try:
                done = await asyncio.to_thread(_blocking)
            except confirm_review.AlreadyResolvedError:
                status, out = 200, {"result": "already_resolved", "already_resolved": True}
            except confirm_review.ConfirmRefusedError as exc:
                status, out = 409, {"error": _reason_code(exc.code)}
            except Exception as exc:
                logger.warning(
                    "curated confirm-review: document_id=%s drive write failed (%s)",
                    document_id, type(exc).__name__,
                )  # fmt: skip
                status, out = 502, {"error": "drive_failed"}
                await _audit_confirm_review(db, pid, document_id, codes, "drive_failed",
                                            caller_hash)  # fmt: skip
            else:
                # the sidecar is written; a failed re-index only delays the
                # dashboard row until the next index (startup, run, nightly)
                try:
                    index = await _index_patient_lock_held(db, pid, force_ids={document_id})
                    index_state = index.get("status") or ("errors" if index.get("errors") else "ok")
                except Exception as exc:
                    logger.warning(
                        "curated confirm-review: document_id=%s re-index failed (%s)",
                        document_id, type(exc).__name__,
                    )  # fmt: skip
                    index_state = "failed"
                status, out = (
                    200,
                    {
                        "result": "confirmed",
                        "codes": done["codes"],
                        "index": index_state,
                    },
                )
                await _audit_confirm_review(db, pid, document_id, done["codes"], "confirmed",
                                            caller_hash)  # fmt: skip
            logger.info(
                "curated confirm-review: document_id=%s codes=%s status=%s result=%s",
                document_id, ",".join(codes), status, out.get("result") or out.get("error"),
            )  # fmt: skip
            return status, out
    finally:
        job.update(state="done" if status == 200 else "failed",
                   finished_at=datetime.now(UTC).isoformat())  # fmt: skip


async def confirm_inbox_review_for(
    db, pid: str, drive_id: str, *, caller_hash: str | None = None
) -> tuple[int, dict]:
    """Confirm a file still in the curated INBOX "as is": ``(status, body)``.

    The maintainer's #900 override, from the dashboard (decision 2026-12-02:
    a blank back side or a small turned stamp must not need the maintainer).
    The caller has passed the dashboard ACL (caregiver of ``pid``). The file
    is looked up in this patient's own in-memory inbox snapshot (the probe's,
    never a client-given sidecar id): it must be held for review with only
    ``confirm_review.INBOX_CONFIRMABLE_CODES`` (the vision soft reasons).
    Refused while a run, job, index or restore is active; then, holding
    ``patient_lock``, the override line goes into its sidecar inside
    ``contract_writes()`` through ``drive_ops`` (the sidecar's current text is
    checked again). The next continuous run files it with every hard check of
    ``classify.validate``. Idempotent; a Drive error → 502, nothing changed.
    """
    from oncofiles.curated import confirm_review
    from oncofiles.server import _create_patient_clients

    entry = next((e for e in inbox_snapshot(pid) if e.get("id") == drive_id), None)
    if entry is None:
        return 404, {"error": "not_found"}
    if not entry.get("review"):
        return 409, {"error": "not_in_review"}
    codes = list(entry.get("review_codes") or [])
    hard = confirm_review.hard_codes(codes, confirm_review.INBOX_CONFIRMABLE_CODES)
    if hard:
        return 409, {"error": "hard_check", "codes": hard}
    sidecar_id = entry.get("sidecar_id")
    if not sidecar_id:
        return 409, {"error": "no_sidecar"}
    if _confirm_blocked(pid):
        return 409, {"error": "busy"}
    _restoring[pid] = job = {
        "kind": "confirm_inbox_review", "state": "running",
        "started_at": datetime.now(UTC).isoformat(),
    }  # fmt: skip
    status, out = 500, {"error": "internal"}
    try:
        async with patient_lock(pid):
            try:
                clients = await _create_patient_clients(db, pid)
            except Exception as exc:
                logger.warning("curated confirm-inbox-review: Drive client failed (%s)",
                               type(exc).__name__)  # fmt: skip
                status, out = 502, {"error": "drive_failed"}
                return status, out
            if not clients or clients[0] is None:
                status, out = 409, {"error": "drive_not_connected"}
                return status, out
            gdrive = clients[0]
            today = datetime.now(UTC).date()

            def _blocking():
                from oncofiles.curated.drive_ops import DriveOps

                own = gdrive.dedicated_copy()
                try:
                    with own.contract_writes():
                        return confirm_review.confirm(
                            DriveOps(own), sidecar_id, today,
                            confirm_review.INBOX_CONFIRMABLE_CODES,
                        )  # fmt: skip
                finally:
                    own.close()

            try:
                done = await asyncio.to_thread(_blocking)
            except confirm_review.AlreadyResolvedError:
                status, out = 200, {"result": "already_resolved", "already_resolved": True}
            except confirm_review.ConfirmRefusedError as exc:
                status, out = 409, {"error": _reason_code(exc.code)}
            except Exception as exc:
                logger.warning("curated confirm-inbox-review: drive write failed (%s)",
                               type(exc).__name__)  # fmt: skip
                status, out = 502, {"error": "drive_failed"}
                await _audit_confirm_inbox_review(db, pid, codes, "drive_failed", caller_hash)
            else:
                # the row shows "waiting to be processed" until the next probe
                snap = _inbox_snapshots.get(pid)
                if snap is not None and drive_id in snap.entries:
                    snap.entries[drive_id]["review"] = False
                status, out = 200, {"result": "confirmed", "codes": done["codes"]}
                await _audit_confirm_inbox_review(db, pid, done["codes"], "confirmed",
                                                  caller_hash)  # fmt: skip
            logger.info(
                "curated confirm-inbox-review: patient=%s codes=%s status=%s result=%s",
                pid[:4], ",".join(codes), status, out.get("result") or out.get("error"),
            )  # fmt: skip
            return status, out
    finally:
        job.update(state="done" if status == 200 else "failed",
                   finished_at=datetime.now(UTC).isoformat())  # fmt: skip


async def _audit_confirm_inbox_review(
    db, pid: str, codes: list[str], result: str, caller_hash: str | None
) -> None:
    """One activity_log row per inbox confirm that reached Drive: the codes set
    aside, the keyed caller hash and the result. Never a filename, an id of
    the file, the sidecar text or an e-mail."""
    from oncofiles.models import ActivityLogEntry

    try:
        await db.insert_activity_log(
            ActivityLogEntry(
                patient_id=pid,
                session_id="curated-confirm-inbox-review",
                agent_id="dashboard",
                tool_name="curated_confirm_inbox_review",
                input_summary=json.dumps({"caller_email_hash": caller_hash}),
                output_summary=json.dumps({"result": result, "codes_set_aside": codes}),
                status="ok" if result == "confirmed" else "error",
                tags=json.dumps(["curated", "confirm_review", "inbox", "dashboard"]),
            )
        )
    except Exception:
        logger.exception("could not write the activity_log row for an inbox confirm")


# ── fact reviews journaled into the curated sidecar (#1052) ─────────────

# Documents (sidecars) written per drain: one tool call, one loop pass or one
# backfill call stays short; the rest waits in the outbox.
FACT_REVIEW_DRAIN_DOCS = 20
FACT_REVIEW_BACKFILL_DOCS = 20
_FACT_REVIEW_ACTIONS = ("verified", "unverified", "corrected")


def _journal_sidecar(doc) -> str | None:
    """The sidecar Drive id of a curated mirror row, else None (a legacy or
    Drive-only row, a text note without a sidecar, a deleted row)."""
    from oncofiles import document_stage

    if doc is None or doc.deleted_at is not None or not doc.gdrive_id:
        return None
    meta = document_stage._metadata(doc.structured_metadata)
    if not meta or not document_stage.is_curated_row(doc.file_id, meta):
        return None
    if meta.get("text_source"):
        return None
    return document_stage._curated(meta).get("sidecar_id") or None


def _not_journaled_reason(doc) -> str | None:
    """#1073 G1: why a review on a CURATED row cannot be journaled into Drive.

    ``text_note`` (a curated text note is its own text and has no sidecar; an
    original is never written) or ``no_sidecar`` (a curated row without a
    known sidecar id); None for every other row (legacy, Drive-only, deleted),
    which keeps its old answer. The review itself stands in the DB."""
    from oncofiles import document_stage

    if doc is None or doc.deleted_at is not None:
        return None
    meta = document_stage._metadata(doc.structured_metadata)
    if not meta or not document_stage.is_curated_row(doc.file_id, meta):
        return None
    return "text_note" if meta.get("text_source") else "no_sidecar"


async def _fact_review_entry(db, pid: str, action: str, fact: dict, fid: str | None,
                             agent_user: str | None) -> dict | None:  # fmt: skip
    from oncofiles.curated import fact_review_journal as fj

    if action == "corrected":  # the day the extractor dated the fact (first version)
        day = await db.original_fact_day(fact, patient_id=pid)
    else:
        day = (fact.get("occurred_at") or "")[:10] or None
    at = fj.normalise_at(fact.get("updated_at")) or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return fj.make_entry(action, fact, fact_id=fid, day=day, at=at, by=fj.by_of(agent_user))


async def journal_fact_review(db, pid: str, result: dict, agent_user: str) -> str | None:
    """After a committed ``verify_fact`` / ``unverify_fact`` / ``correct_fact``:
    queue the review for the fact's curated sidecar and try to write it now.

    Returns None for a fact that is not on a curated mirror row with a sidecar
    (legacy rows are unchanged), ``not_journaled`` for a curated row that has
    no sidecar (#1073 G1; the reason goes into ``result["drive_journal_reason"]``:
    ``text_note`` | ``no_sidecar``), else ``written`` (in Drive now), ``pending``
    (queued: a run or job of the patient is active, Drive is unreachable; the
    curated loop writes it when idle) or ``skipped`` (an entry that would not
    validate, e.g. an e-mail-like corrected text; the DB change stands).
    """
    action = result.get("status")
    fact = result.get("fact") or {}
    if action not in _FACT_REVIEW_ACTIONS or fact.get("source_document_id") is None:
        return None
    doc_id = int(fact["source_document_id"])
    doc = await db.get_document(doc_id, patient_id=pid)
    if _journal_sidecar(doc) is None:
        reason = _not_journaled_reason(doc)
        if reason is None:
            return None  # legacy / Drive-only / deleted row: unchanged
        result["drive_journal_reason"] = reason
        return "not_journaled"
    fid = fact.get("fhir_id")
    if not fid:
        fid = (await db.effective_fact_ids(patient_id=pid, document_ids=[doc_id])).get(fact["id"])
    entry = await _fact_review_entry(db, pid, action, fact, fid, agent_user)
    if entry is None:
        return "skipped"
    row_id = await db.enqueue_fact_review(patient_id=pid, document_id=doc_id, entry=entry)
    try:
        await drain_fact_review_outbox(db, pid)
    except Exception as exc:  # the row stays pending; the loop retries
        logger.warning("fact review journal: drain failed (%s)", type(exc).__name__)
    state = await db.fact_review_outbox_state(row_id, patient_id=pid)
    return "written" if state == "written" else "pending"


async def journal_lesion_link_review(db, pid: str, review_id: int, agent_user: str) -> str | None:
    """After a committed ``confirm_lesion_link`` decision (#1108): queue it for
    the sidecar of the LATER lesion's document (key ``lesion_link_review``)
    through the ``fact_review_outbox`` and try to write it now.

    None when that document is not a curated mirror row with a sidecar (the
    decision stands in the DB only, as before), else ``written`` / ``pending``
    / ``skipped`` like :func:`journal_fact_review`."""
    from oncofiles.curated import fact_review_journal as fj

    row = await db.lesion_link_review_row(review_id, patient_id=pid)
    if row is None:
        return None
    doc_id = int(row["later_document_id"])
    if _journal_sidecar(await db.get_document(doc_id, patient_id=pid)) is None:
        return None
    entry = fj.make_lesion_entry(
        link_id=row["link_uuid"], earlier_key=row["earlier_key"], later_key=row["later_key"],
        decision=row["decision"], proposed_as=row["proposed_as"],
        match_reason=row.get("match_reason"),
        at=fj.normalise_at(row.get("created_at"))
        or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        by=fj.by_of(agent_user),
    )  # fmt: skip
    if entry is None:
        return "skipped"
    outbox_id = await db.enqueue_fact_review(patient_id=pid, document_id=doc_id, entry=entry)
    try:
        await drain_fact_review_outbox(db, pid)
    except Exception as exc:  # the row stays pending; the loop retries
        logger.warning("lesion link journal: drain failed (%s)", type(exc).__name__)
    state = await db.fact_review_outbox_state(outbox_id, patient_id=pid)
    return "written" if state == "written" else "pending"


async def drain_fact_review_outbox(db, pid: str, *, max_docs: int = FACT_REVIEW_DRAIN_DOCS) -> dict:
    """Write the patient's pending fact review entries into their sidecars.

    Never during a curated run, a write-capable job, a restore / confirm or a
    held patient lock of the patient (``_confirm_blocked``: ``busy``, nothing
    touched). Takes a ``_restoring`` slot (kind ``fact_review_journal``, so
    ``run_active()`` counts it and CI deploys wait), holds ``patient_lock`` and
    writes inside ``contract_writes()`` through ``drive_ops`` (one
    ``update_text`` per sidecar, read back, never retried). A Drive error keeps
    the rows pending (one attempt counted) and stops the drain; a refusal of
    the sidecar (``JournalRefusedError``) or a row that is no longer curated
    ends ``failed``. Counts only.
    """
    from oncofiles.curated import fact_review_journal as fj
    from oncofiles.server import _create_patient_clients

    if _confirm_blocked(pid):
        return {"status": "busy"}
    # the slot is reserved before any await: two drains never both start
    _restoring[pid] = job = {
        "kind": "fact_review_journal", "state": "running",
        "started_at": datetime.now(UTC).isoformat(),
    }  # fmt: skip
    out = {"status": "ok", "written": 0, "unchanged": 0, "failed": 0, "remaining": 0}
    try:
        rows = await db.pending_fact_reviews(patient_id=pid)
        if not rows:
            out["status"] = "idle"
            return out
        async with patient_lock(pid):
            try:
                clients = await _create_patient_clients(db, pid)
            except Exception as exc:
                logger.warning("fact review journal: Drive client failed (%s)",
                               type(exc).__name__)  # fmt: skip
                clients = None
            if not clients or clients[0] is None:
                out.update(status="drive_unavailable", remaining=len(rows))
                return out
            gdrive = clients[0]
            groups: dict[int, list[dict]] = {}
            for r in rows:
                groups.setdefault(r["source_document_id"], []).append(r)
            for n, (doc_id, group) in enumerate(groups.items()):
                ids = [r["id"] for r in group]
                if n >= max_docs or out["status"] != "ok":
                    out["remaining"] += len(ids)
                    continue
                sidecar_id = _journal_sidecar(await db.get_document(doc_id, patient_id=pid))
                if sidecar_id is None:
                    await db.mark_fact_reviews_failed(ids, patient_id=pid, error="not_curated",
                                                      permanent=True)  # fmt: skip
                    out["failed"] += len(ids)
                    continue
                entries = [r["entry"] for r in group]

                def _blocking(sidecar_id=sidecar_id, entries=entries):
                    from oncofiles.curated.drive_ops import DriveOps

                    own = gdrive.dedicated_copy()
                    try:
                        with own.contract_writes():
                            return fj.write(DriveOps(own), sidecar_id, entries)
                    finally:
                        own.close()

                try:
                    res = await asyncio.to_thread(_blocking)
                except fj.JournalRefusedError as exc:
                    await db.mark_fact_reviews_failed(ids, patient_id=pid, error=exc.code,
                                                      permanent=True)  # fmt: skip
                    out["failed"] += len(ids)
                except Exception as exc:
                    await db.mark_fact_reviews_failed(ids, patient_id=pid,
                                                      error=type(exc).__name__)  # fmt: skip
                    out.update(status="drive_failed")
                    out["remaining"] += len(ids)
                    logger.warning("fact review journal: document_id=%s write failed (%s)",
                                   doc_id, type(exc).__name__)  # fmt: skip
                else:
                    await db.mark_fact_reviews_written(ids, patient_id=pid)
                    out[res] += len(ids)
        logger.info("fact review journal %s: %s", pid[:8], out)
        return out
    finally:
        job.update(state="done", finished_at=datetime.now(UTC).isoformat())


async def drain_fact_review_outboxes(db) -> None:
    """The curated loop's idle pass: drain every patient with pending entries
    whose curated work is idle (a busy patient waits for the next pass)."""
    for pid in await db.patients_with_pending_fact_reviews():
        if _stopping.is_set():
            return
        if _confirm_blocked(pid):
            continue
        try:
            await drain_fact_review_outbox(db, pid)
        except Exception as exc:
            logger.warning("fact review journal: drain of %s failed (%s)", pid[:8],
                           type(exc).__name__)  # fmt: skip


async def _audit_fact_review_backfill(db, pid: str, out: dict, *, caller_hash) -> None:
    from oncofiles.models import ActivityLogEntry

    try:
        await db.insert_activity_log(
            ActivityLogEntry(
                patient_id=pid,
                session_id="curated-fact-review-backfill",
                agent_id="mcp",
                tool_name="curated_fact_review_backfill",
                input_summary=json.dumps({"caller_email_hash": caller_hash, "dry_run": False}),
                output_summary=json.dumps(
                    {k: out.get(k) for k in ("totals", "enqueued", "drain", "remaining_documents")},
                    default=str,
                ),
                duration_ms=0,
                status="ok" if not out.get("error") else "error",
                tags='["fact_review","curated","1052"]',
            )
        )
    except Exception:
        logger.exception("could not write the activity_log row for a fact review backfill")


async def fact_review_backfill(db, pid: str, *, dry_run: bool = True,
                               caller_hash: str | None = None) -> dict:  # fmt: skip
    """Journal the patient's EXISTING verifications and corrections (#1052).

    Active ``verified`` / ``corrected`` facts on curated mirror rows with a
    sidecar, minus those the sidecar journal (as last indexed) or the outbox
    (pending / written) already holds. Dry run: counts per document, nothing
    written. Real run: refused while any curated work of the patient runs
    (``patient_work_reason``); enqueues the entries of at most
    ``FACT_REVIEW_BACKFILL_DOCS`` documents, drains them, reports
    ``remaining_documents`` (call again), one ``activity_log`` row. Counts only.
    """
    from oncofiles.curated import fact_review_journal as fj

    facts = await db.reviewed_curated_facts(patient_id=pid)
    doc_ids = sorted({f["source_document_id"] for f in facts})
    sidecars = {d: _journal_sidecar(await db.get_document(d, patient_id=pid)) for d in doc_ids}
    fids = await db.effective_fact_ids(patient_id=pid, document_ids=doc_ids) if doc_ids else {}
    held: set[tuple] = set()
    for row in await db.fact_review_entries(patient_id=pid, states=("pending", "written")):
        e = fj.clean_entry(row["entry"])
        if e:
            held.add((e["fact_id"], e["action"], e["at"]))
    journals: dict[int, dict] = {}
    per_doc: dict[int, dict] = {}
    todo: dict[int, list[dict]] = {}
    skipped = {"not_curated": 0, "invalid": 0}
    for f in facts:
        d = f["source_document_id"]
        if not sidecars.get(d):
            skipped["not_curated"] += 1
            continue
        if d not in journals:
            journals[d] = fj.latest_by_fact(
                await db.stored_fact_review_journal(patient_id=pid, document_id=d)
            )
        fid = f.get("fhir_id") or fids.get(f["id"])
        entry = await _fact_review_entry(db, pid, f["verification"], f, fid, f.get("updated_by"))
        if entry is None:
            skipped["invalid"] += 1
            continue
        doc = per_doc.setdefault(d, {"document_id": d, "verified": 0, "corrected": 0,
                                     "already_journaled": 0})  # fmt: skip
        stored = journals[d].get(entry["fact_id"])
        # idempotent: the same review (action, time, value) already in the sidecar
        # journal or the outbox, or a NEWER sidecar entry for the fact
        if (
            (entry["fact_id"], entry["action"], entry["at"]) in held
            or fj.same_review(stored, entry)
            or (stored and stored["at"] > entry["at"])
        ):
            doc["already_journaled"] += 1
            continue
        doc[entry["action"]] += 1
        todo.setdefault(d, []).append(entry)
    documents = [per_doc[d] for d in sorted(per_doc)]
    totals = {
        "documents": len(documents),
        "documents_to_journal": len(todo),
        "verified": sum(x["verified"] for x in documents),
        "corrected": sum(x["corrected"] for x in documents),
        "already_journaled": sum(x["already_journaled"] for x in documents),
        "skipped": skipped,
    }
    out: dict = {"dry_run": dry_run, "totals": totals, "documents": documents}
    if dry_run:
        out["result"] = "previewed"
        return out
    if reason := patient_work_reason(pid):
        return {**out, "error": "busy", "busy_reason": reason}
    batch = list(todo)[:FACT_REVIEW_BACKFILL_DOCS]
    enqueued = 0
    for d in batch:
        for entry in todo[d]:
            await db.enqueue_fact_review(patient_id=pid, document_id=d, entry=entry)
            enqueued += 1
    out["enqueued"] = enqueued
    out["drain"] = await drain_fact_review_outbox(db, pid, max_docs=FACT_REVIEW_BACKFILL_DOCS)
    pending_docs = {r["source_document_id"] for r in await db.pending_fact_reviews(patient_id=pid)}
    out["remaining_documents"] = len(set(todo) - set(batch)) + len(pending_docs)
    out["result"] = "journaled"
    await _audit_fact_review_backfill(db, pid, out, caller_hash=caller_hash)
    return out


async def curated_fact_review_backfill(
    ctx: Context,
    patient_slug: str | None = None,
    dry_run: bool = True,
) -> str:
    """ADMIN: journal a patient's existing fact verifications and corrections
    into the curated Drive sidecars (#1052), so a re-index restores them.

    Dry run (default) lists per document how many verified / corrected facts
    would be journaled and how many the sidecar or the outbox already holds;
    nothing is written. A real run (dry_run=false) is refused while any
    curated run or job of the patient is active, writes the entries of at most
    20 documents (one front-matter line per sidecar, read back, the body byte
    for byte), and reports ``remaining_documents`` (call again until zero).
    Counts only; never a value. ``patient_slug`` is required.
    """
    from oncofiles.tools._helpers import _require_admin_or_raise

    try:
        _require_admin_or_raise("curated_fact_review_backfill")
    except ValueError:
        return json.dumps({"error": "forbidden"})
    if not (patient_slug or "").strip():
        return json.dumps({"error": "patient_slug_required"})
    pid = await _resolve_patient_id(patient_slug, ctx)
    out = await fact_review_backfill(
        _get_db(ctx), pid, dry_run=bool(dry_run), caller_hash=caller_email_hash(_caller_email())
    )
    return json.dumps(out, ensure_ascii=False, default=str)


async def curated_restore_sidecar(
    ctx: Context,
    document_id: int,
    backup_id: str,
    patient_slug: str | None = None,
    dry_run: bool = True,
    reason: str = "",
) -> str:
    """ADMIN: put a re-OCR backup back as a curated document's sidecar (#806),
    or promote a kept re-OCR candidate to it.

    For a document a re-OCR rewrote with less text, or one whose re-OCR ended
    in ``review`` and whose new transcription a person checked and prefers.
    ``backup_id`` must be the Drive id of a file in the patient's curated logs
    folder named ``_reocr-backup-*-<that document's filename>.md`` or
    ``_reocr-candidate-*-<that document's filename>.md`` (the ``candidate`` id
    of a ``review`` entry in a re-OCR report); anything else is refused. The
    result's ``backup_kind`` is ``reocr_backup`` or ``reocr_candidate``. Dry
    run (default) reports only counts (characters, numbers, dates of the
    current and the backup or candidate text). A real run (dry_run=false)
    first copies the current sidecar to the logs folder
    (``_restore-backup-<ts>-…``), then writes the backup's or candidate's
    text into the sidecar with read-back verification, then re-indexes the
    patient. Nothing is deleted. ``reason`` (required, at most 200 characters)
    is asked for accountability and never stored or logged. Refused while a
    run or job is active for the patient.
    """
    from oncofiles.tools._helpers import _require_admin_or_raise

    try:
        _require_admin_or_raise("curated_restore_sidecar")
    except ValueError:
        return json.dumps({"error": "forbidden"})
    reason = (reason or "").strip()
    if not reason:
        return json.dumps({"error": "missing_field", "param": "reason"})
    if len(reason) > RESTORE_REASON_MAX:
        return json.dumps({"error": "too_long", "param": "reason", "max": RESTORE_REASON_MAX})
    pid = await _resolve_patient_id(patient_slug, ctx)
    try:
        doc_id = int(document_id)
    except (TypeError, ValueError):
        return json.dumps({"error": "not_found"})
    out = await restore_sidecar_for(
        _get_db(ctx), pid, doc_id, str(backup_id or ""), dry_run=bool(dry_run),
        caller_hash=caller_email_hash(_caller_email()),
    )  # fmt: skip
    return json.dumps(out, ensure_ascii=False, default=str)


# ── promote kept candidates of Tesseract-era sidecars (#831) ────────────


async def _audit_promote(db, pid: str, out: dict, *, caller_hash: str | None) -> None:
    """One activity_log row per REAL promotion call (#831): ids, result counts
    and reason-code counts, the caller as a keyed hash; never a value."""
    from collections import Counter

    from oncofiles.models import ActivityLogEntry

    docs = out.get("documents") or []
    try:
        await db.insert_activity_log(
            ActivityLogEntry(
                patient_id=pid,
                session_id="curated-promote",
                agent_id="mcp",
                tool_name="curated_promote_candidates",
                input_summary=json.dumps(
                    {
                        "caller_email_hash": caller_hash,
                        "document_ids": [d.get("document_id") for d in docs],
                        "dry_run": False,
                        "profile": out.get("profile"),
                        "pre_store": out.get("pre_store"),
                    }
                ),
                output_summary=json.dumps(
                    {
                        "results": out.get("results"),
                        "promoted": [
                            d.get("document_id") for d in docs if d.get("result") == "promoted"
                        ],
                        "baseline_untrusted": dict(
                            sorted(
                                Counter(
                                    r for d in docs for r in d.get("baseline_untrusted") or []
                                ).items()
                            )
                        ),
                        "review_reasons": dict(
                            sorted(
                                Counter(
                                    r for d in docs for r in d.get("review_reasons") or []
                                ).items()
                            )
                        ),
                        "index": (out.get("index") or {}).get("status"),
                    }
                ),  # fmt: skip
                status="error" if out.get("error") else "ok",
                error_message=out.get("error"),
                tags=json.dumps(["curated", "promote", "real", "pre-store"]),
            )
        )
    except Exception:
        logger.exception("could not write the activity_log row for a candidate promotion")


async def promote_candidates_for(
    db,
    pid: str,
    document_ids: list[int] | None = None,
    *,
    dry_run: bool = True,
    caller_hash: str | None = None,
) -> dict:
    """Promote kept re-OCR candidates of Tesseract-era sidecars (#831). The
    caller has resolved ``pid`` and checked admin scope.

    Same safety bar as ``restore_sidecar_for``: refuses while a run, job,
    index or restore is active for the patient, holds ``patient_lock(pid)``
    for the whole call, counts in ``run_active()`` (the ``_restoring`` slot),
    a real call first makes the verified pre-store copy, writes only inside
    ``contract_writes()`` through ``drive_ops`` and re-indexes the promoted
    documents. The model is never called; originals are never read."""
    from collections import Counter

    from oncofiles import config
    from oncofiles.cloud_guard import local_only
    from oncofiles.curated import reocr
    from oncofiles.curated.facts_rules import Vocabulary
    from oncofiles.server import _create_patient_clients

    if not config.REOCR_TESSERACT_PROFILE:
        return {"error": "tesseract_profile_disabled"}
    ids = list(dict.fromkeys(document_ids or []))
    if len(ids) > reocr.PROMOTE_MAX_DOCS:
        return {"error": "too_many", "param": "document_ids",
                "max": reocr.PROMOTE_MAX_DOCS, "got": len(ids)}  # fmt: skip
    if (
        _busy(pid)
        or patient_lock(pid).locked()
        or (_restoring.get(pid) or {}).get("state") == "running"
    ):
        return {"error": "busy"}
    # the slot is reserved before any await: two calls can never both start
    _restoring[pid] = job = {
        "kind": "promote", "state": "running", "dry_run": dry_run,
        "started_at": datetime.now(UTC).isoformat(),
    }  # fmt: skip
    out: dict = {"dry_run": dry_run, "profile": reocr.TESSERACT_PROFILE}
    try:
        rows = {
            r["id"]: r for r in await db.curated_reocr_candidates(patient_id=pid)
        }  # SQL-scoped to the patient: a foreign id is simply not found
        docs, missing = [], []
        for doc_id in ids or rows:
            row = rows.get(doc_id)
            sidecar_id = (
                ((row or {}).get("structured_metadata") or {}).get("curated", {}).get("sidecar_id")
            )
            if row is None or not sidecar_id:
                if ids:
                    missing.append({"document_id": doc_id, "result": "refused",
                                    "error": "not_found"})  # fmt: skip
                continue
            docs.append({"document_id": doc_id, "filename": row["filename"],
                         "sidecar_id": sidecar_id})  # fmt: skip
        if not dry_run:
            from oncofiles.pre_store import PreStoreError, make_copy

            try:
                job["pre_store"] = out["pre_store"] = await asyncio.to_thread(
                    make_copy, db, "restore"
                )
            except Exception as exc:
                reason = str(exc) if isinstance(exc, PreStoreError) else type(exc).__name__
                logger.error("pre-store copy failed for %s (%s): promotion refused",
                             pid[:8], reason)  # fmt: skip
                out.update(error="pre_store_failed", error_type=type(exc).__name__)
                return out
        async with patient_lock(pid):
            clients = await _create_patient_clients(db, pid)
            if not clients or clients[0] is None:
                out["error"] = "drive_not_connected"
                return out
            gdrive, folder_id = clients[0], clients[3]
            vocab = Vocabulary.from_rows(await db.fact_code_vocabulary())
            docs = await _with_trusted_codes(db, pid, docs)  # under the lock: no index now

            def _blocking():
                own = gdrive.dedicated_copy()
                try:
                    with local_only("curated candidate promotion"):
                        from oncofiles.curated.drive_ops import DriveOps

                        kwargs = dict(dry_run=dry_run, now=datetime.now(UTC),
                                      explicit=bool(ids), stop=_stopping.is_set)  # fmt: skip
                        if dry_run:
                            return reocr.promote_candidates(DriveOps(own), folder_id, docs,
                                                            vocab, **kwargs)  # fmt: skip
                        with own.contract_writes():
                            return reocr.promote_candidates(DriveOps(own), folder_id, docs,
                                                            vocab, **kwargs)  # fmt: skip
                finally:
                    own.close()

            try:
                out.update(await asyncio.to_thread(_blocking))
            except Exception as exc:
                logger.exception("curated candidate promotion failed for %s", pid[:8])
                out.update(error="internal", error_type=type(exc).__name__)
            out["documents"] = [*missing, *(out.get("documents") or [])]
            out["results"] = dict(Counter(str(d.get("result")) for d in out["documents"]))
            promoted = {d["document_id"] for d in out["documents"] if d.get("result") == "promoted"}
            logger.info(
                "curated promote: patient=%s dry_run=%s documents=%d results=%s",
                pid[:8], dry_run, len(out["documents"]), out["results"],
            )  # fmt: skip
            if promoted:
                out["index"] = await _index_patient_lock_held(db, pid, force_ids=promoted)
    finally:
        job.update(state="failed" if out.get("error") else "done", results=out.get("results"),
                   finished_at=datetime.now(UTC).isoformat())  # fmt: skip
        if not dry_run and out.get("documents"):
            await _audit_promote(db, pid, out, caller_hash=caller_hash)
    return out


async def curated_promote_candidates(
    ctx: Context,
    patient_slug: str | None = None,
    document_ids: list[int] | None = None,
    dry_run: bool = True,
) -> str:
    """ADMIN: promote kept re-OCR candidates of documents whose current
    sidecar was written by Tesseract (#831).

    For each such document that has a ``_reocr-candidate-…`` file in the
    curated logs folder, the NEWEST candidate is checked again against the
    current sidecar under the ``tesseract_baseline`` rules, without reading
    the scan or calling the model: numbers, lab values and words only the old
    Tesseract text had are listed as ``baseline_untrusted`` and do not block;
    a lost lab value that has a machine-verified, verified or corrected stored
    fact, a lost date, a shrunk text, a near-empty page that has ink on the scan or
    too many uncertain numbers keep the candidate a candidate (``result:
    review`` with ``review_reasons``). A candidate written before the page ink
    was recorded in its header cannot show that a near-empty page is a blank
    back side: it stays a candidate with ``near_empty_unknown_ink``; read such
    a document again with curated_reocr and explicit ``document_ids``.
    Dry run (default) writes nothing and reports the
    decision per document. A real run (dry_run=false) promotes each passing
    candidate exactly like curated_restore_sidecar: the current sidecar is
    copied to the logs folder first, the new text is written with read-back
    verification, then the patient is re-indexed. Candidate files stay in the
    logs folder; nothing is deleted and no original is touched.

    Args:
        document_ids: At most 20 documents; each gets an entry (``refused``
            with a reason code when it has no candidate or its sidecar is not
            Tesseract-era). Omitted: up to 20 documents with a candidate;
            ``remaining`` says how many more there are.

    The report carries ids, counts and reason codes only. Refused while a run
    or job is active for the patient.
    """
    from oncofiles.tools._helpers import _require_admin_or_raise

    try:
        _require_admin_or_raise("curated_promote_candidates")
    except ValueError:
        return json.dumps({"error": "forbidden"})
    pid = await _resolve_patient_id(patient_slug, ctx)
    try:
        ids = [int(i) for i in document_ids] if document_ids else None
    except (TypeError, ValueError):
        return json.dumps({"error": "invalid_value", "param": "document_ids"})
    out = await promote_candidates_for(
        _get_db(ctx), pid, ids, dry_run=bool(dry_run),
        caller_hash=caller_email_hash(_caller_email()),
    )  # fmt: skip
    return json.dumps(out, ensure_ascii=False, default=str)


# ── read the audio of filed videos (#1353 phase 5) ──────────────────────

VIDEO_AUDIO_KIND = "video_audio"
VIDEO_AUDIO_MAX_DOCS = 10  # videos whose audio one call reads
VIDEO_AUDIO_SCAN_MAX = 200  # sidecars one automatic selection checks


async def _video_audio_rows(db, pid: str, document_ids: list[int] | None):
    """(candidates, refused entries). Explicit ids: each one a candidate or a
    refusal (``not_found`` also for another patient's id: the query is
    SQL-scoped); none: every curated video row with a sidecar."""
    from oncofiles.curated import video

    rows = {}
    for r in await db.curated_reocr_candidates(patient_id=pid):
        cur = (r.get("structured_metadata") or {}).get("curated") or {}
        rows[r["id"]] = {
            "document_id": r["id"], "filename": r.get("filename") or "",
            "gdrive_id": r.get("gdrive_id"), "sidecar_id": cur.get("sidecar_id"),
            "video": r.get("category") == video.CATEGORY,
            "explicit": bool(document_ids),
        }  # fmt: skip
    if not document_ids:
        found = [r for r in rows.values() if r["video"] and r["sidecar_id"] and r["gdrive_id"]]
        return found, []
    docs, refused = [], []
    for doc_id in dict.fromkeys(document_ids):
        row = rows.get(doc_id)
        code = (
            "not_found" if row is None
            else "not_a_video" if not row["video"]
            else "no_sidecar" if not (row["sidecar_id"] and row["gdrive_id"])
            else None
        )  # fmt: skip
        if code:
            refused.append({"document_id": doc_id, "result": "refused", "code": code})
        else:
            docs.append(row)
    return docs, refused


def _video_audio_work(own, docs: list[dict], *, dry_run: bool, today, stop) -> dict:
    """The Drive and model work of one call on ``own``: a ``dedicated_copy()``
    that the caller's ``_blocking`` worker made and closes (#579), in that
    worker thread (no DB).

    Per candidate: the sidecar is read and checked (``video_audio.refusal``);
    a dry run stops there (``would_read``, ``audio_transcript`` = the
    sidecar's current value). Once the audio was read, ``audio_transcript``
    is the reading's state (``done``, ``no_speech_audio``, ``no_audio`` or
    ``failed:<code>``, the last never written) and ``audio_transcript_before``
    the sidecar's value before the call. A real run downloads the video
    into an anonymous temp file, reads its audio (``video.transcribe_audio``,
    the frames are never described again) and writes the sidecar once
    (``video_audio.write``: read again first, key-only front matter + the new
    section, read back). A failed reading is never written; a failure that
    holds for every video (``asr.STOP_CODES``) or a Drive error stops the call.
    Codes and counts only."""
    from oncofiles.cloud_guard import local_only
    from oncofiles.curated import asr, llm_lanes, reocr, video, video_audio
    from oncofiles.curated.drive_ops import DownloadTooLargeError, DriveOps

    entries: list[dict] = []
    skipped: Counter = Counter()
    updated: list[int] = []
    picked = remaining = scanned = 0
    stopped = None
    try:
        with local_only("curated video audio"):
            ops = DriveOps(own)
            with contextlib.nullcontext() if dry_run else own.contract_writes():
                for doc in docs:
                    explicit = doc["explicit"]
                    entry = {"document_id": doc["document_id"]}
                    if stopped is not None or stop():
                        stopped = stopped or "stopping"
                        if explicit:
                            entries.append({**entry, "result": "not_tried", "code": stopped})
                        else:
                            skipped["not_tried"] += 1
                        continue
                    if not explicit and scanned >= VIDEO_AUDIO_SCAN_MAX:
                        skipped["not_checked"] += 1
                        continue
                    scanned += 1
                    try:
                        text = reocr.read_sidecar_text(ops, doc["sidecar_id"])
                        code = video_audio.refusal(text, explicit=explicit)
                    except (UnicodeDecodeError, DownloadTooLargeError):
                        text, code = "", "sidecar_unreadable"
                    if code:
                        if explicit:
                            entries.append({**entry, "result": "refused", "code": code})
                        else:
                            skipped[code] += 1
                        continue
                    if picked >= VIDEO_AUDIO_MAX_DOCS:
                        remaining += 1
                        continue
                    picked += 1
                    entry["audio_transcript"] = video_audio.state_of(text)
                    entries.append(entry)
                    if dry_run:
                        entry["result"] = "would_read"
                        continue
                    llm_lanes.yield_to_interactive()
                    with video.temp_file() as fh:
                        try:
                            ops.download_to(doc["gdrive_id"], fh, max_bytes=video.max_bytes())
                        except DownloadTooLargeError:
                            entry.update(result="refused", code="video_too_large")
                            continue
                        info = video.read_container(fh, doc["filename"])
                        if info is None:
                            entry.update(result="refused", code="not_a_container")
                            continue
                        reading = video.transcribe_audio(fh, info)
                    # the entry reports the state this reading produced (what a write
                    # sets, or failed:<code>), never the pre-run sidecar value
                    entry["audio_transcript_before"] = entry["audio_transcript"]
                    entry["audio_transcript"] = entry["state"] = reading.state
                    if (failed := reading.failed_code) is not None:
                        entry.update(result="failed", code=failed)
                        if failed in asr.STOP_CODES:
                            stopped = failed
                        continue
                    try:
                        video_audio.write(
                            ops, doc["sidecar_id"], text, reading,
                            recorded=video.recorded_at(info, today), explicit=explicit,
                        )  # fmt: skip
                    except video_audio.AudioRefusedError as exc:
                        entry.update(result="refused", code=exc.code)
                        continue
                    entry.update(result="updated", segments=len(reading.segments))
                    if reading.truncated:
                        entry["truncated"] = reading.truncated
                    updated.append(doc["document_id"])
    except Exception as exc:  # a Drive error: what is done stays done, the rest is not tried
        logger.warning("curated video audio: stopped (%s)", type(exc).__name__)
        stopped = f"error:{type(exc).__name__}"
    return {"documents": entries, "skipped": dict(sorted(skipped.items())),
            "remaining": remaining, "updated": updated, "stopped": stopped}  # fmt: skip


async def _audit_video_audio(db, pid: str, job: dict, *, caller_hash: str | None) -> None:
    """One activity_log row per REAL call: ids, result and state counts, the
    caller as a keyed hash; never a file name or a spoken word."""
    from oncofiles.models import ActivityLogEntry

    report = job.get("report") or {}
    docs = report.get("documents") or []
    try:
        await db.insert_activity_log(
            ActivityLogEntry(
                patient_id=pid,
                session_id="curated-video-audio",
                agent_id="mcp",
                tool_name="curated_video_audio",
                input_summary=json.dumps(
                    {
                        "caller_email_hash": caller_hash,
                        "document_ids": job.get("document_ids"),
                        "dry_run": False,
                    }  # fmt: skip
                ),
                output_summary=json.dumps(
                    {
                        "results": dict(Counter(str(d.get("result")) for d in docs)),
                        "states": dict(
                            Counter(str(d.get("state")) for d in docs if d.get("state"))
                        ),  # fmt: skip
                        "updated": report.get("updated") or [],
                        "stopped": report.get("stopped"),
                        "index": (report.get("index") or {}).get("status"),
                    }
                ),
                status="error" if job.get("state") == "failed" else "ok",
                error_message=job.get("error"),
                tags=json.dumps(["curated", "video", "audio", "real"]),
            )
        )
    except Exception:
        logger.exception("could not write the activity_log row for a video audio job")


async def _video_audio_job(
    db, pid: str, job: dict, ids: list[int] | None, *, caller_hash: str | None
) -> None:
    """The real run (background): under ``patient_lock``, the worker reads
    and writes, then the updated documents are re-indexed (``force_ids``)."""
    from oncofiles.server import _create_patient_clients

    try:
        async with patient_lock(pid):
            clients = await _create_patient_clients(db, pid)
            if not clients or clients[0] is None:
                raise RuntimeError("Drive not connected")
            docs, refused = await _video_audio_rows(db, pid, ids)
            gdrive = clients[0]

            def _blocking():
                own = gdrive.dedicated_copy()
                try:
                    return _video_audio_work(own, docs, dry_run=False,
                                             today=datetime.now(UTC).date(),
                                             stop=_stopping.is_set)  # fmt: skip
                finally:
                    own.close()

            result = await asyncio.to_thread(_blocking)
            report = {**result, "documents": [*refused, *result["documents"]]}
            if result["updated"]:
                report["index"] = await _index_patient_lock_held(
                    db, pid, force_ids=set(result["updated"])
                )
        job.update(state="done", report=report)
    except Exception as exc:
        logger.warning("curated video audio: job failed (%s)", type(exc).__name__)
        job.update(state="failed", error=type(exc).__name__)
    finally:
        job["finished_at"] = datetime.now(UTC).isoformat()
        report = job.get("report") or {}
        # codes and counts only: nothing derived from the patient, a file or speech
        logger.info(
            "curated video audio: state=%s updated=%d stopped=%s",
            "done" if job.get("state") == "done" else "failed",
            len(report.get("updated") or []),
            "yes" if report.get("stopped") else "no",
        )  # fmt: skip
        await _audit_video_audio(db, pid, job, caller_hash=caller_hash)


async def video_audio_for(
    db, pid: str, document_ids: list[int] | None = None, *, dry_run: bool = True,
    caller_hash: str | None = None,
) -> dict:  # fmt: skip
    """``curated_video_audio`` for a resolved patient (the caller checked the
    admin scope). Refused while a run, job, index, restore or the patient
    lock is active. A dry run reads only sidecars and answers at once; a real
    run (refused while speech-to-text is off) is a background job of kind
    ``video_audio`` (``curated_reocr_status``), counted in ``run_active()``."""
    from oncofiles.curated import asr
    from oncofiles.server import _create_patient_clients

    ids = list(dict.fromkeys(document_ids or [])) or None
    if ids and len(ids) > VIDEO_AUDIO_MAX_DOCS:
        return {"error": "too_many", "param": "document_ids",
                "max": VIDEO_AUDIO_MAX_DOCS, "got": len(ids)}  # fmt: skip
    if (
        _busy(pid)
        or patient_lock(pid).locked()
        or (_restoring.get(pid) or {}).get("state") == "running"
    ):
        return {"error": "busy"}
    if not dry_run:
        if asr.alias() is None:
            return {"error": "asr_unavailable", "asr": asr.state()}
        # the slot is reserved before any await: two calls can never both start
        _reocr_jobs[pid] = job = {
            "kind": VIDEO_AUDIO_KIND, "state": "running", "dry_run": False,
            "document_ids": ids, "started_at": datetime.now(UTC).isoformat(),
        }  # fmt: skip
        job["task"] = asyncio.create_task(
            _video_audio_job(db, pid, job, ids, caller_hash=caller_hash)
        )
        return {**_public_job(pid), "asr": asr.state()}
    out: dict = {"dry_run": True, "asr": asr.state()}
    clients = await _create_patient_clients(db, pid)
    if not clients or clients[0] is None:
        return {**out, "error": "drive_not_connected"}
    docs, refused = await _video_audio_rows(db, pid, ids)
    gdrive = clients[0]

    def _blocking():
        own = gdrive.dedicated_copy()
        try:
            return _video_audio_work(own, docs, dry_run=True, today=datetime.now(UTC).date(),
                                     stop=_stopping.is_set)  # fmt: skip
        finally:
            own.close()

    result = await asyncio.to_thread(_blocking)
    out.update(result)
    out["documents"] = [*refused, *result["documents"]]
    out.pop("updated", None)
    return out


async def curated_video_audio(
    ctx: Context,
    patient_slug: str,
    document_ids: list[int] | None = None,
    dry_run: bool = True,
) -> str:
    """ADMIN: read the audio of filed curated videos with the LOCAL
    speech-to-text model (#1353), for videos filed while it was off.

    Candidates: filed videos whose sidecar says ``audio_transcript:
    asr_unavailable`` (listed ``document_ids`` may also be a
    ``failed:<code>``). Dry run (default): reads only the sidecars and lists
    what would be read (``would_read``) plus skipped counts by reason code,
    and ``asr`` = off | unchecked | ready. A real run (dry_run=false, refused
    while speech-to-text is off) starts a background job (status:
    curated_reocr_status with kind ``video_audio``): each video is downloaded
    into an anonymous temp file, its audio read by the local model (the
    frames are never described again), and ONLY its sidecar rewritten: the
    audio keys, ``recorded_at`` when missing, the "Audio" summary line and an
    ``## Audio transcript`` section (every spoken word unverified); the
    original is never touched, nothing is deleted. A failed reading writes
    nothing. Then the updated documents are re-indexed.

    Args:
        patient_slug: the patient (required).
        document_ids: at most 10 filed videos; omitted = up to 10 candidates
            (``remaining`` says how many more there are).
        dry_run: true (default) = report only.

    Refused while a run or job is active for the patient. Codes and counts only.
    """
    from oncofiles.tools._helpers import _require_admin_or_raise

    try:
        _require_admin_or_raise("curated_video_audio")
    except ValueError:
        return json.dumps({"error": "forbidden"})
    if not (patient_slug or "").strip():
        return json.dumps({"error": "patient_slug_required"})
    pid = await _resolve_patient_id(patient_slug, ctx)
    try:
        ids = [int(i) for i in document_ids] if document_ids else None
    except (TypeError, ValueError):
        return json.dumps({"error": "invalid_value", "param": "document_ids"})
    out = await video_audio_for(
        _get_db(ctx), pid, ids, dry_run=bool(dry_run),
        caller_hash=caller_email_hash(_caller_email()),
    )  # fmt: skip
    return json.dumps(out, ensure_ascii=False, default=str)


async def curated_index(
    ctx: Context, patient_slug: str | None = None, document_ids: list[int] | None = None
) -> str:
    """Refresh the searchable copy of a patient's curated Drive folder (#603).

    Reads the curated folder (filed documents and their sidecars) and updates
    what search_documents, view_document and the other read tools see. Drive
    is only read; nothing is uploaded or sent to a cloud model. Runs after
    every curated run anyway — call it only to force a refresh.

    Args:
        document_ids: Re-parse these documents even though their sidecar did
            not change (e.g. after a parser fix). Machine facts are replaced;
            verified/corrected facts are never touched. Ids of another
            patient are ignored.
    """
    pid = await _resolve_patient_id(patient_slug, ctx)
    force = {int(i) for i in document_ids} if document_ids else None
    out = await index_patient(_get_db(ctx), pid, force_ids=force)
    return json.dumps(out, ensure_ascii=False, default=str)


async def curated_folder_status(ctx: Context, patient_slug: str | None = None) -> str:
    """Status and report of the latest curated-folder run for a patient (#562).

    The numbers inside ``run`` (files waiting, filed, held for review) are a
    snapshot taken when that run ended: ``as_of`` is that time (UTC), and the
    numbers are as of that time. ``live``, when present, is newer: the number
    of inbox files the next automatic run would process (``pending_inbox_count``)
    as seen by the server's last folder probe at ``live.as_of`` (UTC). It is
    absent until the server has probed the folder since its last restart.
    ``fact_review_journal``, when present, counts this patient's fact reviews
    (verify / unverify / correct) by their state in the Drive sidecar journal:
    ``pending`` (not written yet), ``written``, ``failed`` (#1073).

    Args:
        patient_slug: Optional patient slug; defaults to the connection's
            patient.
    """
    pid = await _resolve_patient_id(patient_slug, ctx)
    return json.dumps(await run_status(_get_db(ctx), pid), ensure_ascii=False, default=str)


def register(mcp):
    mcp.tool()(curated_folder_run)
    # reads the last run row and the in-memory probe: writes nothing (#1256)
    mcp.tool(annotations={"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False})(
        curated_folder_status
    )
    mcp.tool()(curated_index)
    mcp.tool()(curated_reocr)
    mcp.tool()(curated_reocr_status)
    mcp.tool()(curated_reread_verify)
    # writes nothing (#883): read-only for the client; admin-only in the tool
    mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": False})(curated_reocr_compare)
    mcp.tool()(curated_llm_extract_preview)
    mcp.tool()(curated_clinical_extract_preview)
    mcp.tool()(curated_clinical_extract)
    # user-invoked rollback (soft delete only, #734); never scheduled
    mcp.tool(annotations=_RETRACT_ANNOTATIONS)(curated_clinical_retract)
    mcp.tool(annotations=_RETRACT_ANNOTATIONS)(curated_clinical_undo_replace)
    # LLM lab facts (#714): writes OFF unless LLM_LAB_WRITE_ENABLED=true
    mcp.tool()(curated_lab_extract)
    mcp.tool(annotations=_RETRACT_ANNOTATIONS)(curated_lab_retract)
    mcp.tool()(curated_extraction_scorecard)
    # dry run (#926): re-classifies stored sidecar texts; only its summary row
    mcp.tool()(curated_classify_scorecard)
    mcp.tool()(curated_chat_scorecard)
    # reads stored scorecard rows (#773): writes nothing; admin-only in the tool
    mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": False})(curated_scorecard_report)
    # admin, user-invoked (#806): replaces a sidecar's text, its current text
    # is backed up first; never scheduled
    mcp.tool(annotations=_RETRACT_ANNOTATIONS)(curated_restore_sidecar)
    # admin, user-invoked (#831): promotes kept candidates of Tesseract-era
    # sidecars through the restore path; dry run by default, never scheduled
    mcp.tool(annotations=_RETRACT_ANNOTATIONS)(curated_promote_candidates)
    # admin, user-invoked (#1353): local speech-to-text of filed videos;
    # rewrites only their sidecars, dry run by default, never scheduled
    mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": False,
                          "openWorldHint": False})(curated_video_audio)  # fmt: skip
    # admin, user-invoked (#1052): journals existing fact reviews into the
    # sidecars; dry run by default, never scheduled
    mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": False,
                          "openWorldHint": False})(curated_fact_review_backfill)  # fmt: skip
    # admin, user-invoked (#1137): requeues automatic extraction stages (state
    # change only, never a delete); dry run by default, never scheduled
    mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": False,
                          "openWorldHint": False})(auto_extract_requeue)  # fmt: skip

"""Administrative events printed in documents (#1674): the operator jobs.

``curated_admin_extract_preview`` reads explicit curated documents with the
LOCAL model (``curated.llm_extract_admin``) and reports counts and codes only:
how many events per kind and action, which dates were printed, what the
verifier dropped and how each event relates to the ones already in the record.
Never a date, a name or a quote. It writes NOTHING.

``curated_admin_extract`` (dry run by default) keeps the same events as
SUGGESTIONS (``admin_suggestions``): they wait on the dashboard card and only a
person's confirmation puts one into the record. A real run needs a known birth
date and the sealing key, makes a pre-store copy first, holds the patient lock,
keeps nothing of a document with a page not assessed and leaves one
``activity_log`` row (ids, counts, keyed caller hash).

The bar is the one of ``tools.exercise_extract``: admin-only operator tool,
``patient_slug`` required, at most ``ADMIN_MAX_DOCS`` ids, one background job
in the patient's slot (kind ``admin_preview``, in ``_NO_WRITE_KINDS``), the
whole job local-only, page text only through ``tools.curated._doc_work``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections import Counter
from datetime import UTC, datetime

from fastmcp import Context

from oncofiles.secrets_keys import caller_email_hash
from oncofiles.tools import curated as cur
from oncofiles.tools._helpers import _caller_email, _get_db, _resolve_patient_id

logger = logging.getLogger(__name__)

ADMIN_MAX_DOCS = 10
KIND_PREVIEW = "admin_preview"
KIND_WRITE = "admin_extract"
_ANNOTATIONS = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
_WRITE_ANNOTATIONS = {**_ANNOTATIONS, "readOnlyHint": False, "idempotentHint": True}
_ENTRY_KEYS = (
    "pages", "pages_not_assessed", "error_kinds", "candidates", "kept", "dropped", "seconds",
    "bad_answers_masked", "dropped_quotes_masked",
)  # fmt: skip


async def _admin_work(db, pid: str, d: dict, births, *, cfg) -> cur._DocWork:
    """One document: its text through the one chokepoint (event loop, DB) and
    the model work for a worker thread (local-only, no DB)."""
    from oncofiles.curated import llm_extract_admin as lx

    def make(pages, meta, day):
        def _blocking():
            from oncofiles.cloud_guard import local_only

            with local_only("curated admin extraction"):
                return lx.extract_document(
                    pages, birth_dates=births, stop=cur._stopping.is_set, cfg=cfg
                )

        return _blocking

    return await cur._doc_work(db, pid, d, make)


def _entry(w: cur._DocWork, stored: list[dict]) -> dict:
    from oncofiles.curated import llm_extract_admin as lx

    if w.final is not None:
        return w.final
    if w.stopped:
        return cur._stopping_entry(w.d)
    if w.error is not None or w.out is None:
        return {**w.entry, "result": "failed", "error": "internal",
                "kind": w.error or "no_result"}  # fmt: skip
    items = w.out["items"]
    return {
        **w.entry,
        **{k: w.out[k] for k in _ENTRY_KEYS},
        "result": "previewed",
        "events": dict(Counter(f"{i['kind']}:{i['action']}" for i in items)),
        "dates": dict(Counter(f for i in items for f in lx.DATE_FIELDS if i[f])),
        "with_issuer": sum(1 for i in items if i["issued_by"]),
        "against_record": dict(Counter(lx.compare(i, stored) for i in items)),
    }


def _totals(report: list[dict]) -> dict:
    out: dict = {"documents": len(report)}
    for key in ("events", "dates", "against_record", "dropped", "suggestions"):
        total: Counter = Counter()
        for r in report:
            total.update(r.get(key) or {})
        out[key] = dict(sorted(total.items()))
    out["candidates"] = sum(int(r.get("candidates") or 0) for r in report)
    out["kept"] = sum(int(r.get("kept") or 0) for r in report)
    out["pages_not_assessed"] = sum(len(r.get("pages_not_assessed") or []) for r in report)
    return out


async def _keep(db, pid: str, w: cur._DocWork, entry: dict, extracted_by: str) -> None:
    from oncofiles import admin_suggestions

    if w.out is None or entry.get("result") != "previewed":
        return
    if w.out["pages_not_assessed"]:
        entry.update(result="skipped", reason="page_not_assessed")
        return
    entry["suggestions"] = await admin_suggestions.suggest(
        db, patient_id=pid, document_id=w.d["id"], items=w.out["items"], extracted_by=extracted_by
    )
    entry["result"] = "stored"


async def _admin_job(
    db, pid: str, docs: list[dict], skipped: list[dict], *, write: bool = False
) -> None:
    from oncofiles.curated import llm, llm_extract_call, verifier
    from oncofiles.curated.llm_extract_admin import EXTRACTOR_VERSION

    started = time.monotonic()
    job = cur._reocr_jobs[pid]
    report: list[dict] = list(skipped)
    try:
        async with cur.patient_lock(pid) if write else contextlib.nullcontext():
            cfg = llm_extract_call.settings()
            births = await cur._all_birth_dates(db, pid)
            if write:
                verifier.require_dob_for_write(births)
            stored = await db.admin_event_rows(patient_id=pid)
            extracted_by = f"{EXTRACTOR_VERSION}/{llm.model_for('extract_admin')}"
            works = [await _admin_work(db, pid, d, births, cfg=cfg) for d in docs]
            tasks = cur._start_extractions(works, parallel=1, hold_until_consumed=write)
            try:
                for w in works:
                    await cur._wait_done(w)
                    entry = _entry(w, stored)
                    if write:
                        await _keep(db, pid, w, entry, extracted_by)
                    report.append(entry)
                    w.consumed.set()
            finally:
                for w in works:
                    w.consumed.set()
                for t in tasks:
                    t.cancel()
        job.update(state="done", report={
            "dry_run": not write, "extractor": EXTRACTOR_VERSION,
            "model": llm.model_for("extract_admin"), "settings": cfg.report(),
            "dob_known": bool(births), "stored_events": len(stored),
            "timing": cur._timing(started, report, 1),
            "totals": _totals(report), "documents": report,
        })  # fmt: skip
    except Exception as exc:
        logger.exception("admin extraction failed")
        job.update(state="failed", error=type(exc).__name__, report={"documents": report})
    finally:
        job["finished_at"] = datetime.now(UTC).isoformat()
        if write:
            await _audit(db, pid, job)


async def _audit(db, pid: str, job: dict) -> None:
    """One activity_log row per REAL run: ids and counts, never a date or a quote."""
    from oncofiles.models import ActivityLogEntry

    totals = (job.get("report") or {}).get("totals") or {}
    given = {k: job.get(k) for k in ("caller_email_hash", "pre_store", "started_at")}
    given["document_ids"] = [d["document_id"] for d in job["documents"]]
    try:
        await db.insert_activity_log(ActivityLogEntry(
            patient_id=pid, session_id="curated-admin", agent_id=str(job["actor"]),
            tool_name="curated_admin_extract", input_summary=json.dumps(given),
            output_summary=json.dumps({"state": job["state"],
                                       "suggestions": totals.get("suggestions") or {}}),
            status="ok" if job["state"] == "done" else "error", error_message=job.get("error"),
            tags=json.dumps(["curated", "admin", "real", "pre-store"]),
        ))  # fmt: skip
    except Exception:
        logger.exception("could not write the activity_log row of an admin extraction")


async def _before_write(db, pid: str, job: dict) -> dict | None:
    """What a real run needs first; a reason code = refused, nothing written."""
    from oncofiles import secrets_keys
    from oncofiles.pre_store import PreStoreError, make_copy

    if not await cur._all_birth_dates(db, pid):
        return {"error": "no_birth_date"}
    try:
        secrets_keys.admin_event_key()
    except Exception:  # noqa: BLE001 - no key: the words could not be sealed
        return {"error": "storage_key_missing"}
    try:
        job["pre_store"] = await asyncio.to_thread(make_copy, db, "admin")
    except Exception as exc:  # noqa: BLE001
        reason = str(exc) if isinstance(exc, PreStoreError) else type(exc).__name__
        logger.error("admin extraction: pre-store copy failed (%s): refused", reason)
        return {"error": "pre_store_failed"}
    return None


async def _start(ctx: Context, document_ids, patient_slug, *, write: bool) -> str:
    from oncofiles import llm_usage
    from oncofiles.cloud_guard import local_only
    from oncofiles.curated import llm
    from oncofiles.tools._helpers import _require_admin_or_raise

    try:
        _require_admin_or_raise("curated_admin_extract")
    except ValueError:
        return json.dumps({"error": "forbidden"})
    if not llm.configured():
        return json.dumps({"error": "local_model_not_configured"})
    if not (patient_slug or "").strip():
        return json.dumps({"error": "patient_slug_required"})
    pid = await _resolve_patient_id(patient_slug, ctx)
    db = _get_db(ctx)
    try:
        ids = list(dict.fromkeys(int(i) for i in (document_ids or [])))
    except (TypeError, ValueError):
        return json.dumps({"error": "invalid_value"})
    if not ids:
        return json.dumps({"error": "missing_field"})
    if len(ids) > ADMIN_MAX_DOCS:
        return json.dumps({"error": "too_many"})
    rows = {r["id"]: r for r in await db.curated_reocr_candidates(patient_id=pid)}
    docs = [rows[i] for i in ids if i in rows]
    # a foreign and an unknown id look the same
    skipped = [{"document_id": i, "result": "skipped", "reason": "not_found"}
               for i in ids if i not in rows]  # fmt: skip
    if not docs:
        return json.dumps({"status": "nothing to do", "documents": skipped})
    if (cur._reocr_jobs.get(pid, {}).get("state") == "running"
            or cur._runs.get(pid, {}).get("state") == "running"
            or (write and cur.patient_lock(pid).locked())):  # fmt: skip
        return json.dumps({"error": "busy"})
    previous = cur._reocr_jobs.get(pid)
    cur._reocr_jobs[pid] = job = {
        "state": "running", "kind": KIND_WRITE if write else KIND_PREVIEW, "dry_run": not write,
        "started_at": datetime.now(UTC).isoformat(), "actor": "mcp",
        "caller_email_hash": caller_email_hash(_caller_email()),
        "documents": [{"document_id": d["id"], "category": d.get("category")} for d in docs],
    }  # fmt: skip
    ready = False
    try:
        if write and (refusal := await _before_write(db, pid, job)):
            return json.dumps(refusal)
        ready = True
    finally:  # refused, failed or cancelled: the slot is free again
        if not ready and previous is not None:
            cur._reocr_jobs[pid] = previous
        elif not ready:
            cur._reocr_jobs.pop(pid, None)
    # the task copies this context: the WHOLE job is local-only
    with local_only("curated admin extraction"), llm_usage.patient_scope(pid):
        job["task"] = asyncio.create_task(_admin_job(db, pid, docs, skipped, write=write))
    return json.dumps({k: v for k, v in job.items() if k != "task"}, ensure_ascii=False)


async def curated_admin_extract_preview(
    ctx: Context, document_ids: list[int], patient_slug: str | None = None
) -> str:
    """DRY RUN (admin): which administrative events (sick leave, benefit
    decision, disability assessment, insurance) the LOCAL model reads from
    documents (#1674), checked by a generic verifier. Writes NOTHING.

    Per document counts and codes only: events per kind and action, which dates
    were printed, what was dropped and why, and how each event relates to the
    saved ones (``against_record``: matches, adds_date, differs, new); never a
    date, a name or a quote. Explicit ``document_ids`` (max 10),
    ``patient_slug`` required. Runs in the background; poll
    curated_reocr_status (kind ``admin_preview``).
    """
    return await _start(ctx, document_ids, patient_slug, write=False)


async def curated_admin_extract(
    ctx: Context, document_ids: list[int], patient_slug: str | None = None, dry_run: bool = True
) -> str:
    """Read administrative events (sick leave, benefit decision, disability
    assessment, insurance) from documents with the LOCAL model and offer them
    for confirmation (admin, #1674).

    dry_run=true (default) is the preview and writes nothing. dry_run=false
    keeps each event as a SUGGESTION on the dashboard card, one per event with
    every document that prints it; the record itself changes only when the
    person confirms it there. An event the record holds, or one decided before,
    is not suggested again. Makes a verified safety copy of the database first
    (no copy, no write). Explicit ``document_ids`` (max 10), ``patient_slug``
    required. Runs in the background; poll curated_reocr_status (kind
    ``admin_extract``). Counts and codes only.
    """
    return await _start(ctx, document_ids, patient_slug, write=not dry_run)


def register(mcp):
    mcp.tool(annotations=_ANNOTATIONS)(curated_admin_extract_preview)
    mcp.tool(annotations=_WRITE_ANNOTATIONS)(curated_admin_extract)

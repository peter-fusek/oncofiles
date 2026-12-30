"""Dry run: administrative events printed in documents (#1674 step 4).

``curated_admin_extract_preview`` reads explicit curated documents with the
LOCAL model (``curated.llm_extract_admin``) and reports counts and codes only:
how many events per kind and action, which dates were printed, what the
verifier dropped and how each event relates to the ones already in the record.
Never a date, a name or a quote. It writes NOTHING and there is no write
variant; that needs the maintainer's decision after this dry run.

The bar is the one of ``tools.exercise_extract``: admin-only operator tool,
``patient_slug`` required, at most ``ADMIN_MAX_DOCS`` ids, one background job
in the patient's slot (kind ``admin_preview``, in ``_NO_WRITE_KINDS``), the
whole job local-only, page text only through ``tools.curated._doc_work``.
"""

from __future__ import annotations

import asyncio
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
_ANNOTATIONS = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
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
    for key in ("events", "dates", "against_record", "dropped"):
        total: Counter = Counter()
        for r in report:
            total.update(r.get(key) or {})
        out[key] = dict(sorted(total.items()))
    out["candidates"] = sum(int(r.get("candidates") or 0) for r in report)
    out["kept"] = sum(int(r.get("kept") or 0) for r in report)
    out["pages_not_assessed"] = sum(len(r.get("pages_not_assessed") or []) for r in report)
    return out


async def _admin_job(db, pid: str, docs: list[dict], skipped: list[dict]) -> None:
    from oncofiles.curated import llm, llm_extract_call
    from oncofiles.curated.llm_extract_admin import EXTRACTOR_VERSION

    started = time.monotonic()
    job = cur._reocr_jobs[pid]
    report: list[dict] = list(skipped)
    try:
        cfg = llm_extract_call.settings()
        births = await cur._all_birth_dates(db, pid)
        stored = await db.admin_event_rows(patient_id=pid)
        works = [await _admin_work(db, pid, d, births, cfg=cfg) for d in docs]
        tasks = cur._start_extractions(works, parallel=1, hold_until_consumed=False)
        try:
            for w in works:
                await cur._wait_done(w)
                report.append(_entry(w, stored))
                w.consumed.set()
        finally:
            for w in works:
                w.consumed.set()
            for t in tasks:
                t.cancel()
        job.update(state="done", report={
            "dry_run": True, "extractor": EXTRACTOR_VERSION,
            "model": llm.model_for("extract_admin"), "settings": cfg.report(),
            "dob_known": bool(births), "stored_events": len(stored),
            "timing": cur._timing(started, report, 1),
            "totals": _totals(report), "documents": report,
        })  # fmt: skip
    except Exception as exc:
        logger.exception("admin extraction preview failed")
        job.update(state="failed", error=type(exc).__name__, report={"documents": report})
    finally:
        job["finished_at"] = datetime.now(UTC).isoformat()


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
    from oncofiles import llm_usage
    from oncofiles.cloud_guard import local_only
    from oncofiles.curated import llm
    from oncofiles.tools._helpers import _require_admin_or_raise

    try:
        _require_admin_or_raise("curated_admin_extract_preview")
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
            or cur._runs.get(pid, {}).get("state") == "running"):  # fmt: skip
        return json.dumps({"error": "busy"})
    cur._reocr_jobs[pid] = job = {
        "state": "running", "kind": KIND_PREVIEW, "dry_run": True,
        "started_at": datetime.now(UTC).isoformat(), "actor": "mcp",
        "caller_email_hash": caller_email_hash(_caller_email()),
        "documents": [{"document_id": d["id"], "category": d.get("category")} for d in docs],
    }  # fmt: skip
    # the task copies this context: the WHOLE job is local-only
    with local_only("curated admin extraction"), llm_usage.patient_scope(pid):
        job["task"] = asyncio.create_task(_admin_job(db, pid, docs, skipped))
    return json.dumps({k: v for k, v in job.items() if k != "task"}, ensure_ascii=False)


def register(mcp):
    mcp.tool(annotations=_ANNOTATIONS)(curated_admin_extract_preview)

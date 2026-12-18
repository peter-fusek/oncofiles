"""Exercise programs from visit transcripts: the operator jobs (#1353 phase 2).

``curated_exercise_extract_preview`` (dry run) and ``curated_exercise_extract``
(dry run by default) read curated ``transcript`` documents with the LOCAL
model (``curated.llm_extract_exercise``), verify every item
(``curated.verifier_exercise``) and, on a real write, store them through the
phase 1 store (``db.insert_exercise_prescription``, ``link_exercise_source``)
as ``unverified`` / ``spoken_transcript`` rows with ``extracted_by =
llm-exercise-v3/<model>``.

The same bar as the clinical extractor (``tools.curated._start_clinical``):

* admin-only operator tools (``tool_surface.OPERATOR_TOOLS``), ``patient_slug``
  required, at most ``EXERCISE_MAX_DOCS`` explicit ids, off-switch
  ``LLM_EXERCISE_EXTRACT_DISABLED``;
* a background job in the patient's job slot (``tools.curated._reocr_jobs``,
  kinds ``exercise_preview`` / ``exercise_extract``; status through
  ``curated_reocr_status``), refused while a curated run, another job or (for a
  write) the patient lock is busy; the preview kind is in ``_NO_WRITE_KINDS``;
* the WHOLE job runs inside ``cloud_guard.local_only``; page text comes only
  through ``tools.curated._doc_work`` → ``llm_input.load_for_llm``; DB calls
  stay on the event loop, model calls in worker threads;
* a write needs a known birth date (``verifier.require_dob_for_write``), makes
  a verified pre-store copy first (kind ``exercise``; no copy, no write), holds
  the patient lock and leaves one ``activity_log`` row (ids, counts, keyed
  caller hash; never a value or a quote);
* only ``transcript`` documents are read; any other category is skipped
  (``not_a_transcript``); a document with a page not assessed stores nothing.

Dry-run A/B overrides (``thinking``, ``reasoning_marker``, ``timeout_s``,
``model``): validated by ``llm_extract_call.validate_overrides``, refused on a
real write (``refuse_overrides_on_write``), a ``model`` must be in the LiteLLM
model list (``llm.model_refusal``, fail closed), and the effective values are
echoed in the report ``settings`` (+ ``overrides``: only what the job set).

Re-running a document: with ``replace=false`` a document that already has
live ``llm-exercise*`` rows this extractor may replace is skipped
(``already_extracted``); with ``replace=true`` the new rows are inserted
first, then the old unprotected rows (``machine`` / ``unverified``) of this
extractor are soft-deleted. Verified or corrected rows are never touched,
and a new item naming the same exercise as one of them is not stored
(``kept_verified``). A store failure midway soft-deletes this run's new rows
again and keeps the old ones. Nothing is ever hard-deleted (#734).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from datetime import UTC, datetime

from fastmcp import Context

from oncofiles.secrets_keys import caller_email_hash
from oncofiles.tools import curated as cur
from oncofiles.tools._helpers import _caller_email, _get_db, _resolve_patient_id

logger = logging.getLogger(__name__)

EXERCISE_MAX_DOCS = 10
KIND_PREVIEW = "exercise_preview"
KIND_WRITE = "exercise_extract"
NOT_A_TRANSCRIPT = "not_a_transcript"
ALREADY_EXTRACTED = "already_extracted"
REPLACEABLE = ("machine", "unverified")
PROTECTED = ("verified", "corrected")
_ANNOTATIONS = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}
_PREVIEW_ANNOTATIONS = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
_ENTRY_KEYS = (
    "method", "pages", "pages_used", "pages_not_assessed", "pages_truncated", "page_errors",
    "error_kinds", "answer_sources", "page_diagnostics", "warnings", "candidates", "kept",
    "dropped", "seconds",
)  # fmt: skip


def _ours(row: dict) -> bool:
    from oncofiles.curated.llm_extract_exercise import EXTRACTOR_FAMILY

    return str(row.get("extracted_by") or "").startswith(EXTRACTOR_FAMILY)


def _key(row: dict) -> str:
    """What makes two rows the same exercise: its code, else its folded name."""
    from oncofiles import exercises

    return row.get("exercise_code") or exercises.fold(
        row.get("name_as_spoken") or (row.get("metadata") or {}).get("exercise_name_proposed")
    )


def _prescription(item: dict, *, document_id: int, day: str | None, extracted_by: str) -> dict:
    """The store item of one verified extraction item (store keys only)."""
    metadata = {
        k: item[k] for k in ("dose_as_spoken", "exercise_name_proposed") if item.get(k) is not None
    }
    if item.get("dropped_fields"):
        metadata["dropped_fields"] = item["dropped_fields"]
    if (item.get("evidence_pieces") or 1) > 1:  # evidence of verbatim pieces (verifier v3)
        metadata["evidence_pieces"] = item["evidence_pieces"]
    reasons = ["llm_reasoning_channel"] if item.get("answer_source") == "reasoning" else []
    if item.get("name_unspoken"):  # v5: the name shown is the model's generic proposal
        from oncofiles.exercises import NAME_NOT_SPOKEN

        reasons.append(NAME_NOT_SPOKEN)
    keep = (
        "name_as_spoken", "body_region", "side", "position", "equipment", "sets", "reps",
        "reps_per_side", "steps", "hold_s", "transition_s", "rest_s", "frequency_text",
        "frequency_per_week", "instructions", "mistakes", "page_number", "source_offset_s",
        "evidence",
    )  # fmt: skip
    return {
        **{k: item.get(k) for k in keep},
        "prescribed_date": day,
        "source_document_id": document_id,
        "extracted_by": extracted_by,
        "verification": "unverified",
        "unverified_reasons": reasons,
        "metadata": metadata,
    }


async def _resolve_code(db, item: dict) -> tuple[str | None, str | None]:
    """The exercise code, ONLY through ``match_exercise_code``: the model's
    proposed generic name first, then the name as spoken; (code, source)."""
    for field, source in (("exercise_name_proposed", "proposed_name"),
                          ("name_as_spoken", "spoken_name")):  # fmt: skip
        if item.get(field) and (code := await db.match_exercise_code(item[field])):
            return code, source
    return None, None


async def _exercise_work(db, pid: str, d: dict, *, cfg) -> cur._DocWork:
    """Phase 1 of ONE transcript (event loop, DB): its page text through the
    one chokepoint (``tools.curated._doc_work``) and the model work for a
    worker thread (local-only, no DB)."""
    from oncofiles.curated import llm_extract_exercise as lx

    def make(pages, meta, day):
        def _blocking():
            from oncofiles.cloud_guard import local_only

            with local_only("curated exercise extraction"):
                return lx.extract_document(pages, stop=cur._stopping.is_set, cfg=cfg)

        return _blocking

    return await cur._doc_work(db, pid, d, make)


def _entry(w: cur._DocWork) -> tuple[dict, dict | None]:
    if w.final is not None:
        return w.final, None
    if w.stopped:
        return cur._stopping_entry(w.d), None
    if w.error is not None or w.out is None:
        # #1415: a reason code; the exception class (or no_result) stays in ``kind``.
        return {**w.entry, "result": "failed", "error": "internal",
                "kind": w.error or "no_result"}, None  # fmt: skip
    return {**w.entry, **{k: w.out[k] for k in _ENTRY_KEYS}, "result": "previewed"}, w.out


async def _store(
    db, pid: str, d: dict, out: dict, *, model: str | None, replace: bool, entry: dict
) -> None:
    """Store one document's items (event loop). Updates ``entry`` in place."""
    from oncofiles.curated.llm_extract_exercise import EXTRACTOR_VERSION
    from oncofiles.exercises import ExerciseError

    existing = await db.list_exercise_prescriptions(patient_id=pid, source_document_id=d["id"])
    old = [r for r in existing if _ours(r) and r["verification"] in REPLACEABLE]
    if old and not replace:
        entry.update(result="skipped", reason=ALREADY_EXTRACTED, existing_rows=len(old))
        return
    protected = {_key(r) for r in existing if r["verification"] in PROTECTED}
    extracted_by = f"{EXTRACTOR_VERSION}/{model}" if model else EXTRACTOR_VERSION
    day = cur._lendable_day(d.get("structured_metadata"), str(d.get("document_date") or "")[:10])
    new_ids: list[int] = []
    counts = {"inserted": 0, "linked": 0, "kept_verified": 0, "mapped_to_code": 0}
    refused: dict[str, int] = {}
    try:
        for item in out["items"]:
            row = _prescription(item, document_id=d["id"], day=day or None,
                                extracted_by=extracted_by)  # fmt: skip
            code, source = await _resolve_code(db, item)
            if code:
                row["exercise_code"] = code
                row["metadata"]["code_source"] = source
            if _key(row) in protected:
                counts["kept_verified"] += 1
                continue
            try:
                stored = await db.insert_exercise_prescription(row, patient_id=pid)
            except ExerciseError as exc:
                refused[exc.code] = refused.get(exc.code, 0) + 1
                continue
            new_ids.append(stored["id"])
            counts["inserted"] += 1
            counts["mapped_to_code"] += bool(code)
            await db.link_exercise_source(
                stored["id"], d["id"], patient_id=pid, role="transcript",
                offset_start_s=item.get("source_offset_s"), created_by=extracted_by,
            )  # fmt: skip
            counts["linked"] += 1
    except Exception as exc:  # undo this run's rows (soft delete); the old rows stay
        logger.exception("storing exercise items of doc %s failed", d["id"])
        for rid in new_ids:
            await db.soft_delete_exercise_prescription(
                rid, patient_id=pid, deleted_by=f"rollback {EXTRACTOR_VERSION}"
            )
        entry.update(result="failed", error=type(exc).__name__)
        return
    removed = 0
    for r in old:  # new rows first, then the old unprotected ones
        removed += await db.soft_delete_exercise_prescription(
            r["id"], patient_id=pid, deleted_by=f"replace by {EXTRACTOR_VERSION}"
        )
    entry.update(result="stored", stored={**counts, "replaced_removed": removed,
                                          "refused": dict(sorted(refused.items()))})  # fmt: skip


async def _preview_store(db, pid: str, d: dict, out: dict, entry: dict) -> None:
    """What a write would do (read only): rows it would replace, codes mapped."""
    existing = await db.list_exercise_prescriptions(patient_id=pid, source_document_id=d["id"])
    entry["existing_rows"] = sum(
        1 for r in existing if _ours(r) and r["verification"] in REPLACEABLE
    )
    mapped = 0
    for item in out["items"]:
        mapped += bool((await _resolve_code(db, item))[0])
    entry["mapped_to_code"] = mapped


def _totals(report: list[dict]) -> dict:
    results: dict[str, int] = {}
    dropped: dict[str, int] = {}
    stored: dict[str, int] = {}
    for r in report:
        results[str(r.get("result"))] = results.get(str(r.get("result")), 0) + 1
        for k, n in (r.get("dropped") or {}).items():
            dropped[k] = dropped.get(k, 0) + n
        for k, n in (r.get("stored") or {}).items():
            if isinstance(n, int):
                stored[k] = stored.get(k, 0) + n
    return {
        "documents": len(report),
        "results": dict(sorted(results.items())),
        "candidates": sum(int(r.get("candidates") or 0) for r in report),
        "kept": sum(int(r.get("kept") or 0) for r in report),
        "dropped": dict(sorted(dropped.items())),
        "stored": stored,
        "pages_not_assessed": sum(len(r.get("pages_not_assessed") or []) for r in report),
    }


async def _exercise_job(
    db,
    pid: str,
    docs: list[dict],
    skipped: list[dict],
    *,
    write: bool,
    replace: bool,
    overrides: dict | None = None,
) -> None:
    from oncofiles import config
    from oncofiles.curated import llm, llm_extract_call, verifier, verifier_exercise
    from oncofiles.curated.llm_extract_exercise import EXTRACTOR_VERSION

    started = time.monotonic()
    overrides = {k: v for k, v in (overrides or {}).items() if v is not None}
    if write and overrides:  # the tool refused already; never a write with overrides
        raise ValueError("overrides are allowed only on a dry run")
    cfg = llm_extract_call.settings(
        overrides.get("thinking"), None, overrides.get("timeout_s"),
        overrides.get("reasoning_marker"), model=overrides.get("model"),
    )  # fmt: skip
    job = cur._reocr_jobs[pid]
    report: list[dict] = list(skipped)
    try:
        async with cur.patient_lock(pid) if write else contextlib.nullcontext():
            births = await cur._all_birth_dates(db, pid)
            if write:
                verifier.require_dob_for_write(births)
            model = llm.model_for("extract_exercise") if config.LOCAL_LLM_MODEL else None
            works = [await _exercise_work(db, pid, d, cfg=cfg) for d in docs]
            tasks = cur._start_extractions(works, parallel=1, hold_until_consumed=write)
            try:
                for w in works:
                    await cur._wait_done(w)
                    entry, out = _entry(w)
                    if out is not None:
                        if out["pages_not_assessed"]:
                            if write:
                                entry.update(
                                    result="skipped",
                                    error="a page was not assessed: nothing stored",
                                )
                        elif write:
                            await _store(db, pid, w.d, out, model=model, replace=replace,
                                         entry=entry)  # fmt: skip
                        else:
                            await _preview_store(db, pid, w.d, out, entry)
                    report.append(entry)
                    w.consumed.set()
            finally:
                for w in works:
                    w.consumed.set()
                for t in tasks:
                    t.cancel()
        job.update(state="done", report={
            "dry_run": not write, "extractor": EXTRACTOR_VERSION,
            "verifier": verifier_exercise.VERIFIER_VERSION, "dob_known": bool(births),
            "settings": {**cfg.report(), "overrides": overrides}, "replace": replace,
            "timing": cur._timing(started, report, 1),
            "warnings": llm_extract_call.merge_warnings(report),
            "totals": _totals(report), "documents": report,
        })  # fmt: skip
    except verifier.NoBirthDateError:
        job.update(state="failed", error="no_birth_date", report={
            "dry_run": not write, "documents": report,
            "message": "no birth date known (README contract or patient context): nothing stored",
        })  # fmt: skip
    except Exception as exc:
        logger.exception("exercise extraction job failed")
        job.update(state="failed", error=type(exc).__name__, report={"documents": report})
    finally:
        job["finished_at"] = datetime.now(UTC).isoformat()
        if job.get("pre_store"):
            job["report"] = {**(job.get("report") or {}), "pre_store": job["pre_store"]}
        if write:
            await _audit_write(db, pid, job)


async def _audit_write(db, pid: str, job: dict) -> None:
    """One activity_log row per REAL exercise extraction: caller (keyed hash),
    document ids, the pre-store copy and counts. Never a value or a quote."""
    from oncofiles.models import ActivityLogEntry

    report = job.get("report") or {}
    totals = report.get("totals") or {}
    try:
        await db.insert_activity_log(
            ActivityLogEntry(
                patient_id=pid,
                session_id="curated-exercise",
                agent_id=str(job.get("actor") or "unknown")[:120],
                tool_name="curated_exercise_extract",
                input_summary=json.dumps(
                    {
                        "caller_email_hash": job.get("caller_email_hash"),
                        "dry_run": False,
                        "pre_store": job.get("pre_store"),
                        "replace": bool(job.get("replace")),
                        "document_ids": [d.get("document_id") for d in job.get("documents") or []],
                        "started_at": job.get("started_at"),
                        "extractor": job.get("extractor"),
                    }
                ),  # fmt: skip
                output_summary=json.dumps(
                    {
                        "state": job.get("state"),
                        "results": totals.get("results") or {},
                        "kept": totals.get("kept"),
                        "stored": totals.get("stored") or {},
                    }
                ),  # fmt: skip
                status="ok" if job.get("state") == "done" else "error",
                error_message=job.get("error"),
                tags=json.dumps(["curated", "exercise", "real", "pre-store"]),
            )
        )
    except Exception:
        logger.exception("could not write the activity_log row for an exercise extraction")


async def _start(
    ctx: Context,
    document_ids,
    patient_slug,
    *,
    write: bool,
    replace: bool,
    thinking: str | None = None,
    reasoning_marker: str | None = None,
    timeout_s: int | None = None,
    model: str | None = None,
) -> str:
    from oncofiles import config
    from oncofiles.curated import llm
    from oncofiles.curated.llm_extract_exercise import EXTRACTOR_VERSION
    from oncofiles.curated.transcript import CATEGORY
    from oncofiles.tools._helpers import _require_admin_or_raise

    try:
        _require_admin_or_raise("curated_exercise_extract")
    except ValueError:
        return json.dumps({"error": "forbidden"})
    if not isinstance(replace, bool):
        return json.dumps({"error": "invalid_value"})
    from oncofiles.curated import llm_extract_call

    try:  # dry-run A/B only: a write never takes an override
        llm_extract_call.refuse_overrides_on_write(
            write=write, thinking=thinking, reasoning_marker=reasoning_marker,
            timeout_s=timeout_s, model=model,
        )  # fmt: skip
    except ValueError:
        if write and any(v is not None for v in (thinking, reasoning_marker, timeout_s, model)):
            return json.dumps({"error": "override_on_write"})
        return json.dumps({"error": "invalid_value"})
    overrides = {"thinking": thinking, "reasoning_marker": reasoning_marker,
                 "timeout_s": timeout_s, "model": model}  # fmt: skip
    if config.LLM_EXERCISE_EXTRACT_DISABLED:
        return json.dumps({"error": "feature_disabled"})
    if not llm.configured():
        return json.dumps({"error": "local_model_not_configured"})
    if not (patient_slug or "").strip():
        return json.dumps({"error": "patient_slug_required"})
    if refusal := await cur._model_override_refusal(model):
        return json.dumps(refusal)
    pid = await _resolve_patient_id(patient_slug, ctx)
    db = _get_db(ctx)
    try:
        ids = list(dict.fromkeys(int(i) for i in (document_ids or [])))
    except (TypeError, ValueError):
        return json.dumps({"error": "invalid_value"})
    if not ids:
        return json.dumps({"error": "missing_field"})
    if len(ids) > EXERCISE_MAX_DOCS:  # at most EXERCISE_MAX_DOCS explicit ids per call
        return json.dumps({"error": "too_many"})
    rows = {r["id"]: r for r in await db.curated_reocr_candidates(patient_id=pid)}
    docs, skipped = [], []
    for i in ids:  # a foreign or unknown id looks the same: not found
        d = rows.get(i)
        if d is None:
            skipped.append({"document_id": i, "result": "skipped", "reason": "not_found"})
        elif d.get("category") != CATEGORY:
            skipped.append({"document_id": i, "category": d.get("category"),
                            "result": "skipped", "reason": NOT_A_TRANSCRIPT})  # fmt: skip
        else:
            docs.append(d)
    if not docs:
        return json.dumps({"status": "nothing to do", "documents": skipped})

    def busy() -> bool:
        return (
            cur._reocr_jobs.get(pid, {}).get("state") == "running"
            or (pid in cur._runs and cur._runs[pid].get("state") == "running")
            or (write and cur.patient_lock(pid).locked())
        )

    if busy():
        # a curated run, index, re-OCR, re-read or extraction of this patient
        return json.dumps({"error": "busy"})
    previous = cur._reocr_jobs.get(pid)
    cur._reocr_jobs[pid] = job = {
        "state": "running", "kind": KIND_WRITE if write else KIND_PREVIEW,
        "dry_run": not write, "replace": replace, "extractor": EXTRACTOR_VERSION,
        "started_at": datetime.now(UTC).isoformat(), "actor": "mcp",
        "caller_email_hash": caller_email_hash(_caller_email()),
        "documents": [{"document_id": d["id"], "category": d.get("category")} for d in docs],
    }  # fmt: skip

    def release() -> None:
        if previous is not None:
            cur._reocr_jobs[pid] = previous
        else:
            cur._reocr_jobs.pop(pid, None)

    if write:
        if not await cur._all_birth_dates(db, pid):
            # no birth date in the README contract or the patient context
            release()
            return json.dumps({"error": "no_birth_date"})
        from oncofiles.pre_store import PreStoreError, make_copy

        try:
            job["pre_store"] = await asyncio.to_thread(make_copy, db, "exercise")
        except Exception as exc:
            reason = str(exc) if isinstance(exc, PreStoreError) else type(exc).__name__
            logger.error("exercise extraction: pre-store copy failed (%s): refused", reason)
            release()  # nothing was written
            return json.dumps({"error": "pre_store_failed"})
    from oncofiles import llm_usage
    from oncofiles.cloud_guard import local_only

    # The task copies the current context: the WHOLE job runs local-only
    # (and its model calls count for this patient, #1423).
    with local_only("curated exercise extraction"), llm_usage.patient_scope(pid):
        job["task"] = asyncio.create_task(
            _exercise_job(
                db, pid, docs, skipped, write=write, replace=replace, overrides=overrides
            )  # fmt: skip
        )
    return json.dumps({k: v for k, v in job.items() if k != "task"}, ensure_ascii=False)


async def curated_exercise_extract_preview(
    ctx: Context,
    document_ids: list[int],
    patient_slug: str | None = None,
    thinking: str | None = None,
    reasoning_marker: str | None = None,
    timeout_s: int | None = None,
    model: str | None = None,
) -> str:
    """DRY RUN (admin): which exercises the LOCAL model reads from visit
    transcripts (#1353), checked by a generic verifier. Writes NOTHING.

    Only ``transcript`` documents (any other category is skipped,
    ``not_a_transcript``). Per document: counts of candidates, kept items and
    drop reasons, rows a write would replace (``existing_rows``) and items
    that map to an exercise code; never a quote or a value. Explicit
    ``document_ids`` (max 10), ``patient_slug`` required. Runs in the
    background; poll curated_reocr_status (kind ``exercise_preview``).

    Per-job A/B overrides on the same document (null = the configured
    production setting): ``thinking`` "on" / "off", ``reasoning_marker``
    "on" / "off", ``timeout_s`` (30-900), ``model`` (a LiteLLM alias of this
    key's model list). Echoed in the report ``settings``. Each page lists per
    model call (``parts``) the items it returned, its completion tokens and
    its finish reason, so an empty answer is visible part by part.
    """
    return await _start(ctx, document_ids, patient_slug, write=False, replace=False,
                        thinking=thinking, reasoning_marker=reasoning_marker,
                        timeout_s=timeout_s, model=model)  # fmt: skip


async def curated_exercise_extract(
    ctx: Context,
    document_ids: list[int],
    patient_slug: str | None = None,
    dry_run: bool = True,
    replace: bool = False,
    thinking: str | None = None,
    reasoning_marker: str | None = None,
    timeout_s: int | None = None,
    model: str | None = None,
) -> str:
    """Extract exercise programs from visit transcripts with the LOCAL model
    and store them (admin, #1353).

    dry_run=true (default) is the preview and writes nothing. dry_run=false
    stores every verified item as an exercise prescription (dose, frequency,
    instructions and mistakes as said, the transcript offset), ALWAYS
    ``unverified`` (speech to text), linked to its transcript. Oncofiles
    reports what the therapist said; it never recommends. Before writing, a
    verified safety copy of the database is made (no copy, no write); a real
    run holds the patient lock, needs a known birth date and leaves one
    activity_log row. A document with a page the model did not assess stores
    nothing. A document that already has rows of this extractor is skipped
    unless ``replace=true``: then the new rows are stored first and the old
    unverified / machine rows soft-deleted; verified or corrected rows are
    never touched. Explicit ``document_ids`` (max 10), ``patient_slug``
    required. Runs in the background; poll curated_reocr_status (kind
    ``exercise_extract``). ``thinking`` / ``reasoning_marker`` /
    ``timeout_s`` / ``model``: dry-run A/B overrides as on the preview,
    refused with dry_run=false.
    """
    return await _start(ctx, document_ids, patient_slug, write=not dry_run, replace=replace,
                        thinking=thinking, reasoning_marker=reasoning_marker,
                        timeout_s=timeout_s, model=model)  # fmt: skip


def register(mcp):
    mcp.tool(annotations=_PREVIEW_ANNOTATIONS)(curated_exercise_extract_preview)
    mcp.tool(annotations=_ANNOTATIONS)(curated_exercise_extract)

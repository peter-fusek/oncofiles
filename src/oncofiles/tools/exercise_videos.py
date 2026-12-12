"""Operator tool ``exercise_video_links`` (#1353): propose links from the
patient's prescribed exercises to the patient's own exercise videos.

Rules live in ``oncofiles.exercise_video_links`` (deterministic: an exercise
name in a video's audio transcript or file name; no model call). This tool:

* admin only, ``patient_slug`` required, operator surface (``/ops/mcp``),
  never scheduled;
* dry run by default: counts and the candidate ids / time ranges / reason codes,
  never a transcript word or a name;
* a real run (``dry_run=false``) is refused while any curated work of the
  patient runs, stores each NEW candidate through ``db.link_exercise_source``
  (role ``video``, ``is_confirmed`` 0 = unverified, ``created_by`` =
  ``<linker version>:<reason>``; the store checks that both ends are THIS
  patient's) and writes one ``activity_log`` row (counts + keyed caller hash);
* a (exercise, video) pair that already has a link, live or removed by a
  person, is never touched: a confirmed link stays as it is and a removed one
  is not proposed again. Nothing is deleted.
"""

from __future__ import annotations

import json
import logging

from fastmcp import Context

from oncofiles import exercise_video_links as evl
from oncofiles.exercises import ExerciseError
from oncofiles.secrets_keys import caller_email_hash
from oncofiles.tools._helpers import (
    _caller_email,
    _get_db,
    _require_admin_or_raise,
    _resolve_patient_id,
)

logger = logging.getLogger(__name__)

TOOL = "exercise_video_links"


async def plan(db, pid: str) -> dict:
    """The candidates of THIS patient and which of them are new (reads only)."""
    rows = await db.list_exercise_prescriptions(patient_id=pid)
    videos = await db.list_exercise_video_texts(patient_id=pid)
    codes = await db.list_exercise_codes()
    candidates = evl.propose(rows, videos, codes)
    existing = await db.list_exercise_sources(
        patient_id=pid, prescription_ids=[r["id"] for r in rows], role="video",
        include_deleted=True,
    )  # fmt: skip
    seen = {(lk["exercise_prescription_id"], lk["document_id"]): lk for lk in existing}
    new, skipped_linked, skipped_removed = [], 0, 0
    for cand in candidates:
        link = seen.get((cand.prescription_id, cand.document_id))
        if link is None:
            new.append(cand)
        elif link["deleted_at"] is None:
            skipped_linked += 1
        else:
            skipped_removed += 1
    by_reason: dict[str, int] = {}
    for cand in new:
        by_reason[cand.reason] = by_reason.get(cand.reason, 0) + 1
    return {
        "new": new,
        "counts": {
            "exercises": len(rows),
            "videos": len(videos),
            "videos_with_audio_transcript": sum(1 for v in videos if evl.audio_segments(v["text"])),
            "candidates": len(candidates),
            "new_links": len(new),
            "already_linked": skipped_linked,
            "removed_before": skipped_removed,
            "by_reason": by_reason,
        },
    }


async def _audit(db, pid: str, counts: dict, *, caller_hash) -> None:
    from oncofiles.models import ActivityLogEntry

    try:
        await db.insert_activity_log(
            ActivityLogEntry(
                patient_id=pid,
                session_id="exercise-video-links",
                agent_id="mcp",
                tool_name=TOOL,
                input_summary=json.dumps({"caller_email_hash": caller_hash, "dry_run": False}),
                output_summary=json.dumps({"counts": counts}),
                duration_ms=0,
                status="ok",
                tags='["exercise","video","1353"]',
            )
        )
    except Exception:
        logger.exception("could not write the activity_log row for exercise video links")


async def link_videos_for(db, pid: str, *, dry_run: bool = True, caller_hash=None) -> dict:
    planned = await plan(db, pid)
    counts = planned["counts"]
    out = {
        "dry_run": dry_run,
        "linker_version": evl.LINKER_VERSION,
        "counts": counts,
        "links": [c.as_dict() for c in planned["new"]],
    }
    if dry_run:
        out["result"] = "previewed"
        return out
    from oncofiles.tools.curated import patient_work_reason

    if reason := patient_work_reason(pid):
        return {**out, "error": "busy", "reason": reason, "message": "nothing was changed"}
    stored, refused = 0, {}
    for cand in planned["new"]:
        try:
            await db.link_exercise_source(
                cand.prescription_id, cand.document_id, patient_id=pid, role="video",
                offset_start_s=cand.start_s, offset_end_s=cand.end_s, is_confirmed=False,
                created_by=evl.created_by(cand.reason),
            )  # fmt: skip
            stored += 1
        except ExerciseError as exc:  # a document or exercise removed meanwhile
            refused[exc.code] = refused.get(exc.code, 0) + 1
    counts["stored"] = stored
    counts["refused"] = refused
    out["result"] = "linked"
    logger.info("exercise video links: stored=%d refused=%d", stored, sum(refused.values()))
    await _audit(db, pid, counts, caller_hash=caller_hash)
    return out


async def exercise_video_links(ctx: Context, patient_slug: str, dry_run: bool = True) -> str:
    """ADMIN: propose links from the patient's prescribed exercises to the
    patient's own exercise videos (#1353), so ``exercise_program`` can say
    "watch the video" at the right moment.

    Deterministic, no model: an exercise's name (any spelling of its exercise
    code, or a spoken name of two or more words) said in a segment of a
    video's audio transcript links it from that segment's time to the next
    segment's time (reason ``name_in_audio_transcript``); else the name in the
    video's file name links it without a time (``name_in_file_name``). Only
    THIS patient's videos. Every link is a proposal (``is_confirmed`` false,
    shown as unverified) until a person confirms it.

    Dry run (default) lists the new candidate links (ids, seconds, reason
    codes) and counts; ``dry_run=false`` stores them, refused while curated
    work of the patient runs, one activity_log row. A pair that already has a
    link (also one a person removed) is never touched. ``patient_slug`` is
    required.
    """
    try:
        _require_admin_or_raise(TOOL)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    if not (patient_slug or "").strip():
        return json.dumps({"error": "patient_slug is required"})
    pid = await _resolve_patient_id(patient_slug, ctx)
    out = await link_videos_for(
        _get_db(ctx), pid, dry_run=bool(dry_run), caller_hash=caller_email_hash(_caller_email())
    )
    return json.dumps(out, ensure_ascii=False, default=str)


def register(mcp):
    mcp.tool()(exercise_video_links)  # hints from tool_annotations.WRITE_TOOLS

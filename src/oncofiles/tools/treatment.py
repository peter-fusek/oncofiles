"""Treatment event tools."""

from __future__ import annotations

import json

from fastmcp import Context

from oncofiles import write_limits
from oncofiles.fact_labels import LLM_NOTE, group_llm, norm
from oncofiles.models import TreatmentEvent, TreatmentEventQuery
from oncofiles.tools._helpers import (
    _assistant_actor,
    _clamp_limit,
    _get_db,
    _parse_date,
    _resolve_patient_id,
    _with_actor_marks,
)

# event types for which the document-extracted courses / cycles / doses are listed
_EXTRACTED_TYPES = ("chemo", "treatment", "cycle", "medication")
DEPRECATION_NOTE = (
    "list_treatment_events is deprecated: use timeline(kinds=['treatment', 'medication', "
    "'planned']). 'events' is the frozen legacy table; 'courses', 'cycles' and "
    "'medication_events' come from documents (#711, #726)."
)
# identical document-extracted rows across documents (#730: until proper dedupe)
_GROUP_KEYS = {
    "courses": lambda r: (norm(r["regimen_printed"]), r["start_at"], r["end_at"],
                          r["line_of_therapy"], r["intent"]),
    "cycles": lambda r: (norm(r["regimen_printed"]), norm(r["cycle_number_printed"]),
                         r["actual_at"], r["planned_at"], r["status"]),
    "medication_events": lambda r: (norm(r["ingredient_printed"]), norm(r["dose_printed"]),
                                    norm(r["route"]), r["kind"], r["effective_start"],
                                    r["effective_end"]),
}  # fmt: skip


def _grouped(extracted: dict[str, list[dict]]) -> dict[str, list[dict]]:
    return {name: group_llm(rows, _GROUP_KEYS[name]) for name, rows in extracted.items()}


async def _get_event_owned(db, event_id: int, pid: str) -> TreatmentEvent | None:
    """Fetch a treatment event by ID with patient ownership check.

    Returns None if the event doesn't exist or belongs to a different patient.
    Prevents cross-patient data leaks via enumerable integer IDs (#429).
    """
    if not await db.check_treatment_event_ownership(event_id, pid):
        return None
    return await db.get_treatment_event(event_id, patient_id=pid)


async def add_treatment_event(
    ctx: Context,
    event_date: str,
    event_type: str,
    title: str,
    notes: str = "",
    metadata: str = "{}",
    patient_slug: str | None = None,
) -> str:
    """Record a treatment milestone (chemo cycle, surgery, scan result, etc.).

    The event is marked in its metadata as entered by the assistant
    (``authored_by``, ``client_kind`` from the verified connection, #1387); it
    has no source document and no verification state.

    Args:
        event_date: Date of the event (YYYY-MM-DD).
        event_type: Type of event (e.g. chemo, surgery, scan, consult, side_effect).
        title: Short title for the event.
        notes: Optional longer description or notes.
        metadata: Optional JSON string with extra structured data.
        patient_slug: Optional — explicit patient slug (#429).
    """
    try:
        parsed_event_date = _parse_date(event_date)
    except ValueError:
        return json.dumps({"error": "invalid_date"})
    db = _get_db(ctx)
    pid = await _resolve_patient_id(patient_slug, ctx)
    _, marks = _assistant_actor(ctx)
    event = TreatmentEvent(
        event_date=parsed_event_date,
        event_type=event_type,
        title=title,
        notes=notes,
        metadata=_with_actor_marks(metadata, marks),
    )
    over = await write_limits.refusal(
        db, pid, "treatment_events", texts=(event_type, title, notes, metadata)
    )
    if over:
        return json.dumps(over)
    saved = await db.insert_treatment_event(event, patient_id=pid)
    return json.dumps(
        {
            "id": saved.id,
            "event_date": saved.event_date.isoformat(),
            "event_type": saved.event_type,
            "title": saved.title,
        }
    )


async def list_treatment_events(
    ctx: Context,
    event_type: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 50,
    patient_slug: str | None = None,
) -> str:
    """[DEPRECATED — use timeline(kinds=["treatment", "medication", "planned"]);
    the legacy treatment_events table is frozen (#711, #726)]

    List treatment events, optionally filtered by type and date range, newest
    first. Also returns what was extracted from documents: ``courses``
    (regimen, line, intent, from–to), ``cycles`` (administered, postponed with
    the printed reason, planned) and ``medication_events`` (drug, dose, basis,
    route, validity), each with document_id, page and verification. These were
    read by the local model (``method = llm-clinical``, see
    ``verification_label``): only their text was checked against the page;
    whether a regimen is current or historical is the model's interpretation
    and is not verified. Identical rows from several documents are one item
    with ``sources``.

    Args:
        event_type: Filter by event type (e.g. chemo, surgery). The extracted
            courses/cycles/medications are included for no type or for
            chemo / treatment / cycle / medication.
        date_from: Filter from this date (YYYY-MM-DD).
        date_to: Filter to this date (YYYY-MM-DD).
        limit: Maximum results to return (per list).
        patient_slug: Optional — explicit patient slug (#429).
    """
    db = _get_db(ctx)
    # #1415: the ACL refusal is raised (the envelope keeps its prefix);
    # only a bad date is answered here, as a code.
    pid = await _resolve_patient_id(patient_slug, ctx)
    try:
        query = TreatmentEventQuery(
            event_type=event_type,
            date_from=_parse_date(date_from),
            date_to=_parse_date(date_to),
            limit=_clamp_limit(limit),
        )
    except ValueError:
        return json.dumps({"error": "invalid_date"})
    events = await db.list_treatment_events(query, patient_id=pid)
    extracted = (
        await db.treatment_rows(
            patient_id=pid, date_from=date_from, date_to=date_to, limit=_clamp_limit(limit)
        )
        if event_type in (None, "", *_EXTRACTED_TYPES)
        else {"courses": [], "cycles": [], "medication_events": []}
    )
    items = [
        {
            "id": e.id,
            "event_date": e.event_date.isoformat(),
            "event_type": e.event_type,
            "title": e.title,
            "notes": e.notes,
            "metadata": e.metadata,
            "created_at": e.created_at.isoformat() if e.created_at else None,
        }
        for e in events
    ]
    return json.dumps(
        {
            "events": items,
            "total": len(items),
            **_grouped(extracted),
            "llm_note": LLM_NOTE,
            "deprecated": DEPRECATION_NOTE,
        },
        ensure_ascii=False,
        default=str,
    )


async def get_treatment_event(ctx: Context, event_id: int, patient_slug: str | None = None) -> str:
    """Get full details of a treatment event by ID.

    Args:
        event_id: The treatment event ID.
        patient_slug: Optional — explicit patient slug (#429).
    """
    db = _get_db(ctx)
    pid = await _resolve_patient_id(patient_slug, ctx)
    event = await _get_event_owned(db, event_id, pid)
    if not event:
        return json.dumps({"error": "not_found"})
    return json.dumps(
        {
            "id": event.id,
            "event_date": event.event_date.isoformat(),
            "event_type": event.event_type,
            "title": event.title,
            "notes": event.notes,
            "metadata": event.metadata,
            "created_at": event.created_at.isoformat() if event.created_at else None,
        }
    )


async def delete_treatment_event(
    ctx: Context,
    event_id: int,
    patient_slug: str | None = None,
    deleted_by: str | None = None,
) -> str:
    """Move a treatment event to the trash (soft delete). Use for removing contaminated/test data.

    The row is kept with deleted_at/deleted_by set and disappears from every
    list, timeline and export. Recoverable for 30 days via
    restore_treatment_event (deletion policy: nothing is hard-deleted, #723).

    Args:
        event_id: The treatment event ID to delete.
        patient_slug: Optional — explicit patient slug (#429).
        deleted_by: Optional — who deleted it (email or agent name), kept for audit.
    """
    db = _get_db(ctx)
    pid = await _resolve_patient_id(patient_slug, ctx)
    # Cross-patient block: confirm ownership before deletion (#429).
    if not await db.check_treatment_event_ownership(event_id, pid):
        return json.dumps({"error": "not_found"})
    if over := write_limits.too_long(deleted_by):
        return json.dumps(over)
    deleted = await db.delete_treatment_event(event_id, patient_id=pid, deleted_by=deleted_by)
    if not deleted:
        return json.dumps({"error": "not_found"})
    return json.dumps(
        {
            "deleted": True,
            "event_id": event_id,
            "message": "Moved to trash. Recoverable for 30 days via restore_treatment_event.",
        }
    )


async def restore_treatment_event(
    ctx: Context,
    event_id: int,
    patient_slug: str | None = None,
    restored_by: str | None = None,
) -> str:
    """Restore a soft-deleted treatment event from the trash (#723).

    Args:
        event_id: The treatment event ID to restore.
        patient_slug: Optional — explicit patient slug (#429).
        restored_by: Optional — who restored it (email or agent name), kept for audit.
    """
    db = _get_db(ctx)
    pid = await _resolve_patient_id(patient_slug, ctx)
    if not await db.check_treatment_event_ownership(event_id, pid):
        return json.dumps({"error": "not_found"})
    over = await write_limits.refusal(
        db, pid, "treatment_events", adding=0, texts=(restored_by,)
    )
    if over:
        return json.dumps(over)
    restored = await db.restore_treatment_event(event_id, patient_id=pid, restored_by=restored_by)
    if restored is None:
        return json.dumps({"error": "not_in_trash"})
    return json.dumps(
        {
            "restored": True,
            "event_id": event_id,
            "event_date": restored.event_date.isoformat() if restored.event_date else None,
            "title": restored.title,
        }
    )


async def update_treatment_event(
    ctx: Context,
    event_id: int,
    title: str | None = None,
    notes: str | None = None,
    metadata: str | None = None,
    patient_slug: str | None = None,
) -> str:
    """Update a treatment event's title, notes, or metadata.

    Args:
        event_id: The treatment event ID to update.
        title: New title (optional).
        notes: New notes (optional).
        metadata: New metadata JSON string (optional).
        patient_slug: Optional — explicit patient slug (#429).
    """
    db = _get_db(ctx)
    pid = await _resolve_patient_id(patient_slug, ctx)
    # Cross-patient block: confirm ownership before update (#429).
    if not await db.check_treatment_event_ownership(event_id, pid):
        return json.dumps({"error": "not_found"})
    over = await write_limits.refusal(
        db, pid, "treatment_events", adding=0, texts=(title, notes, metadata)
    )
    if over:
        return json.dumps(over)
    updated = await db.update_treatment_event(
        event_id, patient_id=pid, title=title, notes=notes, metadata=metadata
    )
    if not updated:
        return json.dumps({"error": "not_found"})
    return json.dumps(
        {
            "id": updated.id,
            "event_date": updated.event_date.isoformat(),
            "event_type": updated.event_type,
            "title": updated.title,
        }
    )


def register(mcp):
    mcp.tool()(add_treatment_event)
    mcp.tool()(list_treatment_events)
    mcp.tool()(get_treatment_event)
    mcp.tool()(delete_treatment_event)
    mcp.tool()(restore_treatment_event)
    mcp.tool()(update_treatment_event)

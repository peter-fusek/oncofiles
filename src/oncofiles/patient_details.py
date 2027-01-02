"""Who a record is about: name, date of birth and record type, as the
caregiver edits them in the dashboard settings.

An assistant never changes these three (``tools.patient.CONTEXT_IDENTITY_FIELDS``);
this module is the one place a person does. Only the sent fields change; each
is checked before anything is written. The name lives twice (the patient row's
``display_name`` and the context's ``name``) and both are written here.
"""

from __future__ import annotations

import json

from oncofiles import patient_context

FIELDS = ("name", "date_of_birth", "patient_type")
PATIENT_TYPES = ("oncology", "general")
NAME_MAX_CHARS = 120


def view(patient, context: dict) -> dict:
    """The three values as the form shows them."""
    return {
        "name": str(context.get("name") or patient.display_name or ""),
        "date_of_birth": str(context.get("date_of_birth") or "")[:10],
        "patient_type": context.get("patient_type") or "oncology",
    }


def parse(body: dict) -> tuple[dict, str | None]:
    """(the changes, None), or ({}, the field that is not valid). Pure."""
    from oncofiles.curated.bootstrap import BootstrapRefusedError, parse_new_dob

    changes: dict = {}
    if "name" in body:
        raw = body["name"]
        name = " ".join(raw.split()) if isinstance(raw, str) else ""
        if (
            not any(c.isalpha() for c in name)
            or len(name) > NAME_MAX_CHARS
            or not name.isprintable()
        ):
            return {}, "name"
        changes["name"] = name
    if "date_of_birth" in body:
        try:
            changes["date_of_birth"] = parse_new_dob(body["date_of_birth"]).isoformat()
        except BootstrapRefusedError:
            return {}, "date_of_birth"
    if "patient_type" in body:
        if body["patient_type"] not in PATIENT_TYPES:
            return {}, "patient_type"
        changes["patient_type"] = body["patient_type"]
    return changes, None


async def load(db, patient_id: str) -> dict | None:
    patient = await db.get_patient(patient_id)
    if patient is None:
        return None
    await patient_context.ensure_loaded(db.db, patient_id)
    details = view(patient, patient_context.get_context(patient_id))
    # A patient in automatic processing has a Drive folder whose README holds
    # its own copy of the name and birth date; the form says so. Code never
    # edits an existing README.
    details["drive_readme"] = bool(await db.get_curated_nightly(patient_id=patient_id))
    return details


async def save(db, patient_id: str, changes: dict, *, caller_hash: str | None) -> dict | None:
    """Write the changes and one audit row (field names only, never a value)."""
    from oncofiles.models import ActivityLogEntry

    before = await load(db, patient_id)
    if before is None:
        return None
    changed = {k: v for k, v in changes.items() if before[k] != v}
    if not changed:
        return before
    # The name is two writes: the patient row first, the context (the one the
    # form shows) last. If the second fails, the form still shows the old name,
    # so saving again repairs both.
    if "name" in changed:
        await db.update_patient(patient_id, display_name=changed["name"])
    updated = patient_context.update_context(changed, patient_id=patient_id)
    try:
        await patient_context.save_to_db(db.db, updated, patient_id=patient_id)
    except Exception:
        # never serve a value that was not stored: the next read asks the DB
        patient_context._contexts.pop(patient_id, None)
        raise
    await db.insert_activity_log(
        ActivityLogEntry(
            patient_id=patient_id,
            session_id="dashboard",
            agent_id="dashboard",
            tool_name="patient_details_set",
            input_summary=json.dumps({"fields": sorted(changed)}),
            output_summary=json.dumps({"status": "ok"}),
            caller_email_hash=caller_hash,
        )
    )
    return await load(db, patient_id)

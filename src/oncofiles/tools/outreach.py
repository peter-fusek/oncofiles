"""Outreach CRM tools (#1175): leads + communication history as system of record.

Outreach = the institutions and people contacted about phase-3 trials,
registered treatment and second opinions, plus every message exchanged. The
dashboard artifact and the agent read and write it here; Oncofiles is the one
place it lives (tables of migration 121, rules in ``oncofiles.outreach``).

* **Oncofiles never sends anything.** These tools only record. The agent sends
  a message itself, and only after the caregiver's explicit OK for the exact
  text and recipient; then it records it with ``outreach_add_message``.
* **Patient scope.** Every tool resolves the patient through
  ``_resolve_patient_id`` (caregiver ACL, #497); an admin must pass
  ``patient_slug``. A lead or message of another patient is ``not_found``.
* **Optimistic locking.** A lead carries ``version``; every update must pass
  ``expected_version``, and a mismatch answers
  ``{"error": "conflict", "current_version": n}`` with nothing written.
* **No deletion** (#734): a lead is closed with stage ``closed`` and a
  ``close_reason``; messages and history are append-only.
* **Privacy.** No clinical values (reference the record with ``record_refs``:
  document ids and fact codes), never a birth number, date of birth or the
  patient's address, work contacts only. An unverified contact is returned
  under ``contact_unverified``, never as ``contact``. Nothing here goes to a
  cloud model, and the audit middleware keeps only ids, codes and booleans of
  these calls (``OUTREACH_AUDIT_SAFE_ARGS``), never their free text.
* **Audit.** Every write leaves an ``outreach_events`` row: action, the
  caller's ``actor`` label (agent | dashboard | chat | operator), the verified
  agent (``assistant:<client kind>:<keyed hash | credential>``, never an
  e-mail; #1414), the lead's version and the changed field NAMES. Reads show
  the verified channel (``channel`` / ``updated_channel`` =
  ``fact_labels.review_channel``), never the declared label.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import UTC, datetime
from typing import Any

from fastmcp import Context

from oncofiles import outreach as rules
from oncofiles import write_limits
from oncofiles.outreach import OutreachError
from oncofiles.tools._helpers import _get_db, _is_admin_caller, _resolve_patient_id

logger = logging.getLogger(__name__)

READ = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
        "openWorldHint": False}  # fmt: skip
WRITE = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}

OUTREACH_READ_TOOLS = frozenset({"outreach_list", "outreach_get", "outreach_due",
                                 "outreach_summary"})  # fmt: skip
OUTREACH_WRITE_TOOLS = frozenset(
    {"outreach_upsert_lead", "outreach_add_message", "outreach_set_stage", "outreach_import"}
)
OUTREACH_TOOLS = OUTREACH_READ_TOOLS | OUTREACH_WRITE_TOOLS
# The only arguments of these tools whose values the audit trail may keep
# (ids, codes, booleans, dates); every other value (lead, message, leads,
# messages, next_step, close_reason …) is redacted by audit_redaction (#758).
OUTREACH_AUDIT_SAFE_ARGS = frozenset(
    {"patient_slug", "lead_id", "expected_version", "stage", "waiting_on", "actor", "dry_run"}
)


def _out(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _err(exc: OutreachError) -> str:
    return _out(exc.to_dict())


def _now_day() -> str:
    return datetime.now(UTC).date().isoformat()


async def _patient(ctx: Context, patient_slug: str | None) -> str:
    if _is_admin_caller() and not patient_slug:
        raise ValueError(
            "Admin callers must pass patient_slug=<slug>: outreach is per patient and "
            "has no implicit admin scope."
        )
    return await _resolve_patient_id(patient_slug, ctx)


def _who() -> str:
    """The verified agent of this call (#1414): through MCP an AI assistant
    acting for the signed-in person, the same value the fact review tools
    record (``fact_review._review_agent``). The ``actor`` label is the
    caller's own declaration and never a channel."""
    from oncofiles.tools.fact_review import _review_agent

    return _review_agent()


async def _find_lead(db, pid: str, lead_id: Any) -> dict | None:
    """A lead by numeric id or by its external id (O-xx)."""
    if isinstance(lead_id, bool) or lead_id is None:
        return None
    if isinstance(lead_id, int) or (isinstance(lead_id, str) and lead_id.strip().isdigit()):
        return await db.outreach_lead(patient_id=pid, lead_id=int(lead_id))
    if isinstance(lead_id, str):
        ext = rules.external_id("lead_id", lead_id)
        return await db.outreach_lead_by_external(patient_id=pid, external_id=ext)
    return None


async def _check_refs(db, pid: str, values: dict) -> None:
    refs = values.get("record_refs_json")
    if refs and refs["document_ids"]:
        owned = await db.outreach_owned_document_ids(patient_id=pid, ids=refs["document_ids"])
        if owned != set(refs["document_ids"]):
            raise OutreachError("unknown_document", "record_refs.document_ids")


def _differs(current: dict, key: str, value: Any) -> bool:
    if key == "record_refs_json":
        stored = current.get(key)
        return (json.loads(stored) if stored else None) != value
    return current.get(key) != value


def _not_found(lead_id: Any) -> str:
    return _out({"error": "not_found", "lead_id": str(lead_id)[:64]})


def _conflict(current: dict) -> str:
    return _out({"error": "conflict", "current_version": current["version"]})


async def _apply_update(
    db, pid: str, current: dict, values: dict, expected_version: Any, actor: str, action: str
) -> str:
    if expected_version is None:
        return _out({"error": "expected_version_required", "current_version": current["version"]})
    if isinstance(expected_version, bool) or not isinstance(expected_version, int):
        raise OutreachError("invalid_value", "expected_version", "integer")
    if expected_version != current["version"]:
        return _conflict(current)
    changes = {k: v for k, v in values.items() if _differs(current, k, v)}
    changes = rules.finish_lead(current, changes)
    changes = {k: v for k, v in changes.items() if _differs(current, k, v)}
    if not changes:
        return _out({"status": "unchanged", "lead": rules.lead_view(current)})
    over = await write_limits.refusal(db, pid, "outreach_leads", adding=0)
    if over:
        return _out(over)
    try:
        version = await db.outreach_update_lead(
            patient_id=pid, lead_id=current["id"], expected_version=expected_version,
            values=changes, actor=actor, actor_hash=_who(), action=action,
        )  # fmt: skip
    except sqlite3.IntegrityError:
        return _out({"error": "external_id_taken", "field": "external_id"})
    if version is None:
        fresh = await db.outreach_lead(patient_id=pid, lead_id=current["id"])
        return _conflict(fresh or current)
    fresh = await db.outreach_lead(patient_id=pid, lead_id=current["id"])
    return _out({"status": "updated", "changed": sorted(changes), "lead": rules.lead_view(fresh)})


# ── reads ──────────────────────────────────────────────────────────────────


async def outreach_list(
    ctx: Context,
    patient_slug: str | None = None,
    stage: str | None = None,
    since: str | None = None,
) -> str:
    """List the patient's outreach leads (institutions / people contacted about
    trials, registered treatment or a second opinion), oldest first.

    Args:
        patient_slug: The patient (required for an admin caller).
        stage: Only leads in this stage: candidate | proposed | sent_waiting |
            replied | waiting_trigger | closed.
        since: Only leads changed on or after this ISO date.
    """
    db = _get_db(ctx)
    pid = await _patient(ctx, patient_slug)
    try:
        stage = rules._enum("stage", stage, rules.STAGES)
        since_at = rules.parse_instant("since", since)
    except OutreachError as exc:
        return _err(exc)
    rows = await db.outreach_leads(patient_id=pid, stage=stage, since=since_at,
                                   limit=rules.LIST_MAX)  # fmt: skip
    return _out({"leads": [rules.lead_view(r) for r in rows], "count": len(rows)})


async def outreach_get(ctx: Context, lead_id: int | str, patient_slug: str | None = None) -> str:
    """One outreach lead with its full communication history and change history.

    Args:
        lead_id: The lead's id, or its external id (e.g. ``O-03``).
        patient_slug: The patient (required for an admin caller).
    """
    db = _get_db(ctx)
    pid = await _patient(ctx, patient_slug)
    try:
        lead = await _find_lead(db, pid, lead_id)
    except OutreachError as exc:
        return _err(exc)
    if lead is None:
        return _not_found(lead_id)
    messages = await db.outreach_messages(patient_id=pid, lead_id=lead["id"])
    events = await db.outreach_events(patient_id=pid, lead_id=lead["id"])
    return _out(
        {
            "lead": rules.lead_view(lead),
            "messages": [rules.message_view(m) for m in messages],
            "history": [rules.event_view(e) for e in events],
        }
    )


async def outreach_due(
    ctx: Context, patient_slug: str | None = None, until: str | None = None
) -> str:
    """Open outreach leads whose next step is due on or before ``until``
    (default today, UTC), earliest first. Closed leads are never due.
    ``flagged``: other open leads with a read-time ``signals`` entry: a new
    document naming the lead's institution, or (``trigger_type`` state) a
    treatment / diagnosis / imaging change since the lead's last stage
    change. Signals carry kind, date and document id only.

    Args:
        patient_slug: The patient (required for an admin caller).
        until: ISO date; default today.
    """
    db = _get_db(ctx)
    pid = await _patient(ctx, patient_slug)
    try:
        day = rules.parse_day("until", until) or _now_day()
    except OutreachError as exc:
        return _err(exc)
    rows = await db.outreach_leads(patient_id=pid, open_only=True, due_until=day,
                                   limit=rules.LIST_MAX)  # fmt: skip
    from oncofiles import outreach_signals

    open_rows = await db.outreach_leads(patient_id=pid, open_only=True, limit=rules.LIST_MAX)
    found = await outreach_signals.signals(db, pid, open_rows)
    due = []
    for r in rows:
        view = rules.lead_view(r)
        view.update(found.get(r["id"], {}))
        due.append(view)
    due_ids = {r["id"] for r in rows}
    flagged = []
    for r in open_rows:
        if r["id"] in found and r["id"] not in due_ids:
            flagged.append({**rules.lead_view(r), **found[r["id"]]})
    return _out({"until": day, "due": due, "count": len(rows),
                 "flagged": flagged, "flagged_count": len(flagged)})  # fmt: skip


async def outreach_summary(ctx: Context, patient_slug: str | None = None) -> str:
    """Everything the dashboard needs in one call: every lead (all its fields,
    the draft_subject / draft_text included) with its full communication
    history (``messages``, oldest first; at most the newest
    ``SUMMARY_MESSAGES_PER_LEAD`` per lead, ``messages_omitted`` counts the
    rest) and its ``last_message``, counts by stage (every stage, zeros
    included), how many open leads are due today and how many carry
    ``signals`` (``flagged``: a new document naming the lead's institution, or
    a record change for a lead waiting on a state trigger). The change history of a
    lead (who changed what) is in ``outreach_get``.

    Args:
        patient_slug: The patient (required for an admin caller).
    """
    db = _get_db(ctx)
    pid = await _patient(ctx, patient_slug)
    rows = await db.outreach_leads(patient_id=pid, limit=rules.LIST_MAX)
    by_lead = await db.outreach_messages_by_lead(patient_id=pid)
    counts = await db.outreach_stage_counts(patient_id=pid)
    from oncofiles import outreach_signals

    found = await outreach_signals.signals(db, pid, rows)
    today = _now_day()
    leads = []
    for r in rows:
        view = rules.lead_view(r)
        msgs = by_lead.get(r["id"], [])
        kept = msgs[-rules.SUMMARY_MESSAGES_PER_LEAD :]
        view["messages"] = [rules.message_view(m) for m in kept]
        view["messages_omitted"] = len(msgs) - len(kept)
        view["last_message"] = view["messages"][-1] if kept else None
        view.update(found.get(r["id"], {}))  # #1175 phase 2: read-time signals
        leads.append(view)
    due = sum(
        1 for r in rows
        if r["stage"] != rules.CLOSED and r.get("next_step_date") and r["next_step_date"] <= today
    )  # fmt: skip
    return _out(
        {
            "leads": leads,
            "counts_by_stage": {s: counts.get(s, 0) for s in rules.STAGES},
            "total": len(rows),
            "due_today": due,
            "flagged": len(found),
            "today": today,
        }
    )


# ── writes ─────────────────────────────────────────────────────────────────


async def outreach_upsert_lead(
    ctx: Context,
    lead: dict,
    lead_id: int | str | None = None,
    expected_version: int | None = None,
    actor: str = "agent",
    patient_slug: str | None = None,
) -> str:
    """Create or update an outreach lead (an institution or person). Records only;
    Oncofiles never contacts anyone.

    Without ``lead_id`` and with an ``external_id`` not stored yet, a new lead is
    created (needs ``lead_type`` and ``institution`` or ``person``; ``stage``
    defaults to ``candidate``). With ``lead_id`` (or a stored ``external_id``)
    the lead is updated: pass ``expected_version`` = the lead's current
    ``version``; a mismatch answers ``{"error": "conflict", "current_version": n}``.
    Only the fields present in ``lead`` change; ``null`` clears one. The
    accepted fields are listed in the ``lead`` parameter.

    A contact counts as verified only with contact_verified_date AND a source:
    contact_source_url (a public page) or contact_source_gmail_message_id (the
    Gmail id of the received e-mail the contact came from); otherwise it is stored as
    ``needs_verification`` and
    returned as ``contact_unverified``, never as an address.

    Args:
        lead: The fields to set; work contacts only. Accepted: external_id
            (O-xx), institution, person, person_role, lead_type (trial_site |
            sponsor | manufacturer | expert | home_centre | second_opinion |
            tumor_board), country, city,
            distance_km, stage, close_reason (required for stage closed),
            waiting_on (caregiver | agent | response | trigger | nobody),
            match_score (0-100), score_diagnosis (0-30), score_molecular
            (0-25), score_evidence (0-20), score_availability (0-15),
            score_contact (0-10), why_fits, addressee_motivation, ask, channel
            (email | phone | web_form | letter | in_person | video_call |
            linkedin | other), contact, contact_source, contact_source_url,
            contact_source_gmail_message_id, contact_verified_date,
            trigger_type (study | signal | state),
            trigger_ref, trigger_text, next_step, next_step_date,
            draft_subject, draft_text, draft_lang, note, added_date,
            record_refs ({"document_ids": [...], "fact_codes": [...]}).
        lead_id: The lead to update (id or external id); omit to create.
        expected_version: Required for an update: the version you read.
        actor: Who acts: agent | dashboard | chat | operator (admin only).
        patient_slug: The patient (required for an admin caller).
    """
    db = _get_db(ctx)
    pid = await _patient(ctx, patient_slug)
    try:
        who = rules.actor(actor, is_admin=_is_admin_caller())
        current = None
        if lead_id is not None:
            current = await _find_lead(db, pid, lead_id)
            if current is None:
                return _not_found(lead_id)
        elif isinstance(lead, dict) and lead.get("external_id"):
            ext = rules.external_id("external_id", lead.get("external_id"))
            current = await db.outreach_lead_by_external(patient_id=pid, external_id=ext)
        values = rules.validate_lead(lead, partial=current is not None)
        warnings = rules.contact_warnings(values)
        await _check_refs(db, pid, values)
        if current is not None:
            answer = await _apply_update(db, pid, current, values, expected_version, who,
                                         "lead_updated")  # fmt: skip
            return _with_warnings(answer, warnings)
        values = rules.finish_lead(None, values)
        over = await write_limits.refusal(db, pid, "outreach_leads")
        if over:
            return _out(over)
        try:
            new_id = await db.outreach_insert_lead(
                patient_id=pid, values=values, actor=who, actor_hash=_who()
            )
        except sqlite3.IntegrityError:
            return _out({"error": "external_id_taken", "field": "external_id"})
    except OutreachError as exc:
        return _err(exc)
    row = await db.outreach_lead(patient_id=pid, lead_id=new_id)
    created = {"status": "created", "lead": rules.lead_view(row)}
    if warnings:
        created["warnings"] = warnings
    return _out(created)


def _with_warnings(answer: str, warnings: list[str]) -> str:
    """Add warning codes to a successful JSON answer (never to an error)."""
    if not warnings:
        return answer
    data = json.loads(answer)
    if "error" not in data:
        data["warnings"] = warnings
    return _out(data)


async def outreach_set_stage(
    ctx: Context,
    lead_id: int | str,
    stage: str,
    expected_version: int,
    waiting_on: str | None = None,
    next_step: str | None = None,
    next_step_date: str | None = None,
    close_reason: str | None = None,
    actor: str = "agent",
    patient_slug: str | None = None,
) -> str:
    """Move an outreach lead to another stage (optimistic locking).

    Stages: candidate | proposed (proposed for approval) | sent_waiting
    (sent, awaiting a reply) | replied | waiting_trigger (waiting for a
    trigger) | closed; their Slovak labels are in ``vocab.outreach_stage``.
    A lead is never deleted: close it
    with stage ``closed`` and a ``close_reason``. ``waiting_on``,
    ``next_step``, ``next_step_date`` and ``close_reason`` change only when
    given. A version mismatch answers ``{"error": "conflict", "current_version": n}``.

    Args:
        lead_id: The lead (id or external id).
        stage: The new stage.
        expected_version: The lead's version you read.
        waiting_on: caregiver | agent | response | trigger | nobody.
        next_step: The next step (text).
        next_step_date: ISO date of the next step.
        close_reason: Why the lead is closed (required for stage closed).
        actor: Who acts: agent | dashboard | chat | operator (admin only).
        patient_slug: The patient (required for an admin caller).
    """
    db = _get_db(ctx)
    pid = await _patient(ctx, patient_slug)
    try:
        who = rules.actor(actor, is_admin=_is_admin_caller())
        current = await _find_lead(db, pid, lead_id)
        if current is None:
            return _not_found(lead_id)
        data: dict[str, Any] = {"stage": stage}
        for key, value in (
            ("waiting_on", waiting_on),
            ("next_step", next_step),
            ("next_step_date", next_step_date),
            ("close_reason", close_reason),
        ):
            if value is not None:
                data[key] = value
        values = rules.validate_lead(data, partial=True)
        if not values.get("stage"):
            raise OutreachError("missing_field", "stage")
        return await _apply_update(db, pid, current, values, expected_version, who, "stage_set")
    except OutreachError as exc:
        return _err(exc)


async def outreach_add_message(
    ctx: Context,
    lead_id: int | str,
    message: dict,
    actor: str = "agent",
    patient_slug: str | None = None,
) -> str:
    """Record one message of a lead's communication history (Oncofiles never
    sends it). Idempotent: a message whose ``gmail_message_id`` (or
    ``external_id``) is already stored for this patient returns the stored row
    with ``status: exists``.

    Fields of ``message``: message_date (ISO date, required), direction (sent |
    received | internal, required), channel, sender, recipient, subject,
    summary, source_account (which mailbox it was found in), thread_url,
    thread_id, gmail_message_id, external_id (K-xx). Work contacts only; no
    clinical values in the summary.

    Args:
        lead_id: The lead (id or external id).
        message: The message fields (see above).
        actor: Who acts: agent | dashboard | chat | operator (admin only).
        patient_slug: The patient (required for an admin caller).
    """
    db = _get_db(ctx)
    pid = await _patient(ctx, patient_slug)
    try:
        who = rules.actor(actor, is_admin=_is_admin_caller())
        lead = await _find_lead(db, pid, lead_id)
        if lead is None:
            return _not_found(lead_id)
        values = rules.validate_message(message)
    except OutreachError as exc:
        return _err(exc)
    existing = await db.outreach_message_existing(
        patient_id=pid, gmail_message_id=values.get("gmail_message_id"),
        external_id=values.get("external_id"),
    )  # fmt: skip
    if existing is not None:
        return _out({"status": "exists", "message": rules.message_view(existing)})
    over = await write_limits.refusal(db, pid, "outreach_messages")
    if over:
        return _out(over)
    try:
        message_id = await db.outreach_insert_message(
            patient_id=pid, lead_id=lead["id"], values=values, actor=who, actor_hash=_who()
        )
    except sqlite3.IntegrityError:
        existing = await db.outreach_message_existing(
            patient_id=pid, gmail_message_id=values.get("gmail_message_id"),
            external_id=values.get("external_id"),
        )  # fmt: skip
        if existing is None:
            raise
        return _out({"status": "exists", "message": rules.message_view(existing)})
    stored = await db.outreach_message(patient_id=pid, message_id=message_id)
    return _out({"status": "created", "message": rules.message_view(stored)})


async def outreach_import(
    ctx: Context,
    leads: list[dict],
    messages: list[dict] | None = None,
    dry_run: bool = True,
    actor: str = "agent",
    patient_slug: str | None = None,
) -> str:
    """One-off import of existing outreach data, keeping the external ids
    (leads O-xx, messages K-xx). Dry run by default: validates everything and
    reports what would be created. Idempotent: a lead or message whose external
    id (or Gmail message id) is already stored is skipped, never overwritten
    (use outreach_upsert_lead to change a lead). A real run is all or nothing:
    any invalid item refuses the whole import.

    Each lead needs ``external_id`` plus the fields of ``outreach_upsert_lead``
    (``stage_at`` may carry the original stage time). Each message needs
    ``lead_external_id`` (the O-xx of its lead) plus the fields of
    ``outreach_add_message``.

    Args:
        leads: Lead objects (at most 200).
        messages: Message objects (at most 1000).
        dry_run: True (default) = validate and count only.
        actor: Who acts: agent | dashboard | chat | operator (admin only).
        patient_slug: The patient (required for an admin caller).
    """
    db = _get_db(ctx)
    pid = await _patient(ctx, patient_slug)
    messages = messages or []
    try:
        who = rules.actor(actor, is_admin=_is_admin_caller())
        if not isinstance(leads, list) or not isinstance(messages, list):
            raise OutreachError("invalid_value", "leads", "lists expected")
        if len(leads) > rules.IMPORT_MAX_LEADS or len(messages) > rules.IMPORT_MAX_MESSAGES:
            raise OutreachError("too_many", "leads",
                                f"max {rules.IMPORT_MAX_LEADS} leads, "
                                f"{rules.IMPORT_MAX_MESSAGES} messages")  # fmt: skip
    except OutreachError as exc:
        return _err(exc)

    errors: list[dict] = []
    new_leads: list[dict] = []
    skipped_leads: list[str] = []
    known_leads: set[str] = set()
    for i, item in enumerate(leads):
        try:
            if not isinstance(item, dict) or not item.get("external_id"):
                raise OutreachError("missing_field", "external_id")
            values = rules.validate_lead(item, partial=False)
            ext = values["external_id"]
            if ext in known_leads:
                raise OutreachError("duplicate", "external_id")
            known_leads.add(ext)
            await _check_refs(db, pid, values)
            values = rules.finish_lead(None, values)
        except OutreachError as exc:
            errors.append({"kind": "lead", "index": i, **exc.to_dict()})
            continue
        if await db.outreach_lead_by_external(patient_id=pid, external_id=ext):
            skipped_leads.append(ext)
        else:
            new_leads.append(values)

    new_messages: list[tuple[str, dict]] = []
    skipped_messages: list[str] = []
    seen_msgs: set[tuple[str, str]] = set()
    for i, item in enumerate(messages):
        try:
            if not isinstance(item, dict):
                raise OutreachError("invalid_value", "message", "object expected")
            body = dict(item)
            lead_ext = rules.external_id("lead_external_id", body.pop("lead_external_id", None))
            if not lead_ext:
                raise OutreachError("missing_field", "lead_external_id")
            values = rules.validate_message(body)
            if not values.get("external_id"):
                raise OutreachError("missing_field", "external_id")
            for key in ("external_id", "gmail_message_id"):
                if values.get(key):
                    if (key, values[key]) in seen_msgs:
                        raise OutreachError("duplicate", key)
                    seen_msgs.add((key, values[key]))
            if lead_ext not in known_leads and not await db.outreach_lead_by_external(
                patient_id=pid, external_id=lead_ext
            ):
                raise OutreachError("unknown_lead", "lead_external_id")
        except OutreachError as exc:
            errors.append({"kind": "message", "index": i, **exc.to_dict()})
            continue
        existing = await db.outreach_message_existing(
            patient_id=pid, gmail_message_id=values.get("gmail_message_id"),
            external_id=values["external_id"],
        )  # fmt: skip
        if existing is not None:
            skipped_messages.append(values["external_id"])
        else:
            new_messages.append((lead_ext, values))

    report = {
        "dry_run": bool(dry_run),
        "leads": {"new": [v["external_id"] for v in new_leads], "skipped_existing": skipped_leads},
        "messages": {
            "new": [v["external_id"] for _, v in new_messages],
            "skipped_existing": skipped_messages,
        },  # fmt: skip
        "errors": errors,
    }
    for kind, count in (("outreach_leads", len(new_leads)),
                        ("outreach_messages", len(new_messages))):  # fmt: skip
        over = count and await write_limits.refusal(db, pid, kind, adding=count)
        if over:
            return _out({"status": "refused", **over})
    if dry_run:
        return _out({"status": "dry_run", **report})
    if errors:
        return _out({"status": "refused", "error": "invalid_items", **report})
    try:
        inserted, message_ids = await db.outreach_import_rows(
            patient_id=pid, leads=new_leads, messages=new_messages, actor=who, actor_hash=_who()
        )
    except (sqlite3.IntegrityError, ValueError) as exc:
        logger.warning("outreach_import: refused (%s)", type(exc).__name__)
        return _out({"status": "refused", "error": "store_failed", **report})
    return _out({"status": "imported", "lead_ids": inserted, "message_count": len(message_ids),
                 **report})  # fmt: skip


def register(mcp):
    for fn in (outreach_list, outreach_get, outreach_due, outreach_summary):
        mcp.tool(annotations=READ)(fn)
    mcp.tool(annotations={**WRITE, "idempotentHint": False})(outreach_upsert_lead)
    mcp.tool(annotations={**WRITE, "idempotentHint": False})(outreach_set_stage)
    mcp.tool(annotations={**WRITE, "idempotentHint": True})(outreach_add_message)
    mcp.tool(annotations={**WRITE, "idempotentHint": True})(outreach_import)

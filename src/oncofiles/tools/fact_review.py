"""Human verification of facts (#636): verify_fact, correct_fact, unverify_fact.

A person reviewing a fact in Claude.ai (or any MCP client) confirms it, fixes
it, or takes a confirmation back. Facts a person verified or corrected are kept
by re-extraction (``replace_document_facts``) and count in statistics.

* The patient comes from ``_resolve_patient_id`` (token binding or an allowed
  ``patient_slug``); a fact of another patient is reported as not found.
* These tools write: no ``readOnlyHint``, ``destructiveHint`` false (a
  correction soft-deletes the old version, nothing is ever lost).
* Every call writes an ``activity_log`` row with ids and statuses only, never
  values, notes or reasons (those live in the patient-scoped audit/provenance).
* The acting person (``agent_user``) is ``user:<keyed email hash>`` for an
  OAuth caller (``secrets_keys.caller_email_hash``, HMAC-SHA256 of the
  normalised email, #590/#604), never the plaintext email; callers without an
  email are recorded by their kind of credential (``mcp-bearer:operator``,
  ``mcp-bearer:patient``, ``local``).
* #1388: the three review tools record the CHANNEL truthfully. Through MCP the
  call is made by an AI assistant acting for the signed-in person, so their
  agent is ``assistant:<client kind>:<keyed email hash | credential kind>``
  (``_review_agent``; client kind = ``persistent_oauth.caller_client_kind``:
  claude | chatgpt | loopback | bearer | stdio | other, else ``unknown``), the
  activity_log row carries ``actor: via_assistant`` + ``client_kind``, the
  Drive journal ``by`` is ``asst-…`` and the label says "via an AI assistant"
  (``fact_labels.review_channel``), never "by a person". The DB
  ``verification`` values stay ``verified`` / ``corrected``. The same agent is
  recorded by ``confirm_lesion_link`` (``lesion_link_reviews.decided_by``,
  journal ``by`` ``asst-…``) and the outreach tools (#1414).
* #1052: for a fact on a curated mirror row the review is also journaled into
  the source document's Drive sidecar (front-matter key ``fact_review``,
  ``curated/fact_review_journal.py``) through the ``fact_review_outbox``; the
  answer's ``drive_journal`` says ``written`` (in Drive now), ``pending``
  (queued: the patient's curated work is active or Drive is unreachable; the
  curated loop writes it when idle) or ``skipped``. Legacy rows: no key.
"""

from __future__ import annotations

import json
import logging
import time

from fastmcp import Context

from oncofiles import write_limits
from oncofiles.constants import SYSTEM_NO_PATIENT
from oncofiles.models import ActivityLogEntry
from oncofiles.secrets_keys import caller_email_hash
from oncofiles.tools._helpers import (
    _caller_email,
    _get_db,
    _is_admin_caller,
    _resolve_patient_id,
)

logger = logging.getLogger(__name__)

WRITE = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}
_FACT_KEYS = (
    "id", "fhir_id", "version_id", "code", "param", "occurred_at", "value_num", "value_text",
    "unit", "value_canonical", "unit_canonical", "flag", "verification", "source_document_id",
    "page_number", "evidence",
)  # fmt: skip


def _agent_user() -> str:
    """Who acts, for audit and provenance: never a plaintext email."""
    email = _caller_email().strip()
    if email:
        # No key (no MCP_BEARER_TOKEN, no override) -> no hash; still never the email.
        return f"user:{caller_email_hash(email) or 'unkeyed'}"
    try:
        from oncofiles.persistent_oauth import _verified_patient_id, caller_auth_method

        bound = _verified_patient_id.get()
        method = caller_auth_method()
    except Exception:
        bound, method = None, ""
    if method == "static_bearer":
        return "mcp-bearer:operator"
    if method == "patient_bearer":
        return "mcp-bearer:patient"
    if _is_admin_caller():
        return "mcp-bearer:operator"
    if bound:
        return "mcp-bearer:patient"
    return "local"


# activity_log ``actor`` of the review tools (#1388): an MCP call is made by an
# AI assistant on the signed-in person's behalf
ACTOR_VIA_ASSISTANT = "via_assistant"
# #1618: the fixed hint of an ``invalid_input`` answer (the exception text is never sent)
INVALID_INPUT_HINT = (
    "Check the arguments: a correction needs a reason and one of value_num or value_text "
    "(not both), unit or occurred_at (an ISO date)."
)
_CLIENT_KINDS = ("claude", "chatgpt", "loopback", "bearer", "stdio", "other")  # usage.CLIENT_KINDS


def _client_kind() -> str:
    """The verified MCP client kind of this call (a code), else ``unknown``."""
    try:
        from oncofiles.persistent_oauth import caller_client_kind

        kind = caller_client_kind()
    except Exception:
        kind = ""
    return kind if kind in _CLIENT_KINDS else "unknown"


def _review_agent() -> str:
    """The agent of a verify / unverify / correct made through MCP (#1388):
    ``assistant:<client kind>:<who>``, ``<who>`` = the keyed email hash or the
    credential kind of ``_agent_user`` (operator / patient / local, or
    ``unkeyed``). Never a plaintext email."""
    kind, _, who = _agent_user().partition(":")
    if kind == "local" and not who:
        who = "local"
    return f"assistant:{_client_kind()}:{who or 'unknown'}"


def _session_id(ctx: Context) -> str:
    try:
        return str(ctx.session_id or "") or "fact-review"
    except Exception:
        return "fact-review"


async def _log(ctx, db, *, pid, tool, inputs, outputs, status, started, channel=None) -> None:
    """One activity_log row per call; ids and statuses only. ``channel``
    (#1388): ``{"actor": "via_assistant", "client_kind": <code>}`` for the
    review tools, added to the output summary (codes only)."""
    if channel:
        outputs = {**outputs, **channel}
    if not pid:  # a refused patient: bounded like every call without a record
        keep, _ = write_limits.log_row(f"review:{_review_agent()}", failed=True)
        if not keep:
            return
    entry = ActivityLogEntry(
        patient_id=pid or SYSTEM_NO_PATIENT,
        session_id=_session_id(ctx),
        agent_id="mcp",
        tool_name=tool,
        input_summary=json.dumps(inputs, default=str),
        output_summary=json.dumps(outputs, default=str),
        duration_ms=int((time.monotonic() - started) * 1000),
        status=status,
        tags='["fact_review"]',
    )
    try:
        await db.insert_activity_log(entry)
    except Exception:  # the review itself is already committed and audited
        logger.exception("fact_review: activity_log write failed")


def _fact_view(row: dict | None) -> dict | None:
    return None if row is None else {k: row.get(k) for k in _FACT_KEYS}


async def _run(
    ctx,
    tool: str,
    fact_id,
    patient_slug,
    action,
    *,
    human_only=False,
    machine_only=False,
    texts: tuple = (),
) -> str:
    """Resolve the patient, run ``action(db, pid, agent)``, log the call.

    ``human_only`` (verify / correct, #1392): a fact an assistant entered
    (``fact_labels.is_assistant``) is never confirmed or corrected through an
    assistant; the answer is ``human_approval_required`` and nothing changes.

    ``machine_only`` (verify, #1618, maintainer decision 2026-12-23): an
    assistant may confirm only a fact the verifier already rated reliable
    (verification ``machine``). An ``unverified`` fact (handwriting, a visit
    transcript, an uncertain OCR line, the reasoning channel) answers
    ``human_approval_required`` and nothing changes; a person confirms it.
    """
    started = time.monotonic()
    db = _get_db(ctx)
    inputs = {"fact_id": fact_id if isinstance(fact_id, int) else str(fact_id)[:64]}
    channel = {"actor": ACTOR_VIA_ASSISTANT, "client_kind": _client_kind()}
    try:
        pid = await _resolve_patient_id(patient_slug, ctx)
    except ValueError:
        await _log(ctx, db, pid="", tool=tool, inputs=inputs, outputs={}, status="denied",
                   started=started, channel=channel)  # fmt: skip
        raise
    # before anything is read or logged here: the access log has the call already
    over = await write_limits.refusal(
        db, pid, "clinical_records", adding=0, texts=(fact_id, *texts)
    )
    if over:
        return json.dumps(over)
    if human_only:
        from oncofiles.fact_labels import is_assistant

        target = await db.find_reviewable_fact(fact_id, patient_id=pid)
        if target is not None and is_assistant(target.get("extracted_by")):
            await _log(ctx, db, pid=pid, tool=tool, inputs=inputs,
                       outputs={"error": "human_approval_required"}, status="denied",
                       started=started, channel=channel)  # fmt: skip
            return json.dumps(
                {
                    "error": "human_approval_required",  # human_only.HUMAN_APPROVAL_REQUIRED
                    "fact_id": fact_id,
                    "detail": (
                        "An assistant entered this record. An assistant cannot confirm or "
                        "correct it; it stays marked as entered by the assistant, not verified."
                    ),
                }
            )
        if machine_only and target is not None and target.get("verification") == "unverified":
            await _log(ctx, db, pid=pid, tool=tool, inputs=inputs,
                       outputs={"error": "human_approval_required"}, status="denied",
                       started=started, channel=channel)  # fmt: skip
            return json.dumps(
                {
                    "error": "human_approval_required",  # human_only.HUMAN_APPROVAL_REQUIRED
                    "fact_id": fact_id,
                    "detail": (
                        "This value is not machine-verified (for example handwriting, a "
                        "visit transcript or an uncertain reading). An assistant cannot "
                        "confirm it; a person confirms it against the source page."
                    ),
                }
            )
    agent = _review_agent()
    try:
        result = await action(db, pid, agent)
    except ValueError as exc:
        await _log(ctx, db, pid=pid, tool=tool, inputs=inputs, outputs={"error": "invalid"},
                   status="error", started=started, channel=channel)  # fmt: skip
        # #1618: a fixed hint and the exception class, never the exception text
        return json.dumps(
            {
                "error": "invalid_input",
                "error_type": type(exc).__name__,
                "detail": INVALID_INPUT_HINT,
                "fact_id": fact_id,
            }
        )
    status = result["status"]
    fact = result.get("fact")
    drive_journal = await _journal(db, pid, result, agent)
    outputs = {
        "status": status,
        "fact_id": fact["id"] if fact else None,
        "old_fact_id": result["old"]["id"] if result.get("old") else None,
        "provenance_id": result.get("provenance_id"),
    }
    if drive_journal is not None:
        outputs["drive_journal"] = drive_journal
    if result.get("drive_journal_reason"):
        outputs["drive_journal_reason"] = result["drive_journal_reason"]
    await _log(ctx, db, pid=pid, tool=tool, inputs=inputs, outputs=outputs,
               status="ok" if status != "not_found" else "not_found", started=started,
               channel=channel)  # fmt: skip
    if status == "not_found":
        return json.dumps({"error": "not_found", "fact_id": fact_id})
    out = {"status": status, "fact": _fact_view(fact)}
    if result.get("old"):
        out["previous_version"] = _fact_view(result["old"])
    if result.get("provenance_id") is not None:
        out["provenance_id"] = result["provenance_id"]
    if drive_journal is not None:
        out["drive_journal"] = drive_journal
    if result.get("drive_journal_reason"):
        out["drive_journal_reason"] = result["drive_journal_reason"]
    return json.dumps(out, ensure_ascii=False, default=str)


async def _journal(db, pid: str, result: dict, agent: str) -> str | None:
    """#1052: journal a committed review into the fact's curated sidecar.

    None for a fact on a legacy (non-curated) row: nothing changes there.
    ``written`` / ``pending`` / ``skipped`` otherwise (see
    ``tools.curated.journal_fact_review``). Never raises: the DB change is
    already committed; a failure before the outbox row exists is ``failed``.
    """
    if result.get("status") not in ("verified", "unverified", "corrected"):
        return None
    try:
        from oncofiles.tools.curated import journal_fact_review

        return await journal_fact_review(db, pid, result, agent)
    except Exception as exc:
        logger.warning("fact_review: Drive journal not queued (%s)", type(exc).__name__)
        return "failed"


async def _journal_lesion(db, pid: str, review_id: int, agent: str) -> str | None:
    """#1108: journal a committed lesion link decision into the later lesion's
    curated sidecar. None when that document has no curated sidecar (DB only);
    ``written`` / ``pending`` / ``skipped`` otherwise; ``failed`` when even the
    outbox row could not be written. Never raises: the decision is committed."""
    try:
        from oncofiles.tools.curated import journal_lesion_link_review

        return await journal_lesion_link_review(db, pid, review_id, agent)
    except Exception as exc:
        logger.warning("confirm_lesion_link: Drive journal not queued (%s)", type(exc).__name__)
        return "failed"


async def verify_fact(
    ctx: Context,
    fact_id: int | str,
    patient_slug: str | None = None,
    note: str | None = None,
) -> str:
    """Confirm that a fact matches its source document (sets verification='verified').

    It records a person's check of the value against the original (``document_detail``
    or ``view_document`` shows the source page and the evidence line). Verified
    facts are kept on re-extraction and count in statistics. A corrected fact is
    already human-entered and is left as is. A fact an assistant entered
    (``method`` assistant) is never verified through an assistant, and neither
    is a fact that is not machine-verified (``verification`` unverified): the
    answer is ``human_approval_required`` and nothing changes.

    Args:
        fact_id: The fact's integer id (``id`` in fact_series / document_detail),
            or its stable ``fhir_id``.
        patient_slug: Explicit patient; defaults to the caller's bound patient.
        note: Optional short note for the audit trail (e.g. "checked p.2").
    """

    async def action(db, pid, agent):
        return await db.verify_fact(fact_id, patient_id=pid, agent_user=agent, note=note)

    return await _run(
        ctx,
        "verify_fact",
        fact_id,
        patient_slug,
        action,
        human_only=True,
        machine_only=True,
        texts=(note,),
    )


async def unverify_fact(
    ctx: Context,
    fact_id: int | str,
    patient_slug: str | None = None,
    note: str | None = None,
) -> str:
    """Take back a verification: the fact returns to its state before ``verify_fact``.

    A wrong value is changed by ``correct_fact``, not here. Corrected facts
    cannot be unverified (only corrected again).

    Args:
        fact_id: The fact's integer id or its stable ``fhir_id``.
        patient_slug: Explicit patient; defaults to the caller's bound patient.
        note: Optional short note for the audit trail.
    """

    async def action(db, pid, agent):
        return await db.unverify_fact(fact_id, patient_id=pid, agent_user=agent, note=note)

    return await _run(ctx, "unverify_fact", fact_id, patient_slug, action, texts=(note,))


async def correct_fact(
    ctx: Context,
    fact_id: int | str,
    reason: str,
    value_num: float | None = None,
    value_text: str | None = None,
    unit: str | None = None,
    occurred_at: str | None = None,
    patient_slug: str | None = None,
) -> str:
    """Correct a fact's value, unit or date. Never edits in place.

    The old version is soft-deleted (kept in the audit trail) and a new version
    is created with verification='corrected', the next version_id, the same
    stable id and the same source document, page and evidence line. Give
    ``value_num`` OR ``value_text`` (or neither, to fix only unit/date). A fact
    an assistant entered (``method`` assistant) is never corrected through an
    assistant: the answer is ``human_approval_required`` and nothing changes.

    Args:
        fact_id: The fact's integer id or its stable ``fhir_id``.
        reason: Why the value is wrong (required, stored in the audit trail).
        value_num: Corrected numeric value.
        value_text: Corrected text value (e.g. "negative").
        unit: Corrected unit as printed.
        occurred_at: Corrected sample/event date, ISO (YYYY-MM-DD or datetime).
        patient_slug: Explicit patient; defaults to the caller's bound patient.
    """

    async def action(db, pid, agent):
        return await db.correct_fact(
            fact_id, patient_id=pid, agent_user=agent, reason=reason, value_num=value_num,
            value_text=value_text, unit=unit, occurred_at=occurred_at,
        )  # fmt: skip

    return await _run(
        ctx, "correct_fact", fact_id, patient_slug, action, human_only=True,
        texts=(reason, value_text, unit, occurred_at),
    )  # fmt: skip


async def confirm_lesion_link(
    ctx: Context,
    link_id: str,
    confirm: bool,
    patient_slug: str | None = None,
) -> str:
    """Confirm or reject that two lesions of different imaging examinations are the same.

    ``link_id`` comes from a lesion's ``lesion_links`` in ``imaging_overview``
    or ``dashboard_feed``. It records a person's decision after comparing the
    two reports (or the images): a candidate (``identity_not_printed``) is never the same
    lesion until confirmed. ``confirm=true`` joins the two lesions into one
    ``lesion_track_id``; ``confirm=false`` rejects the link (also a machine
    link, whose identity the reports print). The latest decision wins; the
    earlier one is kept in the history. Nothing is merged or deleted, and a
    confirmation that would put two lesions of one examination into one track
    is refused (``conflict``). Stored in the database and, when the later
    lesion's document is in a curated folder, journaled into its Drive sidecar
    (``drive_journal``: written, or pending until the patient's curated work is
    idle), so a rebuild of the records keeps the decision.

    Args:
        link_id: The link's id (``lesion_links[].link_id``).
        confirm: True = the same lesion, False = a different lesion.
        patient_slug: Explicit patient; defaults to the caller's bound patient.
    """
    from oncofiles import lesion_links
    from oncofiles.tools.clinical_facts import _imaging_ranking, _lesion_resolved

    started = time.monotonic()
    db = _get_db(ctx)
    tool = "confirm_lesion_link"
    decision = lesion_links.CONFIRMED if confirm else lesion_links.REJECTED
    inputs = {"link_id": str(link_id)[:64], "decision": decision}
    try:
        pid = await _resolve_patient_id(patient_slug, ctx)
    except ValueError:
        await _log(ctx, db, pid="", tool=tool, inputs=inputs, outputs={}, status="denied",
                   started=started)  # fmt: skip
        raise

    async def resolved_now():
        ranking, _rows, _ = await _imaging_ranking(db, pid)
        ids = await db.fact_ids_for_rows(patient_id=pid, row_ids=sorted(_rows))
        return await _lesion_resolved(db, pid, ranking, ids)

    resolved = await resolved_now()
    link = resolved.by_id.get(str(link_id))
    if link is None:
        await _log(ctx, db, pid=pid, tool=tool, inputs=inputs, outputs={"status": "not_found"},
                   status="not_found", started=started)  # fmt: skip
        return json.dumps({"error": "not_found", "link_id": link_id})
    drive_journal = None
    if link.status == decision:
        status = f"already_{decision}"
    elif confirm and lesion_links.would_conflict(resolved, link):
        await _log(ctx, db, pid=pid, tool=tool, inputs=inputs, outputs={"status": "conflict"},
                   status="error", started=started)  # fmt: skip
        return json.dumps({
            "error": "conflict", "link_id": link_id,
            "detail": "the track would hold two lesions of one examination",
        })  # fmt: skip
    else:
        over = await write_limits.refusal(db, pid, "lesion_link_reviews")
        if over:
            return json.dumps({**over, "link_id": link_id})
        try:
            review_id = await db.record_lesion_link_review(
                patient_id=pid, link_uuid=link.link_id, earlier_key=link.earlier.key,
                later_key=link.later.key, earlier_fact_uuid=link.earlier.fact_id,
                later_fact_uuid=link.later.fact_id, earlier_document_id=link.earlier.document_id,
                later_document_id=link.later.document_id, decision=decision,
                proposed_as=link.rule, match_reason=link.match_reason, decided_by=_review_agent(),
                supersede_ids=[i for i in link.review_ids if i is not None],
            )  # fmt: skip
        except ValueError as exc:
            logger.warning("confirm_lesion_link: refused (%s)", type(exc).__name__)
            await _log(ctx, db, pid=pid, tool=tool, inputs=inputs, outputs={"error": "invalid"},
                       status="error", started=started)  # fmt: skip
            return json.dumps({"error": "invalid_input", "link_id": link_id})
        status = decision
        drive_journal = await _journal_lesion(db, pid, review_id, _review_agent())
        resolved = await resolved_now()
        link = resolved.by_id.get(link.link_id, link)
    track = resolved.track_of.get(link.later.row_id)
    await _log(ctx, db, pid=pid, tool=tool, inputs=inputs,
               outputs={"status": status, "rule": link.rule, "tracked": bool(track)},
               status="ok", started=started)  # fmt: skip
    out = {"status": status, "link": link.view(),
           "stored": "db_only" if drive_journal is None else "db_and_drive_journal"}  # fmt: skip
    if drive_journal is not None:
        out["drive_journal"] = drive_journal
    if track:
        out["lesion_track_id"] = track
    return json.dumps(out, ensure_ascii=False)


def register(mcp):
    mcp.tool(annotations={**WRITE, "idempotentHint": True})(verify_fact)
    mcp.tool(annotations={**WRITE, "idempotentHint": True})(unverify_fact)
    mcp.tool(annotations={**WRITE, "idempotentHint": False})(correct_fact)
    mcp.tool(annotations={**WRITE, "idempotentHint": True})(confirm_lesion_link)

"""Operator backfill of assistant-entered rows written before #1387 (#1554).

Before #1387 the user tool ``add_clinical_record`` stored what an AI
assistant typed as ``verification = 'machine'`` with ``extracted_by`` NULL
and no source document, so such a row counts like a fact read from a printed
page. ``assistant_rows_backfill`` finds exactly those rows of ONE patient
(``machine``, ``extracted_by IS NULL``, ``source_document_id IS NULL``) and,
on a real run, sets them ``unverified`` with the metadata reason
``assistant_entered_before_1387`` plus one ``clinical_record_audit`` row
each. One batch per call (at most 500 rows, one commit); ``remaining`` says
whether to call again. Values are never changed and nothing is deleted.
Admin only, ``patient_slug`` required, never scheduled, never a startup
migration. Counts only in answers and logs.
"""

from __future__ import annotations

import json
import logging

from fastmcp import Context

from oncofiles.database._verification import PRE_1387_ASSISTANT_REASON
from oncofiles.secrets_keys import caller_email_hash
from oncofiles.tools._helpers import (
    _caller_email,
    _get_db,
    _require_admin_or_raise,
    _resolve_patient_id,
)

logger = logging.getLogger(__name__)

TOOL_NAME = "assistant_rows_backfill"
BATCH_MAX = 500
AGENT_USER = "operator:assistant_rows_backfill (#1554)"


async def _audit(db, pid: str, out: dict, *, caller_hash: str | None) -> None:
    from oncofiles.models import ActivityLogEntry

    try:
        await db.insert_activity_log(
            ActivityLogEntry(
                patient_id=pid,
                session_id="assistant-rows-backfill",
                agent_id="mcp",
                tool_name=TOOL_NAME,
                input_summary=json.dumps(
                    {
                        "caller_email_hash": caller_hash,
                        "dry_run": False,
                        "batch_size": out.get("batch_size"),
                    }  # fmt: skip
                ),
                output_summary=json.dumps(
                    {k: out.get(k) for k in ("changed", "remaining", "result")}
                ),
                duration_ms=0,
                status="ok",
                tags='["assistant_rows","1554"]',
            )
        )
    except Exception:
        logger.exception("could not write the activity_log row for an assistant rows backfill")


async def assistant_rows_backfill_for(
    db, pid: str, *, dry_run: bool = True, batch_size: int = BATCH_MAX,
    caller_hash: str | None = None,
) -> dict:  # fmt: skip
    """Plan (dry run) or apply ONE batch for one patient; counts only."""
    from oncofiles.tools.curated import patient_work_reason

    try:
        size = int(batch_size)
    except (TypeError, ValueError):
        return {"error": "invalid_value", "param": "batch_size"}
    if size < 1:
        return {"error": "invalid_value", "param": "batch_size"}
    size = min(size, BATCH_MAX)
    total = await db.count_pre_1387_assistant_rows(patient_id=pid)
    out: dict = {"dry_run": dry_run, "reason_code": PRE_1387_ASSISTANT_REASON,
                 "batch_size": size, "matching": total}  # fmt: skip
    if dry_run:
        out["would_change"] = min(total, size)
        out["remaining"] = total
        out["result"] = "previewed"
        return out
    if reason := patient_work_reason(pid):
        return {**out, "error": "busy", "busy_reason": reason}
    changed = await db.unverify_pre_1387_assistant_rows(
        patient_id=pid, agent_user=AGENT_USER, batch_size=size
    )
    out["changed"] = changed
    out["remaining"] = await db.count_pre_1387_assistant_rows(patient_id=pid)
    out["result"] = "unverified"
    logger.info("assistant rows backfill %s: changed=%d remaining=%d", pid[:8], changed,
                out["remaining"])  # fmt: skip
    await _audit(db, pid, out, caller_hash=caller_hash)
    return out


async def assistant_rows_backfill(
    ctx: Context,
    patient_slug: str | None = None,
    dry_run: bool = True,
    batch_size: int = BATCH_MAX,
) -> str:
    """ADMIN: mark assistant-entered facts written before #1387 as unverified.

    Targets the patient's clinical records with verification ``machine``, no
    ``extracted_by`` and no source document (what ``add_clinical_record``
    stored before #1387). Dry run (default): counts only, nothing written. A
    real run (dry_run=false) changes at most ``batch_size`` rows (at most 500,
    one commit) to ``unverified`` with reason ``assistant_entered_before_1387``
    and an audit row each, and returns ``remaining`` (call again until zero).
    Refused while any curated run or job of the patient is active. Values are
    never changed, nothing is deleted. ``patient_slug`` is required.
    """
    try:
        _require_admin_or_raise(TOOL_NAME)
    except ValueError:
        return json.dumps({"error": "forbidden"})
    if not (patient_slug or "").strip():
        return json.dumps({"error": "patient_slug_required"})
    pid = await _resolve_patient_id(patient_slug, ctx)
    out = await assistant_rows_backfill_for(
        _get_db(ctx), pid, dry_run=bool(dry_run), batch_size=batch_size,
        caller_hash=caller_email_hash(_caller_email()),
    )  # fmt: skip
    return json.dumps(out, ensure_ascii=False)


def register(mcp):
    # admin, user-invoked (#1554): a state change only (machine -> unverified),
    # never a delete; dry run by default, never scheduled
    mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": False,
                          "openWorldHint": False})(assistant_rows_backfill)  # fmt: skip

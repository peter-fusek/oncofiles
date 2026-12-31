"""The dashboard card of assistant rules: a person confirms what an assistant wrote.

A rule written through MCP (``agent_rules_upsert`` / ``agent_rules_import``)
is only proposed. It is served to other sessions as a rule after the
caregiver confirmed its current text here; a dismissed one is archived
(nothing is deleted). Only the dashboard route calls ``decide``: no MCP tool
can confirm a rule (``human_only``).
"""

from __future__ import annotations

import json
import logging

from oncofiles import care_workspace as rules

logger = logging.getLogger(__name__)

AREA = "agent_rules"
ACTIONS = ("confirm", "dismiss")


def _view(row: dict) -> dict:
    keep = ("id", "section", "title", "text", "valid_from", "version", "updated_at",
            "updated_channel", "confirmed")  # fmt: skip
    view = rules.rule_view(row)
    return {k: view.get(k) for k in keep}


async def pending(db, patient_id: str) -> dict:
    rows = await db.care_rows(
        area=AREA, patient_id=patient_id, statuses=("active",), limit=rules.LIST_MAX
    )
    return {
        "rules": [_view(r) for r in rows if rules.rule_confirmed(r)],
        "proposed": [_view(r) for r in rows if not rules.rule_confirmed(r)],
    }


async def decide(
    db, patient_id: str, *, rule_id: int, expected_version: int, action: str, caller_hash: str
) -> dict:
    """``confirmed`` | ``dismissed`` | ``already`` (confirmed or archived
    before) | ``conflict`` (+ ``current_version``) | ``not_found``."""
    row = await db.care_by_id(area=AREA, patient_id=patient_id, item_id=rule_id)
    if row is None:
        return {"status": "not_found"}
    if row["version"] != expected_version:
        return {"status": "conflict", "current_version": row["version"]}
    agent = f"dashboard:{caller_hash[:12]}"
    if row.get("status") != "active" or (action == "confirm" and rules.rule_confirmed(row)):
        status = "already"
    elif action == "confirm":
        done = await db.care_confirm_rule(
            patient_id=patient_id, item_id=rule_id, expected_version=expected_version,
            actor_hash=agent,
        )  # fmt: skip
        status = "confirmed" if done else "conflict"
    else:
        new_version = await db.care_update(
            area=AREA, patient_id=patient_id, item_id=rule_id,
            expected_version=expected_version, actor="dashboard", actor_hash=agent,
            values={"status": "archived", "archive_reason": rules.DISMISS_REASON},
            action="archived",
        )  # fmt: skip
        status = "dismissed" if new_version is not None else "conflict"
    if status == "conflict":  # changed between the read and the write
        row = await db.care_by_id(area=AREA, patient_id=patient_id, item_id=rule_id)
        return {"status": "conflict", "current_version": (row or {}).get("version")}
    await _audit(db, patient_id, rule_id, action, status, caller_hash)
    return {"status": status}


async def _audit(db, patient_id, rule_id, action, status, caller_hash) -> None:
    from oncofiles.models import ActivityLogEntry

    try:
        await db.insert_activity_log(
            ActivityLogEntry(
                patient_id=patient_id,
                session_id="dashboard",
                agent_id="dashboard",
                tool_name="agent_rule_decide",
                input_summary=json.dumps({"rule_id": rule_id, "action": action}),
                output_summary=json.dumps({"status": status}),
                caller_email_hash=caller_hash or None,
            )
        )
    except Exception as exc:  # noqa: BLE001 - the audit never changes the answer
        logger.warning("agent rule decide: audit row failed (%s)", type(exc).__name__)

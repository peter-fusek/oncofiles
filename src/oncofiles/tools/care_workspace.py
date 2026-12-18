"""Care workspace tools (#1496), area one: agent rules.

The working data of a patient's dashboard, kept in Oncofiles with the outreach
mechanics (#1175); rules in ``oncofiles.care_workspace``, tables of migration
138.

* **Patient scope.** Every tool resolves the patient through
  ``_resolve_patient_id`` (caregiver ACL, #497); an admin must pass
  ``patient_slug``. An item of another patient is ``not_found``.
* **Writers.** Only the patient's caregiver: the write tools are not viewer
  tools (``sharing.VIEWER_TOOLS``), so a viewer and a read-only key never
  reach them. ``agent_rules`` (read) is open to every connection of the patient.
* **Optimistic locking.** An item carries ``version``; an update must pass
  ``expected_version``; a mismatch answers ``conflict`` + ``current_version``
  with nothing written.
* **No deletion** (#734): a rule is archived (``status: archived`` + a reason).
* **Audit.** Every write leaves a ``care_events`` row: area, action, the
  caller's ``actor`` label (agent | dashboard | chat), the verified agent
  (``fact_review._review_agent``, #1414), the version and the changed field
  NAMES. Reads show the verified channel (``updated_channel``), never the
  stored agent value.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from fastmcp import Context

from oncofiles import care_workspace as rules
from oncofiles.care_workspace import CareError
from oncofiles.tools._helpers import _get_db, _is_admin_caller, _resolve_patient_id

READ = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
        "openWorldHint": False}  # fmt: skip
WRITE = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}

CARE_READ_TOOLS = frozenset({"agent_rules"})
CARE_WRITE_TOOLS = frozenset({"agent_rules_import", "agent_rules_upsert"})


def _out(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False)


async def _patient(ctx: Context, patient_slug: str | None) -> str:
    if _is_admin_caller() and not patient_slug:
        raise ValueError(
            "Admin callers must pass patient_slug=<slug>: the care workspace is per patient "
            "and has no implicit admin scope."
        )
    return await _resolve_patient_id(patient_slug, ctx)


def _who() -> str:
    """The verified agent of this call (#1414), as the fact review tools record it."""
    from oncofiles.tools.fact_review import _review_agent

    return _review_agent()


async def agent_rules(
    ctx: Context, include_archived: bool = False, patient_slug: str | None = None
) -> str:
    """The agent rules of this patient: how an assistant should work with this
    patient's record (written by the caregiver). Read them at the start of a
    conversation about this patient and follow them. Ordered by section and
    order. Read-only.

    Args:
        include_archived: Also list archived rules (with their reason).
        patient_slug: The patient (required for an admin caller).
    """
    db = _get_db(ctx)
    pid = await _patient(ctx, patient_slug)
    rows = await db.agent_rules_rows(
        patient_id=pid, include_archived=include_archived, limit=rules.LIST_MAX
    )
    return _out({"rules": [rules.rule_view(r) for r in rows], "count": len(rows)})


async def agent_rules_upsert(
    ctx: Context,
    item: dict,
    expected_version: int | None = None,
    actor: str = "agent",
    patient_slug: str | None = None,
) -> str:
    """Create or update one agent rule of this patient, by its ``external_id``.

    An ``external_id`` not stored yet creates the rule (``text`` required).
    A stored one is updated: pass ``expected_version`` = the rule's current
    ``version``; a mismatch answers ``{"error": "conflict", "current_version": n}``
    and nothing changes. Only the fields present in ``item`` change; ``null``
    clears one. To retire a rule set ``status: "archived"`` with an
    ``archive_reason``; nothing is ever deleted.

    Args:
        item: external_id ([a-z0-9._-], 1-64, kept exactly as given), section,
            order (integer), title, text (the rule, at most 4000 characters),
            valid_from (ISO date), status (active | archived), archive_reason.
            Never a birth number or a date of birth.
        expected_version: Required for an update: the version you read.
        actor: Who acts: agent | dashboard | chat.
        patient_slug: The patient (required for an admin caller).
    """
    db = _get_db(ctx)
    pid = await _patient(ctx, patient_slug)
    try:
        who = rules.actor(actor)
        ext = rules.external_id(item.get("external_id") if isinstance(item, dict) else None)
        current = await db.agent_rule_by_external(patient_id=pid, external_id=ext)
        values = rules.validate_rule(item, partial=current is not None)
        if current is None:
            if expected_version is not None:
                return _out({"error": "not_found", "external_id": ext})
            values = rules.finish_rule(None, values)
            try:
                await db.insert_agent_rule(
                    patient_id=pid, values=values, actor=who, actor_hash=_who()
                )
            except sqlite3.IntegrityError:
                return _out({"error": "external_id_taken", "field": "external_id"})
            row = await db.agent_rule_by_external(patient_id=pid, external_id=ext)
            return _out({"created": True, "rule": rules.rule_view(row)})
        if expected_version is None:
            return _out({"error": "expected_version_required",
                         "current_version": current["version"]})  # fmt: skip
        if isinstance(expected_version, bool) or not isinstance(expected_version, int):
            raise CareError("invalid_value", "expected_version", "integer")
        if expected_version != current["version"]:
            return _out({"error": "conflict", "current_version": current["version"]})
        changes = {k: v for k, v in values.items()
                   if k != "external_id" and current.get(k) != v}  # fmt: skip
        changes = rules.finish_rule(current, changes)
        if not changes:
            return _out({"updated": False, "rule": rules.rule_view(current)})
        archiving = changes.get("status") == "archived" and current.get("status") != "archived"
        new_version = await db.update_agent_rule(
            patient_id=pid, rule_id=current["id"], expected_version=expected_version,
            values=changes, actor=who, actor_hash=_who(),
            action="archived" if archiving else "updated",
        )  # fmt: skip
        if new_version is None:
            row = await db.agent_rule_by_external(patient_id=pid, external_id=ext)
            return _out({"error": "conflict", "current_version": (row or {}).get("version")})
    except CareError as exc:
        return _out(exc.to_dict())
    row = await db.agent_rule_by_external(patient_id=pid, external_id=ext)
    return _out({"updated": True, "rule": rules.rule_view(row)})


async def agent_rules_import(
    ctx: Context,
    items: list[dict],
    dry_run: bool = True,
    actor: str = "agent",
    patient_slug: str | None = None,
) -> str:
    """Import this patient's agent rules (a one-off move from a dashboard file).

    All or nothing: every item is checked first; one invalid item refuses the
    whole import and nothing is written. Idempotent: an item whose
    ``external_id`` is already stored is skipped (change it with
    ``agent_rules_upsert``). ``dry_run`` (default) only reports what would
    happen.

    Args:
        items: At most 500 rules, each as in ``agent_rules_upsert``'s item.
        dry_run: Report only (default); false writes.
        actor: Who acts: agent | dashboard | chat.
        patient_slug: The patient (required for an admin caller).
    """
    db = _get_db(ctx)
    pid = await _patient(ctx, patient_slug)
    try:
        who = rules.actor(actor)
        if not isinstance(items, list):
            raise CareError("invalid_value", "items", "list expected")
        if len(items) > rules.IMPORT_MAX_ITEMS:
            raise CareError("too_many", "items", f"max {rules.IMPORT_MAX_ITEMS}")
        stored = await db.agent_rule_external_ids(patient_id=pid)
        seen: set[str] = set()
        new: list[dict] = []
        skipped = 0
        for n, item in enumerate(items):
            try:
                values = rules.finish_rule(None, rules.validate_rule(item, partial=False))
            except CareError as exc:
                return _out({**exc.to_dict(), "index": n})
            ext = values["external_id"]
            if ext in seen:
                return _out({"error": "duplicate", "field": "external_id", "index": n})
            seen.add(ext)
            if ext in stored:
                skipped += 1
                continue
            new.append(values)
    except CareError as exc:
        return _out(exc.to_dict())
    report = {"dry_run": dry_run, "would_create" if dry_run else "created": len(new),
              "skipped_existing": skipped}  # fmt: skip
    if dry_run or not new:
        return _out(report)
    try:
        await db.import_agent_rules(patient_id=pid, rules=new, actor=who, actor_hash=_who())
    except sqlite3.IntegrityError:
        return _out({"error": "external_id_taken", "field": "external_id"})
    return _out(report)


def register(mcp):
    mcp.tool(annotations=READ)(agent_rules)
    mcp.tool(annotations={**WRITE, "idempotentHint": False})(agent_rules_upsert)
    mcp.tool(annotations={**WRITE, "idempotentHint": True})(agent_rules_import)

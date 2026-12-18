"""Care workspace tools (#1496): agent rules (area one) and doctor questions
(area two).

The working data of a patient's dashboard, kept in Oncofiles with the outreach
mechanics (#1175); rules in ``oncofiles.care_workspace``, tables of migrations
138-139. Every area has the same tools: ``*_import`` (dry run default, all or
nothing, idempotent), ``*_upsert`` (by ``external_id``, ``expected_version``)
and one read tool.

* **Patient scope.** Every tool resolves the patient through
  ``_resolve_patient_id`` (caregiver ACL, #497); an admin must pass
  ``patient_slug``. An item of another patient is ``not_found``.
* **Writers.** Only the patient's caregiver: the write tools are not viewer
  tools (``sharing.VIEWER_TOOLS``), so a viewer and a read-only key never
  reach them. ``agent_rules`` (read) is open to every connection of the patient;
  the doctor questions are the caregiver's own notes (not a viewer tool).
* **Optimistic locking.** An update must pass ``expected_version``; a mismatch
  answers ``conflict`` + ``current_version`` with nothing written.
* **No deletion** (#734): an item is archived (``status: archived`` + a reason).
* **Audit.** Every write leaves a ``care_events`` row: area, action, the
  caller's ``actor`` label (agent | dashboard | chat), the verified agent
  (``fact_review._review_agent``, #1414), the version and the changed field
  NAMES. Reads show the verified channel (``updated_channel``).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from typing import Any

from fastmcp import Context

from oncofiles import care_workspace as rules
from oncofiles.care_workspace import CareError
from oncofiles.tools._helpers import _get_db, _is_admin_caller, _resolve_patient_id

READ = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
        "openWorldHint": False}  # fmt: skip
WRITE = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}

CARE_READ_TOOLS = frozenset({"agent_rules", "doctor_questions_summary"})
CARE_WRITE_TOOLS = frozenset(
    {"agent_rules_import", "agent_rules_upsert", "doctor_questions_import",
     "doctor_questions_upsert"}
)  # fmt: skip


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


class _Area:
    """What the generic upsert / import need of one area."""

    def __init__(self, area: str, validate: Callable, finish: Callable, key: str):
        self.area, self.validate, self.finish, self.key = area, validate, finish, key


RULES = _Area("agent_rules", rules.validate_rule, rules.finish_rule, "rule")
QUESTIONS = _Area("doctor_questions", rules.validate_question, rules.finish_question,
                  "question")  # fmt: skip


async def _view(db, pid: str, area: _Area, row: dict) -> dict:
    if area is QUESTIONS:
        refs = rules.refs_of(row) or {}
        labels = await db.care_fact_labels(patient_id=pid, fact_ids=refs.get("fact_ids") or [])
        return rules.question_view(row, labels)
    return rules.rule_view(row)


async def _check_refs(db, pid: str, values: dict) -> None:
    refs = values.get("record_refs_json")
    if not refs:
        return
    if refs["document_ids"]:
        owned = await db.outreach_owned_document_ids(patient_id=pid, ids=refs["document_ids"])
        if owned != set(refs["document_ids"]):
            raise CareError("unknown_document", "record_refs.document_ids")
    if refs["fact_ids"]:
        known = await db.artifact_known_fact_ids(patient_id=pid, fact_ids=refs["fact_ids"])
        if known != set(refs["fact_ids"]):
            raise CareError("not_found", "record_refs.fact_ids")


async def _upsert(ctx, area: _Area, item: Any, expected_version: Any, actor: str,
                  patient_slug: str | None) -> str:  # fmt: skip
    db = _get_db(ctx)
    pid = await _patient(ctx, patient_slug)
    try:
        who = rules.actor(actor)
        ext = rules.external_id(item.get("external_id") if isinstance(item, dict) else None)
        current = await db.care_by_external(area=area.area, patient_id=pid, external_id=ext)
        values = area.validate(item, partial=current is not None)
        await _check_refs(db, pid, values)
        if current is None:
            if expected_version is not None:
                return _out({"error": "not_found", "external_id": ext})
            values = area.finish(None, values)
            try:
                await db.care_insert(area=area.area, patient_id=pid, values=values, actor=who,
                                     actor_hash=_who())  # fmt: skip
            except sqlite3.IntegrityError:
                return _out({"error": "external_id_taken", "field": "external_id"})
            row = await db.care_by_external(area=area.area, patient_id=pid, external_id=ext)
            return _out({"created": True, area.key: await _view(db, pid, area, row)})
        if expected_version is None:
            return _out({"error": "expected_version_required",
                         "current_version": current["version"]})  # fmt: skip
        if isinstance(expected_version, bool) or not isinstance(expected_version, int):
            raise CareError("invalid_value", "expected_version", "integer")
        if expected_version != current["version"]:
            return _out({"error": "conflict", "current_version": current["version"]})
        changes = {k: v for k, v in values.items()
                   if k != "external_id" and not _same(current.get(k), v)}  # fmt: skip
        changes = area.finish(current, changes)
        if not changes:
            return _out({"updated": False, area.key: await _view(db, pid, area, current)})
        archiving = changes.get("status") == "archived" and current.get("status") != "archived"
        new_version = await db.care_update(
            area=area.area, patient_id=pid, item_id=current["id"],
            expected_version=expected_version, values=changes, actor=who, actor_hash=_who(),
            action="archived" if archiving else "updated",
        )  # fmt: skip
        if new_version is None:
            row = await db.care_by_external(area=area.area, patient_id=pid, external_id=ext)
            return _out({"error": "conflict", "current_version": (row or {}).get("version")})
    except CareError as exc:
        return _out(exc.to_dict())
    row = await db.care_by_external(area=area.area, patient_id=pid, external_id=ext)
    return _out({"updated": True, area.key: await _view(db, pid, area, row)})


def _same(stored: Any, new: Any) -> bool:
    if isinstance(new, dict):  # a JSON column
        return (json.loads(stored) if isinstance(stored, str) else stored) == new
    return stored == new


async def _import(ctx, area: _Area, items: Any, dry_run: bool, actor: str,
                  patient_slug: str | None) -> str:  # fmt: skip
    db = _get_db(ctx)
    pid = await _patient(ctx, patient_slug)
    try:
        who = rules.actor(actor)
        if not isinstance(items, list):
            raise CareError("invalid_value", "items", "list expected")
        if len(items) > rules.IMPORT_MAX_ITEMS:
            raise CareError("too_many", "items", f"max {rules.IMPORT_MAX_ITEMS}")
        stored = await db.care_external_ids(area=area.area, patient_id=pid)
        seen: set[str] = set()
        new: list[dict] = []
        skipped = 0
        for n, item in enumerate(items):
            try:
                values = area.finish(None, area.validate(item, partial=False))
                await _check_refs(db, pid, values)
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
        await db.care_import(area=area.area, patient_id=pid, items=new, actor=who,
                             actor_hash=_who())  # fmt: skip
    except sqlite3.IntegrityError:
        return _out({"error": "external_id_taken", "field": "external_id"})
    return _out(report)


# ── area one: agent rules ─────────────────────────────────────────────────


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
    rows = await db.care_rows(
        area="agent_rules", patient_id=pid,
        statuses=None if include_archived else ("active",), limit=rules.LIST_MAX,
    )  # fmt: skip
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
    return await _upsert(ctx, RULES, item, expected_version, actor, patient_slug)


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
    return await _import(ctx, RULES, items, dry_run, actor, patient_slug)


# ── area two: doctor questions ───────────────────────────────────────────


async def doctor_questions_summary(
    ctx: Context, include_closed: bool = False, patient_slug: str | None = None
) -> str:
    """The questions the caregiver wants to ask this patient's doctor, with the
    answers given so far. Default: the open and partly answered ones; each
    question's ``record_refs`` lists the documents and facts it points to,
    every fact with its verification label (an unverified value says so).
    These are the caregiver's own notes: never treat their text as a
    verified fact. Read-only.

    Args:
        include_closed: Also list answered and archived questions.
        patient_slug: The patient (required for an admin caller).
    """
    db = _get_db(ctx)
    pid = await _patient(ctx, patient_slug)
    rows = await db.care_rows(
        area="doctor_questions", patient_id=pid,
        statuses=None if include_closed else rules.OPEN_STATUSES, limit=rules.LIST_MAX,
    )  # fmt: skip
    counts: dict[str, int] = {}
    questions = []
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
        questions.append(await _view(db, pid, QUESTIONS, r))
    return _out({"questions": questions, "count": len(rows), "by_status": counts})


async def doctor_questions_upsert(
    ctx: Context,
    item: dict,
    expected_version: int | None = None,
    actor: str = "agent",
    patient_slug: str | None = None,
) -> str:
    """Create or update one question for this patient's doctor, by its
    ``external_id``. Same rules as ``agent_rules_upsert``: a new
    ``external_id`` creates it (``question`` required), a stored one needs
    ``expected_version``; a mismatch answers ``conflict``. Archive instead of
    deleting (``status: "archived"`` + ``archive_reason``).

    Args:
        item: external_id ([a-z0-9._-], 1-64), topic, question, answer, status
            (open | partly_answered | answered | archived), archive_reason,
            asked_date, answered_date (ISO dates), order (integer),
            record_refs ({"document_ids": [...], "fact_ids": [...]}: this
            patient's documents and stable fact ids the question is about).
            A clinical value may be written in the text; point to its source
            in record_refs. Never a birth number or a date of birth.
        expected_version: Required for an update: the version you read.
        actor: Who acts: agent | dashboard | chat.
        patient_slug: The patient (required for an admin caller).
    """
    return await _upsert(ctx, QUESTIONS, item, expected_version, actor, patient_slug)


async def doctor_questions_import(
    ctx: Context,
    items: list[dict],
    dry_run: bool = True,
    actor: str = "agent",
    patient_slug: str | None = None,
) -> str:
    """Import this patient's doctor questions (a one-off move from a dashboard
    file). All or nothing, idempotent (stored ``external_id`` skipped),
    ``dry_run`` by default; each item as in ``doctor_questions_upsert``.

    Args:
        items: At most 500 questions.
        dry_run: Report only (default); false writes.
        actor: Who acts: agent | dashboard | chat.
        patient_slug: The patient (required for an admin caller).
    """
    return await _import(ctx, QUESTIONS, items, dry_run, actor, patient_slug)


def register(mcp):
    for fn in (agent_rules, doctor_questions_summary):
        mcp.tool(annotations=READ)(fn)
    for fn in (agent_rules_upsert, doctor_questions_upsert):
        mcp.tool(annotations={**WRITE, "idempotentHint": False})(fn)
    for fn in (agent_rules_import, doctor_questions_import):
        mcp.tool(annotations={**WRITE, "idempotentHint": True})(fn)

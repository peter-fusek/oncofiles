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
from oncofiles import write_limits
from oncofiles.care_workspace import CareError
from oncofiles.tools._helpers import _get_db, _is_admin_caller, _resolve_patient_id

READ = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
        "openWorldHint": False}  # fmt: skip
WRITE = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}

CARE_READ_TOOLS = frozenset(
    {"agent_rules", "doctor_questions_summary", "care_options_summary", "care_signals_summary"}
)
CARE_WRITE_TOOLS = frozenset(
    {"agent_rules_import", "agent_rules_upsert", "doctor_questions_import",
     "doctor_questions_upsert", "care_options_import", "care_options_upsert",
     "care_runs_import", "care_runs_upsert", "care_signals_import", "care_signals_upsert",
     "care_sources_import", "care_sources_upsert"}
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
RUNS = _Area("care_runs", rules.validate_run, rules.finish_run, "run")
OPTIONS = _Area("care_options", rules.validate_option, rules.finish_option, "option")
SOURCES = _Area("care_sources", rules.validate_source, rules.finish_source, "source")
SIGNALS = _Area("care_signals", rules.validate_signal, rules.finish_signal, "signal")
QUESTIONS = _Area("doctor_questions", rules.validate_question, rules.finish_question,
                  "question")  # fmt: skip


async def _externals(db, pid: str, area: str) -> dict[int, str]:
    rows = await db.care_rows(area=area, patient_id=pid, limit=rules.LIST_MAX)
    return {r["id"]: r["external_id"] for r in rows}


async def _run_externals(db, pid: str) -> dict[int, str]:
    return await _externals(db, pid, "care_runs")


async def _view(db, pid: str, area: _Area, row: dict) -> dict:
    if area is RUNS:
        return rules.run_view(row)
    if area is SOURCES:
        return rules.source_view(row)
    if area is SIGNALS:
        return rules.signal_view(row, await _externals(db, pid, "care_sources"))
    if area is OPTIONS:
        return rules.option_view(row, await _run_externals(db, pid))
    if area is QUESTIONS:
        refs = rules.refs_of(row) or {}
        labels = await db.care_fact_labels(patient_id=pid, fact_ids=refs.get("fact_ids") or [])
        return rules.question_view(row, labels)
    return rules.rule_view(row)


async def _check_refs(db, pid: str, values: dict) -> None:
    # an option's run / a signal's source: its external id -> this patient's row id
    for column, area, field in (("run_id", "care_runs", "run"),
                                ("source_id", "care_sources", "source")):  # fmt: skip
        ref = values.get(column)
        if isinstance(ref, str):
            found = await db.care_ids_by_external(area=area, patient_id=pid, external_ids=[ref])
            if ref not in found:
                raise CareError("not_found", field)
            values[column] = found[ref]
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
            over = await write_limits.refusal(db, pid, area.area)
            if over:
                return _out(over)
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
        over = await write_limits.refusal(db, pid, area.area, adding=0)
        if over:
            return _out(over)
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
    if not new:
        return _out(report)
    over = await write_limits.refusal(db, pid, area.area, adding=len(new))
    if over:
        return _out(over)
    if dry_run:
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
    """The caregiver's own notes on how they want an assistant to work with this
    patient's record (their stated preferences, stored as data). Ordered by
    section and order. Read-only.

    ``rules`` holds the rules a person confirmed. A rule written through
    ``agent_rules_upsert`` / ``agent_rules_import`` is only proposed until the
    caregiver confirms it on the dashboard; the caregiver's own connection
    sees those under ``proposed`` (with ``proposed_note``) and, with
    ``include_archived``, the ones never confirmed under ``dismissed``; nobody
    else gets either.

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
    return _out(rules_answer(rows, caregiver=_caregiver_view(pid)))


def _caregiver_view(pid: str) -> bool:
    """Proposed rules are shown only to the caregiver's own connection: never
    to a viewer of this patient or a read-only builder key."""
    from oncofiles.persistent_oauth import builder_key_for_caller, viewer_grants_for_caller

    return pid not in viewer_grants_for_caller() and builder_key_for_caller() is None


def rules_answer(rows: list[dict], *, caregiver: bool) -> dict:
    """``rules`` = the rules a person confirmed (archived ones when asked
    for). An unconfirmed row is never a rule, whatever its status: the
    caregiver's own connection gets the active ones under ``proposed`` and the
    archived ones under ``dismissed``; nobody else gets either."""
    kept = [r for r in rows if rules.rule_confirmed(r)]
    out: dict = {"rules": [rules.rule_view(r) for r in kept], "count": len(kept)}
    if not caregiver:
        return out
    unconfirmed = [r for r in rows if not rules.rule_confirmed(r)]
    proposed = [r for r in unconfirmed if r.get("status") == "active"]
    dismissed = [r for r in unconfirmed if r.get("status") != "active"]
    if proposed:
        out["proposed"] = [rules.rule_view(r) for r in proposed]
        out["proposed_note"] = rules.PROPOSED_NOTE
    if dismissed:
        out["dismissed"] = [rules.rule_view(r) for r in dismissed]
    return out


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

    A new rule, and a rule whose text, title, section or valid-from day
    changed, is stored as proposed (``confirmed: false``): it counts as a
    rule only after the caregiver confirms it on the dashboard.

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
    happen. Imported rules are stored as proposed until the caregiver confirms
    them on the dashboard.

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
    These are the caregiver's own notes, not verified facts. Read-only.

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


# ── area three: care options + search runs ───────────────────────────────


async def care_options_summary(
    ctx: Context, include_archived: bool = False, patient_slug: str | None = None
) -> str:
    """The care options considered for this patient (studies, drugs, tests),
    grouped by verdict (recommended, watch, unsuitable; archived on request),
    and the search runs that found them, newest first. These are the
    caregiver's and the agent's notes, not medical advice; each option names
    its own source. Read-only.

    Args:
        include_archived: Also list archived options and runs (with their reason).
        patient_slug: The patient (required for an admin caller).
    """
    db = _get_db(ctx)
    pid = await _patient(ctx, patient_slug)
    externals = await _run_externals(db, pid)
    options = await db.care_rows(
        area="care_options", patient_id=pid,
        statuses=None if include_archived else rules.LIVE_VERDICTS, limit=rules.LIST_MAX,
    )  # fmt: skip
    runs = await db.care_rows(
        area="care_runs", patient_id=pid,
        statuses=None if include_archived else ("active",), limit=rules.LIST_MAX,
    )  # fmt: skip
    by_verdict: dict[str, list[dict]] = {}
    for row in options:
        by_verdict.setdefault(row["verdict"], []).append(rules.option_view(row, externals))
    return _out({"options": by_verdict, "count": len(options),
                 "runs": [rules.run_view(r) for r in runs]})  # fmt: skip


async def care_options_upsert(
    ctx: Context,
    item: dict,
    expected_version: int | None = None,
    actor: str = "agent",
    patient_slug: str | None = None,
) -> str:
    """Create or update one care option (a study, drug or test considered for
    this patient), by its ``external_id``. Same mechanics as
    ``agent_rules_upsert`` (``expected_version``, ``conflict``, archive instead
    of delete). Write rule: ``recommended`` / ``watch`` only for phase_class
    phase3 | standard | registered; an ``early`` option only ``archived`` with
    an ``archive_reason`` (else ``verdict_not_allowed``).

    Args:
        item: external_id ([a-z0-9._-], 1-64), kind (study | drug | test),
            title, identifier (e.g. an NCT number), phase_class (phase3 |
            standard | registered | early | other), verdict (recommended |
            watch | unsuitable | archived), verdict_reason, archive_reason,
            source_url, note, run (the external id of the search run that
            found it), order. Never a birth number or a date of birth.
        expected_version: Required for an update: the version you read.
        actor: Who acts: agent | dashboard | chat.
        patient_slug: The patient (required for an admin caller).
    """
    return await _upsert(ctx, OPTIONS, item, expected_version, actor, patient_slug)


async def care_options_import(
    ctx: Context,
    items: list[dict],
    dry_run: bool = True,
    actor: str = "agent",
    patient_slug: str | None = None,
) -> str:
    """Import this patient's care options (a one-off move from a dashboard
    file). All or nothing, idempotent, ``dry_run`` by default; each item as in
    ``care_options_upsert``. Import the search runs first (``care_runs_import``)
    when the options name them.

    Args:
        items: At most 500 options.
        dry_run: Report only (default); false writes.
        actor: Who acts: agent | dashboard | chat.
        patient_slug: The patient (required for an admin caller).
    """
    return await _import(ctx, OPTIONS, items, dry_run, actor, patient_slug)


async def care_runs_upsert(
    ctx: Context,
    item: dict,
    expected_version: int | None = None,
    actor: str = "agent",
    patient_slug: str | None = None,
) -> str:
    """Create or update one search run for this patient's care options, by its
    ``external_id`` (same mechanics as ``agent_rules_upsert``).

    Args:
        item: external_id ([a-z0-9._-], 1-64), run_date (ISO date), scope,
            query, sources, summary, status (active | archived), archive_reason.
        expected_version: Required for an update: the version you read.
        actor: Who acts: agent | dashboard | chat.
        patient_slug: The patient (required for an admin caller).
    """
    return await _upsert(ctx, RUNS, item, expected_version, actor, patient_slug)


async def care_runs_import(
    ctx: Context,
    items: list[dict],
    dry_run: bool = True,
    actor: str = "agent",
    patient_slug: str | None = None,
) -> str:
    """Import this patient's search runs (all or nothing, idempotent,
    ``dry_run`` by default); each item as in ``care_runs_upsert``.

    Args:
        items: At most 500 runs.
        dry_run: Report only (default); false writes.
        actor: Who acts: agent | dashboard | chat.
        patient_slug: The patient (required for an admin caller).
    """
    return await _import(ctx, RUNS, items, dry_run, actor, patient_slug)


# ── area four: signals + sources ─────────────────────────────────────────


async def care_signals_summary(
    ctx: Context, include_archived: bool = False, patient_slug: str | None = None
) -> str:
    """The signals noted for this patient (a news item, a study update or a
    publication that may matter), newest first, grouped by verdict (fits,
    does_not_fit; archived on request), and the sources watched for them. The
    caregiver's and the agent's notes, not medical advice; each signal names
    its own source. Read-only.

    Args:
        include_archived: Also list archived signals and sources.
        patient_slug: The patient (required for an admin caller).
    """
    db = _get_db(ctx)
    pid = await _patient(ctx, patient_slug)
    externals = await _externals(db, pid, "care_sources")
    signals = await db.care_rows(
        area="care_signals", patient_id=pid,
        statuses=None if include_archived else rules.LIVE_SIGNAL_VERDICTS, limit=rules.LIST_MAX,
    )  # fmt: skip
    sources = await db.care_rows(
        area="care_sources", patient_id=pid,
        statuses=None if include_archived else ("active",), limit=rules.LIST_MAX,
    )  # fmt: skip
    by_verdict: dict[str, list[dict]] = {}
    for row in signals:
        by_verdict.setdefault(row["verdict"], []).append(rules.signal_view(row, externals))
    return _out({"signals": by_verdict, "count": len(signals),
                 "sources": [rules.source_view(r) for r in sources]})  # fmt: skip


async def care_signals_upsert(
    ctx: Context,
    item: dict,
    expected_version: int | None = None,
    actor: str = "agent",
    patient_slug: str | None = None,
) -> str:
    """Create or update one signal for this patient, by its ``external_id``
    (same mechanics as ``agent_rules_upsert``; archive instead of delete).

    Args:
        item: external_id ([a-z0-9._-], 1-64), title, summary, signal_date
            (ISO date), url, source (the external id of a watched source),
            verdict (fits | does_not_fit | archived), verdict_reason,
            archive_reason. Never a birth number or a date of birth.
        expected_version: Required for an update: the version you read.
        actor: Who acts: agent | dashboard | chat.
        patient_slug: The patient (required for an admin caller).
    """
    return await _upsert(ctx, SIGNALS, item, expected_version, actor, patient_slug)


async def care_signals_import(
    ctx: Context,
    items: list[dict],
    dry_run: bool = True,
    actor: str = "agent",
    patient_slug: str | None = None,
) -> str:
    """Import this patient's signals (all or nothing, idempotent, ``dry_run``
    by default); each item as in ``care_signals_upsert``. Import the sources
    first (``care_sources_import``) when the signals name them.

    Args:
        items: At most 500 signals.
        dry_run: Report only (default); false writes.
        actor: Who acts: agent | dashboard | chat.
        patient_slug: The patient (required for an admin caller).
    """
    return await _import(ctx, SIGNALS, items, dry_run, actor, patient_slug)


async def care_sources_upsert(
    ctx: Context,
    item: dict,
    expected_version: int | None = None,
    actor: str = "agent",
    patient_slug: str | None = None,
) -> str:
    """Create or update one watched source for this patient's signals, by its
    ``external_id`` (same mechanics as ``agent_rules_upsert``).

    Args:
        item: external_id ([a-z0-9._-], 1-64), name, url, scope, note,
            last_checked (ISO date), status (active | archived), archive_reason.
        expected_version: Required for an update: the version you read.
        actor: Who acts: agent | dashboard | chat.
        patient_slug: The patient (required for an admin caller).
    """
    return await _upsert(ctx, SOURCES, item, expected_version, actor, patient_slug)


async def care_sources_import(
    ctx: Context,
    items: list[dict],
    dry_run: bool = True,
    actor: str = "agent",
    patient_slug: str | None = None,
) -> str:
    """Import this patient's watched sources (all or nothing, idempotent,
    ``dry_run`` by default); each item as in ``care_sources_upsert``.

    Args:
        items: At most 500 sources.
        dry_run: Report only (default); false writes.
        actor: Who acts: agent | dashboard | chat.
        patient_slug: The patient (required for an admin caller).
    """
    return await _import(ctx, SOURCES, items, dry_run, actor, patient_slug)


def register(mcp):
    for fn in (agent_rules, doctor_questions_summary, care_options_summary,
               care_signals_summary):  # fmt: skip
        mcp.tool(annotations=READ)(fn)
    for fn in (agent_rules_upsert, doctor_questions_upsert, care_options_upsert,
               care_runs_upsert, care_signals_upsert, care_sources_upsert):  # fmt: skip
        mcp.tool(annotations={**WRITE, "idempotentHint": False})(fn)
    for fn in (agent_rules_import, doctor_questions_import, care_options_import,
               care_runs_import, care_signals_import, care_sources_import):  # fmt: skip
        mcp.tool(annotations={**WRITE, "idempotentHint": True})(fn)

"""The dashboard card "Waiting for your confirmation" (#1562, epic #1552).

A health fact an AI assistant saved from a conversation (``chat_statements``,
``chat_store``) stays "said in a conversation, not verified" until the
record's owner decides on it here, one item per request:

* **confirm**: ``chat_store.set_confirmation(state="confirmed")``;
* **correct**: value (with its unit) and / or date only, tidied by
  ``chat_tidy.tidy_correction`` (the save's own value and date rules) and
  validated again by the store (``_validate``: code, canonical unit,
  plausible range, date);
* **dismiss**: ``state="dismissed"`` (the derived fact is removed).

Every decision goes through the store's own API with channel ``dashboard``
(``chat_store.CONFIRMED_CHANNELS``) and agent ``dashboard:<keyed caller hash
prefix>`` (a person, ``fact_labels.review_channel``). Any listed caregiver
of the record may decide (``caregiver_email``; never an admin's read-only
view, the operator or a viewer). The decision is first checked by
:func:`prepare` (no write), then needs a step-up (``step_up``: a fresh Google
sign-in in this browser, bound by a server nonce to this one decision), then
:func:`apply` writes it. Only that route writes the ``dashboard`` channel, so
a ``dashboard`` confirmation always passed a step-up (recorded in the route's
``activity_log`` row). The step-up proves a fresh Google sign-in of the
session's account for this decision; it does not prove a person is at the
keyboard against software that controls the whole browser.

:func:`pending` lists the active, undecided statements of one record, newest
first, at most :data:`PENDING_MAX` (``omitted`` counts the rest): structured
fields, the code's sk / en name, the assistant's client kind, the day it was
saved, how the unit is known, flags, and for a value that differs from a
printed one the printed value with its document link (the store's own
``document_relation`` / ``document_record_id``; nothing recomputed here).
The sealed quote (``said_span``) is never returned; the name as said is
returned only for an uncoded statement (the item has no other name), the same
text ``health_record_summary`` already gives the owner, sanitised by
``health_facts.clean_text``.

Administrative events (#1674: a sick leave, a benefit decision …) wait in the
same list, with ``admin`` = what happened and the two dates; ``correct`` then
takes ``valid_from`` / ``valid_until``. The same step-up, nonce and routes.
Events the local model read from documents (``admin_suggestions``) wait here
too, with ``document`` = the printed words, the documents and, when the event
contradicts the record, the periods before and after. They are not part of the
record until the person confirms.

Gating follows the MCP tools exactly (:func:`hidden`): ``HEALTH_FACTS_ENABLED``
off, or ``HEALTH_FACTS_ALLOWED_EMAILS`` set without the session's account =
the app's unknown-path 404. Logs carry codes and counts only.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

from oncofiles import admin_events, admin_suggestions, chat_store, chat_tidy
from oncofiles import health_facts as hf
from oncofiles.chat_store import ChatStoreError

logger = logging.getLogger(__name__)

PENDING_MAX = 50
NAME_MAX = 80
ACTIONS = ("confirm", "correct", "dismiss")
CORRECTION_FIELDS = ("value", "unit", "date")
ADMIN_CORRECTION_FIELDS = ("valid_from", "valid_until")
_STATE_OF = {"confirm": "confirmed", "correct": "corrected", "dismiss": "dismissed"}
_VALUE_KEYS = ("value_num", "value_text", "value_comparator", "unit_canonical")


class CardError(Exception):
    """A refused decision: ``code`` (the answer's ``error``), ``status`` (HTTP),
    optionally ``field`` and ``current_version``."""

    def __init__(self, code: str, status: int = 400, **extra):
        super().__init__(code)
        self.code, self.status, self.extra = code, status, extra

    def body(self) -> dict:
        return {"error": self.code, **{k: v for k, v in self.extra.items() if v is not None}}


def hidden(email: str | None) -> bool:
    """True while the card does not exist for this caller (the MCP tools' gate)."""
    if not hf.enabled():
        return True
    if not hf.allowed_emails():
        return False
    return not hf.account_allowed(email)


# ── the list ───────────────────────────────────────────────────────────────


def _flags(row: dict) -> list[str]:
    out = []
    if row.get("unit_source") == "inferred":
        out.append("unit_inferred")
    if row.get("document_relation") == chat_store.DIFFERS_FROM_DOCUMENT:
        out.append("differs_from_document")
    if row.get("date_source") == "assistant_resolved":
        out.append("date_resolved_by_assistant")
    if not row.get("effective_date"):
        out.append("no_date")
    return out


async def _conflict(db, patient_id: str, row: dict) -> dict | None:
    from oncofiles import source_refs

    if row.get("document_relation") != chat_store.DIFFERS_FROM_DOCUMENT:
        return None
    record_id = row.get("document_record_id")
    if not record_id:
        return None
    printed = await db.chat_printed_source(patient_id=patient_id, record_id=int(record_id))
    if printed is None:
        return None
    doc_id = printed["source_document_id"]
    docs = await source_refs.document_rows(db, patient_id, [doc_id])
    canonical = printed.get("value_canonical")
    return {
        "document_id": doc_id,
        "page": printed.get("page_number"),
        "value_num": canonical if canonical is not None else printed.get("value_num"),
        "value_text": hf.clean_text(printed.get("value_text"), NAME_MAX),
        "value_comparator": printed.get("value_comparator"),
        "unit": printed.get("unit_canonical") or printed.get("unit"),
        "dashboard_url": source_refs.dashboard_url(doc_id, printed.get("page_number")),
        "source_ref": source_refs.build(
            docs.get(int(doc_id)), document_id=doc_id, page=printed.get("page_number")
        ),
    }


def _label(code_row: dict | None) -> dict | None:
    if not code_row:
        return None
    sk, en = code_row.get("name_sk"), code_row.get("name_en")
    if not sk and not en:
        return None
    return {"sk": sk or en, "en": en or sk}


async def _item(db, patient_id: str, row: dict, codes: dict[str, dict]) -> dict:
    code = row.get("code")
    name = None
    if not code:
        text, _unreadable = chat_store.open_text(row, patient_id)
        text = text or {}
        name = hf.clean_text(text.get("name_as_said") or text.get("symptom"), NAME_MAX)
    return {
        "statement_id": row["statement_uuid"],
        "version": row["version"],
        "kind": row["kind"],
        "code": code,
        "label": _label(codes.get(code or "")),
        "name_as_said": name,
        "value_num": row.get("value_num"),
        "value_text": hf.clean_text(row.get("value_text"), NAME_MAX),
        "value_comparator": row.get("value_comparator"),
        "unit": row.get("unit_canonical"),
        "date": row.get("effective_date"),
        "date_precision": row.get("date_precision"),
        "date_source": row.get("date_source"),
        "client_kind": row.get("client_kind") or "other",
        "saved_day": (row.get("created_at") or "")[:10] or None,
        "unit_source": row.get("unit_source") or ("said" if row.get("unit_canonical") else None),
        "flags": _flags(row),
        "conflict": await _conflict(db, patient_id, row),
    }


def _admin_flags(row: dict) -> list[str]:
    """What the person must know before deciding: a date the assistant worked
    out rather than heard, or no date at all."""
    try:
        sources = json.loads(row["date_sources_json"]) or {}
    except ValueError:
        sources = {}
    out = ["date_resolved_by_assistant"] if "assistant_resolved" in sources.values() else []
    if not any(row[k] for k in admin_events.DATE_FIELDS):
        out.append("no_date")
    return out


def _admin_item(row: dict, patient_id: str) -> dict:
    text = admin_events.open_text(row, patient_id) or {}
    return {
        "statement_id": row["event_uuid"],
        "version": row["version"],
        "kind": row["kind"],
        "admin": {
            "action": row["action"],
            "event_date": row["event_date"],
            "valid_from": row["valid_from"],
            "valid_until": row["valid_until"],
            "issued_by": hf.clean_text(text.get("issued_by"), NAME_MAX),
            "document_form": row["document_form"],
        },
        "client_kind": row.get("client_kind") or "other",
        "saved_day": str(row["created_at"])[:10],
        "flags": _admin_flags(row),
        "conflict": None,
    }


async def pending(db, patient_id: str) -> dict:
    """The record's undecided statements, newest first (see the module doc)."""
    rows = await db.chat_statements_of_patient(patient_id=patient_id)
    waiting = [
        r for r in rows if r.get("status") == "active" and r.get("confirmation_state") == "none"
    ]
    waiting += [
        r for r in await db.admin_event_rows(patient_id=patient_id)
        if r["verification"] == "unverified"
    ]  # fmt: skip
    waiting.sort(key=lambda r: (r.get("created_at") or "", r["id"]), reverse=True)
    printed = await admin_suggestions.pending(db, patient_id)
    codes = {r["code"]: r for r in await db.fact_code_vocabulary()}
    items = [
        _admin_item(r, patient_id) if "event_uuid" in r else await _item(db, patient_id, r, codes)
        for r in waiting[:PENDING_MAX]
    ]
    items = [*printed, *items]
    total = len(printed) + len(waiting)
    return {"items": items[:PENDING_MAX], "omitted": max(0, total - PENDING_MAX)}


# ── a decision ─────────────────────────────────────────────────────────────


def check_request(body: dict) -> tuple[str, str, dict | None, int | None]:
    """(statement_id, action, corrections, expected_version) of a decision
    body, else :class:`CardError` 400. Corrections only for ``correct``, only
    ``value`` / ``unit`` / ``date`` as strings."""
    statement_id = body.get("statement_id")
    if not isinstance(statement_id, str) or not statement_id or len(statement_id) > 64:
        raise CardError("bad_request", field="statement_id")
    action = body.get("action")
    if action not in ACTIONS:
        raise CardError("bad_request", field="action")
    version = body.get("expected_version")
    if version is not None and (isinstance(version, bool) or not isinstance(version, int)):
        raise CardError("bad_request", field="expected_version")
    corrections = body.get("corrections")
    if action != "correct":
        if corrections is not None:
            raise CardError("bad_request", field="corrections")
        return statement_id, action, None, version
    if not isinstance(corrections, dict) or not corrections:
        raise CardError("bad_request", field="corrections")
    for key, value in corrections.items():
        if key not in CORRECTION_FIELDS + ADMIN_CORRECTION_FIELDS:
            raise CardError("bad_request", field="corrections")
        if value is not None and not isinstance(value, str):
            raise CardError("bad_request", field=key)
    return statement_id, action, corrections, version


async def _correction(db, patient_id: str, stmt: dict, corrections: dict) -> dict:
    from oncofiles.tools.health_facts import _tidy_context

    ctx = await _tidy_context(db, patient_id)
    code_row = None
    if stmt.get("code"):
        code_row = next(
            (r for r in await db.fact_code_vocabulary() if r["code"] == stmt["code"]), None
        )
    tidied = chat_tidy.tidy_correction(
        kind=stmt["kind"],
        code_row=code_row,
        value=corrections.get("value"),
        unit=corrections.get("unit"),
        when_iso=corrections.get("date"),
        ctx=ctx,
    )
    if tidied.outcome != chat_tidy.OUTCOME_TIDIED:
        field = {"value_as_said": "value", "unit_as_said": "unit", "when_iso": "date"}.get(
            tidied.field or "", tidied.field
        )
        raise CardError(tidied.reason or "invalid_input", field=field)
    out: dict = {}
    if (corrections.get("value") or "").strip():
        out.update({k: getattr(tidied, k) for k in _VALUE_KEYS})
    if (corrections.get("date") or "").strip():
        out.update(effective_date=tidied.effective_date, date_precision=tidied.date_precision)
    if not out:
        raise CardError("bad_request", field="corrections")
    return out


@dataclass(frozen=True)
class Prepared:
    """A decision checked before any step-up (so a typo costs no Google
    sign-in): the live undecided statement, its stored version, the action,
    the validated correction (store fields) and the digest of the corrections
    as the person typed them (part of the step-up binding)."""

    statement_id: str
    version: int
    action: str
    correction: dict | None
    corrections_digest: str
    admin_row: dict | None = None  # an administrative event (#1674)
    suggested: bool = False  # ... read from a document, not in the record yet


async def prepare(
    db,
    patient_id: str,
    *,
    statement_id: str,
    action: str,
    corrections: dict | None,
    expected_version: int | None,
) -> Prepared:
    """Look the statement up and validate the decision; writes nothing.
    A foreign / unknown / retracted statement = ``not_found`` (404); one
    already decided = ``already_decided`` (409); another stored version =
    ``conflict`` (409, ``current_version``); a bad correction = 400."""
    from oncofiles import step_up

    stmt = await db.chat_statement_by_uuid(patient_id=patient_id, statement_uuid=statement_id)
    if stmt is None:
        return await _prepare_admin(
            db, patient_id, statement_id, action, corrections, expected_version
        )
    if stmt.get("status") != "active":
        raise CardError("not_found", 404)
    if corrections and set(corrections) - set(CORRECTION_FIELDS):
        raise CardError("bad_request", field="corrections")
    if stmt.get("confirmation_state") != "none":
        raise CardError("already_decided", 409)
    if expected_version is not None and stmt["version"] != expected_version:
        raise CardError("conflict", 409, current_version=stmt["version"])
    correction = await _correction(db, patient_id, stmt, corrections) if corrections else None
    return Prepared(
        statement_id=statement_id,
        version=int(stmt["version"]),
        action=action,
        correction=correction,
        corrections_digest=step_up.corrections_digest(corrections),
    )


async def _prepare_admin(
    db, patient_id: str, event_uuid: str, action: str, corrections: dict | None,
    expected_version: int | None,
) -> Prepared:  # fmt: skip
    from oncofiles import step_up
    from oncofiles.tools.health_facts import _tidy_context

    row = await db.admin_event_by_uuid(patient_id=patient_id, event_uuid=event_uuid)
    suggested = False
    if row is None:
        row = await db.admin_suggestion_by_uuid(patient_id=patient_id, suggestion_uuid=event_uuid)
        suggested = row is not None
    if row is None or (not suggested and row["status"] != "active"):
        raise CardError("not_found", 404)
    if row["state"] != "open" if suggested else row["verification"] != "unverified":
        raise CardError("already_decided", 409)
    if suggested and not await admin_suggestions.still_offered(db, patient_id, row):
        raise CardError("not_found", 404)
    if expected_version is not None and row["version"] != expected_version:
        raise CardError("conflict", 409, current_version=row["version"])
    dates = None
    if corrections:
        if set(corrections) - set(ADMIN_CORRECTION_FIELDS):
            raise CardError("bad_request", field="corrections")
        dates = admin_events.corrected_dates(row, corrections, await _tidy_context(db, patient_id))
        if dates is None:
            raise CardError("invalid_period")
        if all(dates[k] == row[k] for k in dates):
            raise CardError("bad_request", field="corrections")
    return Prepared(
        statement_id=event_uuid,
        version=int(row["version"]),
        action=action,
        correction=dates,
        corrections_digest=step_up.corrections_digest(corrections),
        admin_row=row,
        suggested=suggested,
    )


def binding(prepared: Prepared, *, session_tid: str, patient_id: str) -> tuple:
    """What a step-up nonce is bound to (``step_up.make_nonce``)."""
    return (
        session_tid,
        patient_id,
        prepared.statement_id,
        prepared.action,
        prepared.version,
        prepared.corrections_digest,
    )


async def apply(db, patient_id: str, prepared: Prepared, *, agent: str) -> dict:
    """The decision through ``chat_store.set_confirmation`` (dashboard channel),
    on the version :func:`prepare` read (a change in between = ``conflict``).
    Any listed caregiver of the record may decide (the route's ACL)."""
    statement_id = prepared.statement_id
    if prepared.admin_row is not None:
        store = admin_suggestions if prepared.suggested else admin_events
        if not await store.review(
            db, patient_id=patient_id, row=prepared.admin_row, action=prepared.action,
            dates=prepared.correction, agent=agent,
        ):  # fmt: skip
            now = await db.admin_event_by_uuid(
                patient_id=patient_id, event_uuid=statement_id
            ) or await db.admin_suggestion_by_uuid(
                patient_id=patient_id, suggestion_uuid=statement_id
            )
            raise CardError("conflict", 409, current_version=(now or {}).get("version"))
        logger.info("confirmation card: action=%s admin event", prepared.action)
        return {"statement_id": statement_id, "result": _STATE_OF[prepared.action], "fact": None,
                "fields": sorted(prepared.correction or {})}  # fmt: skip
    try:
        result = await chat_store.set_confirmation(
            db,
            patient_id=patient_id,
            statement_id=statement_id,
            state=_STATE_OF[prepared.action],
            channel="dashboard",
            agent=agent,
            correction=prepared.correction,
            expected_version=prepared.version,
        )
    except ChatStoreError as exc:
        if exc.code == "not_found":
            raise CardError("not_found", 404) from None
        if exc.code == "conflict":
            now = await db.chat_statement_by_uuid(
                patient_id=patient_id, statement_uuid=statement_id
            )
            raise CardError("conflict", 409, current_version=(now or {}).get("version")) from None
        field = {
            "value_num": "value",
            "value_text": "value",
            "unit_canonical": "unit",
            "effective_date": "date",
            "date_precision": "date",
        }.get(exc.field or "")
        raise CardError(exc.code, 400, field=field) from None
    logger.info("confirmation card: action=%s fact=%s", prepared.action, result.get("fact"))
    return {
        "statement_id": statement_id,
        "result": result.get("result"),
        "fact": result.get("fact"),
        "fields": sorted(prepared.correction or {}),
    }

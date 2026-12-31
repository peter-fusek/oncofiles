"""Care workspace rules (#1496): the working data of a patient's dashboard,
kept in Oncofiles with the outreach mechanics (#1175).

Common to every area (one table per area, migration 138 onwards):

* patient scoped; an unknown or foreign id is ``not_found``;
* ``external_id`` is kept exactly as given, ``[a-z0-9._-]{1,64}``, unique per
  patient and area;
* ``*_import(items, dry_run=True)``: all or nothing, idempotent (an item whose
  ``external_id`` is stored is skipped); ``*_upsert(item, expected_version)``:
  a mismatch answers ``conflict`` + ``current_version``;
* nothing is deleted (#734): an item is revised or ``archived`` with a reason;
  ``care_events`` keeps the action, the version and the changed field NAMES;
* writers are the patient's caregiver (never a viewer or a read-only key:
  the write tools are not in ``sharing.VIEWER_TOOLS``); every write stores the
  caller's ``actor`` label and the verified agent (``fact_review._review_agent``);
* limits: short field 200, URL 500, text 2000, long text 4000, at most 500
  items per import; a birth number or a date of birth is refused in every text.

Area one, agent rules: how an assistant should work with this patient's
record (section, order, title, text, valid from). Readable by every
connection of the patient (``agent_rules`` is a viewer tool).

Area two, doctor questions: the questions the caregiver wants to ask at the
next visit, with the answer once given. Clinical values ARE allowed in their
text (the patient's own notes, never sent anywhere); each should point to its
source through ``record_refs`` (this patient's document ids and stable fact
ids), and the read output shows each reference's verification label. The text
is never a fact source: no extractor, indexer or chat reads it.

Area three, care options and search runs: the studies, drugs and tests
considered for the patient (kind, phase class, verdict and why) and the
search runs that found them. Write rule: ``recommended`` or ``watch`` only for
a ``phase3`` / ``standard`` / ``registered`` option; an ``early`` option only
``archived`` with a reason (``verdict_not_allowed``).

Area four, signals and sources: a news item, a study update or a publication
that may matter for the patient (verdict fits | does_not_fit | archived), and
the sources watched for them.
"""

from __future__ import annotations

import json
import re
from typing import Any

from oncofiles import link_check
from oncofiles.outreach import _BIRTH_DATE_TEXT_RE as BIRTH_DATE_TEXT_RE
from oncofiles.outreach import _BIRTH_NUMBER_RE as BIRTH_NUMBER_RE
from oncofiles.outreach import (
    OutreachError,
    check_field_names,
    clean_text,
    parse_day,
)

SHORT_MAX = 200
URL_MAX = 500
TEXT_MAX = 2_000
LONG_TEXT_MAX = 4_000
IMPORT_MAX_ITEMS = 500
LIST_MAX = 500
ORDER_MAX = 100_000

ACTORS = ("agent", "dashboard", "chat")
STATUSES = ("active", "archived")
EVENT_ACTIONS = ("created", "updated", "archived")
AREAS = (
    "agent_rules", "doctor_questions", "care_runs", "care_options", "care_sources",
    "care_signals",
)  # each area code IS its table name  # fmt: skip

_EXTERNAL_ID_RE = re.compile(r"[a-z0-9._-]{1,64}")

# the refusals share the outreach error shape and codes
CareError = OutreachError


def check_text(field: str, value: str) -> None:
    """Refuse a birth number or a date of birth in ``value`` (every area)."""
    if BIRTH_NUMBER_RE.search(value):
        raise CareError("birth_number", field)
    if BIRTH_DATE_TEXT_RE.search(value):
        raise CareError("birth_date_text", field)


def text(field: str, value: Any, limit: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise CareError("invalid_value", field, "text expected")
    out = clean_text(value)
    if not out:
        return None
    if len(out) > limit:
        raise CareError("too_long", field, f"max {limit} characters")
    check_text(field, out)
    return out


def external_id(value: Any, field: str = "external_id") -> str:
    """The caller's id, kept exactly as given (no trimming, no case change)."""
    if not isinstance(value, str) or not _EXTERNAL_ID_RE.fullmatch(value):
        raise CareError("invalid_value", field, "an id of [a-z0-9._-], 1-64 characters")
    return value


def enum(field: str, value: Any, allowed: tuple[str, ...]) -> str | None:
    if value is None or value == "":
        return None
    if value not in allowed:
        raise CareError("invalid_value", field, f"one of {', '.join(allowed)}")
    return value


def order(field: str, value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= ORDER_MAX:
        raise CareError("invalid_value", field, f"integer 0-{ORDER_MAX}")
    return value


def actor(value: Any) -> str:
    """The caller's label from the fixed list (default ``agent``)."""
    label = value or "agent"
    if label not in ACTORS:
        raise CareError("invalid_value", "actor", f"one of {', '.join(ACTORS)}")
    return label


def channel_of(agent: str | None) -> str | None:
    """The verified channel of a stored agent (#1414), never the declared label."""
    from oncofiles.fact_labels import review_channel  # local: avoids an import cycle

    return review_channel(agent)


# ── area one: agent rules ─────────────────────────────────────────────────

# API field -> column (``order`` and ``text`` are SQL / Python words)
RULE_FIELDS: dict[str, str] = {
    "external_id": "external_id",
    "section": "section",
    "order": "sort_order",
    "title": "title",
    "text": "rule_text",
    "valid_from": "valid_from_date",
    "status": "status",
    "archive_reason": "archive_reason",
}
RULE_COLUMNS = tuple(RULE_FIELDS.values())
# A rule written through MCP is only PROPOSED: it counts as a rule once the
# caregiver confirmed its current text on the dashboard (``confirmed_at``).
# Never set from a caller's item (not in RULE_FIELDS).
RULE_STATE_COLUMNS = ("confirmed_at", "confirmed_by")
# a change of one of these is a new text to confirm
RULE_CONTENT_COLUMNS = frozenset({"rule_text", "title", "section", "valid_from_date"})
DISMISS_REASON = "dismissed on the dashboard"
PROPOSED_NOTE = (
    "The rules under `proposed` were written by an assistant. They are not in force: "
    "a rule counts only after the caregiver confirms it on the Oncofiles dashboard."
)


def validate_rule(data: Any, *, partial: bool) -> dict:
    """One agent rule from the caller → column values (only the given fields
    when ``partial``). Refuses unknown fields, birth data, over-long text."""
    if not isinstance(data, dict):
        raise CareError("invalid_value", "item", "object expected")
    check_field_names(data, frozenset(RULE_FIELDS))
    out: dict[str, Any] = {"external_id": external_id(data.get("external_id"))}
    given = set(data)
    values = {
        "section": lambda v: text("section", v, SHORT_MAX),
        "sort_order": lambda v: order("order", v),
        "title": lambda v: text("title", v, SHORT_MAX),
        "rule_text": lambda v: text("text", v, LONG_TEXT_MAX),
        "valid_from_date": lambda v: parse_day("valid_from", v),
        "status": lambda v: enum("status", v, STATUSES),
        "archive_reason": lambda v: text("archive_reason", v, TEXT_MAX),
    }
    for field, column in RULE_FIELDS.items():
        if column == "external_id" or (partial and field not in given):
            continue
        out[column] = values[column](data.get(field))
    if not partial:
        out["status"] = out.get("status") or "active"
        if not out.get("rule_text"):
            raise CareError("missing_field", "text")
    return out


def finish_rule(current: dict | None, changes: dict) -> dict:
    """The rule after ``changes``: text is required, an archived rule needs a
    reason, an active one carries none."""
    merged = {**(current or {}), **changes}
    if not merged.get("rule_text"):
        raise CareError("missing_field", "text")
    if merged.get("status") == "archived" and not merged.get("archive_reason"):
        raise CareError("missing_field", "archive_reason")
    if merged.get("status") == "active" and merged.get("archive_reason"):
        changes = {**changes, "archive_reason": None}
    # A confirmation covers one wording of a live rule. It ends with any
    # content change (whatever the row read earlier said: a confirmation may
    # land between that read and this write) and when an archived rule is made
    # active again.
    revived = (
        current is not None
        and current.get("status") == "archived"
        and merged.get("status") == "active"
    )
    if current is not None and (RULE_CONTENT_COLUMNS & set(changes) or revived):
        changes = {**changes, "confirmed_at": None, "confirmed_by": None}
    return changes


def rule_confirmed(row: dict) -> bool:
    return bool(row.get("confirmed_at"))


def rule_view(row: dict) -> dict:
    """A stored rule as tools return it (API field names)."""
    out = {"id": row["id"]}
    out.update({field: row.get(column) for field, column in RULE_FIELDS.items()})
    out.update(version=row.get("version"), created_at=row.get("created_at"),
               updated_at=row.get("updated_at"), updated_via=row.get("updated_via"),
               updated_channel=channel_of(row.get("updated_by")),
               confirmed=rule_confirmed(row), confirmed_at=row.get("confirmed_at"))  # fmt: skip
    return out


# ── area two: doctor questions ───────────────────────────────────────────

QUESTION_STATUSES = ("open", "partly_answered", "answered", "archived")
OPEN_STATUSES = ("open", "partly_answered")
MAX_REF_DOCUMENTS = 50
MAX_REF_FACTS = 50
QUESTION_FIELDS: dict[str, str] = {
    "external_id": "external_id",
    "topic": "topic",
    "question": "question_text",
    "answer": "answer_text",
    "status": "status",
    "archive_reason": "archive_reason",
    "asked_date": "asked_date",
    "answered_date": "answered_date",
    "order": "sort_order",
    "record_refs": "record_refs_json",
}
QUESTION_COLUMNS = tuple(QUESTION_FIELDS.values())


def record_refs(value: Any) -> dict | None:
    """``{"document_ids": [int], "fact_ids": [stable fact id]}`` (either may be
    empty); ownership is checked against the DB by the caller."""
    from oncofiles.artifacts import fact_ids as parse_fact_ids

    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {"document_ids", "fact_ids"}:
        raise CareError("invalid_value", "record_refs", "{document_ids, fact_ids} expected")
    docs = value.get("document_ids") or []
    if not isinstance(docs, list) or any(
        isinstance(d, bool) or not isinstance(d, int) or d <= 0 for d in docs
    ):
        raise CareError("invalid_value", "record_refs.document_ids", "positive integers")
    try:
        facts = parse_fact_ids(value.get("fact_ids")) or []
    except ValueError as exc:
        raise CareError("invalid_value", "record_refs.fact_ids", "stable fact ids") from exc
    docs = list(dict.fromkeys(docs))
    if len(docs) > MAX_REF_DOCUMENTS or len(facts) > MAX_REF_FACTS:
        raise CareError("too_many", "record_refs")
    if not docs and not facts:
        return None
    return {"document_ids": docs, "fact_ids": facts}


def validate_question(data: Any, *, partial: bool) -> dict:
    """One doctor question from the caller → column values (only the given
    fields when ``partial``). Clinical values are allowed in the text."""
    if not isinstance(data, dict):
        raise CareError("invalid_value", "item", "object expected")
    check_field_names(data, frozenset(QUESTION_FIELDS))
    out: dict[str, Any] = {"external_id": external_id(data.get("external_id"))}
    given = set(data)
    values = {
        "topic": lambda v: text("topic", v, SHORT_MAX),
        "question_text": lambda v: text("question", v, TEXT_MAX),
        "answer_text": lambda v: text("answer", v, LONG_TEXT_MAX),
        "status": lambda v: enum("status", v, QUESTION_STATUSES),
        "archive_reason": lambda v: text("archive_reason", v, TEXT_MAX),
        "asked_date": lambda v: parse_day("asked_date", v),
        "answered_date": lambda v: parse_day("answered_date", v),
        "sort_order": lambda v: order("order", v),
        "record_refs_json": record_refs,
    }
    for field, column in QUESTION_FIELDS.items():
        if column == "external_id" or (partial and field not in given):
            continue
        out[column] = values[column](data.get(field))
    if not partial:
        out["status"] = out.get("status") or "open"
        if not out.get("question_text"):
            raise CareError("missing_field", "question")
    return out


def finish_question(current: dict | None, changes: dict) -> dict:
    """The question after ``changes``: the question text is required, an
    archived one needs a reason, a live one carries none."""
    merged = {**(current or {}), **changes}
    if not merged.get("question_text"):
        raise CareError("missing_field", "question")
    if merged.get("status") == "archived" and not merged.get("archive_reason"):
        raise CareError("missing_field", "archive_reason")
    if merged.get("status") != "archived" and merged.get("archive_reason"):
        changes = {**changes, "archive_reason": None}
    return changes


def refs_of(row: dict) -> dict | None:
    raw = row.get("record_refs_json")
    if not raw:
        return None
    return json.loads(raw) if isinstance(raw, str) else raw


def question_view(row: dict, labels: dict[str, dict] | None = None) -> dict:
    """A stored question as tools return it. Each referenced fact carries its
    verification and label (``labels`` = ``care_fact_labels``); a fact no longer
    found is ``unresolved``."""
    from oncofiles.fact_labels import label_row  # local: avoids an import cycle

    out = {"id": row["id"]}
    out.update({field: row.get(column) for field, column in QUESTION_FIELDS.items()
                if column != "record_refs_json"})  # fmt: skip
    refs = refs_of(row)
    if refs:
        facts = []
        for fid in refs.get("fact_ids") or []:
            hit = (labels or {}).get(fid)
            if hit is None:
                facts.append({"fact_id": fid, "verification": None, "unresolved": True})
                continue
            labelled = label_row(dict(hit))
            facts.append({"fact_id": fid, "verification": hit.get("verification"),
                          "verification_label": labelled.get("verification_label")})  # fmt: skip
        out["record_refs"] = {"document_ids": refs.get("document_ids") or [], "facts": facts}
    else:
        out["record_refs"] = None
    out.update(version=row.get("version"), created_at=row.get("created_at"),
               updated_at=row.get("updated_at"), updated_via=row.get("updated_via"),
               updated_channel=channel_of(row.get("updated_by")))  # fmt: skip
    return out


# ── area three: care options + search runs ───────────────────────────────

OPTION_KINDS = ("study", "drug", "test")
PHASE_CLASSES = ("phase3", "standard", "registered", "early", "other")
VERDICTS = ("recommended", "watch", "unsuitable", "archived")
POSITIVE_VERDICTS = ("recommended", "watch")
POSITIVE_PHASES = ("phase3", "standard", "registered")
LIVE_VERDICTS = ("recommended", "watch", "unsuitable")

RUN_FIELDS: dict[str, str] = {
    "external_id": "external_id",
    "run_date": "run_date",
    "scope": "scope",
    "query": "query_text",
    "sources": "sources_text",
    "summary": "summary_text",
    "status": "status",
    "archive_reason": "archive_reason",
}
RUN_COLUMNS = tuple(RUN_FIELDS.values())
OPTION_FIELDS: dict[str, str] = {
    "external_id": "external_id",
    "kind": "kind",
    "title": "title",
    "identifier": "identifier",
    "phase_class": "phase_class",
    "verdict": "verdict",
    "verdict_reason": "verdict_reason",
    "archive_reason": "archive_reason",
    "source_url": "source_url",
    "note": "note",
    "run": "run_id",
    "order": "sort_order",
}
OPTION_COLUMNS = tuple(OPTION_FIELDS.values())


def url(field: str, value: Any) -> str | None:
    out = text(field, value, URL_MAX)
    if out is not None and (why := link_check.problem(out, schemes=link_check.WEB)):
        raise CareError("invalid_value", field, why)
    return out


def _validate(data: Any, fields: dict[str, str], values: dict, *, partial: bool) -> dict:
    if not isinstance(data, dict):
        raise CareError("invalid_value", "item", "object expected")
    check_field_names(data, frozenset(fields))
    out: dict[str, Any] = {"external_id": external_id(data.get("external_id"))}
    given = set(data)
    for field, column in fields.items():
        if column == "external_id" or (partial and field not in given):
            continue
        out[column] = values[column](data.get(field))
    return out


def validate_run(data: Any, *, partial: bool) -> dict:
    out = _validate(data, RUN_FIELDS, {
        "run_date": lambda v: parse_day("run_date", v),
        "scope": lambda v: text("scope", v, SHORT_MAX),
        "query_text": lambda v: text("query", v, TEXT_MAX),
        "sources_text": lambda v: text("sources", v, TEXT_MAX),
        "summary_text": lambda v: text("summary", v, LONG_TEXT_MAX),
        "status": lambda v: enum("status", v, STATUSES),
        "archive_reason": lambda v: text("archive_reason", v, TEXT_MAX),
    }, partial=partial)  # fmt: skip
    if not partial:
        out["status"] = out.get("status") or "active"
    return out


def finish_run(current: dict | None, changes: dict) -> dict:
    merged = {**(current or {}), **changes}
    if merged.get("status") == "archived" and not merged.get("archive_reason"):
        raise CareError("missing_field", "archive_reason")
    if merged.get("status") == "active" and merged.get("archive_reason"):
        changes = {**changes, "archive_reason": None}
    return changes


def validate_option(data: Any, *, partial: bool) -> dict:
    """``run`` is the external id of a stored search run (resolved to its id
    by the caller)."""
    out = _validate(data, OPTION_FIELDS, {
        "kind": lambda v: enum("kind", v, OPTION_KINDS),
        "title": lambda v: text("title", v, SHORT_MAX),
        "identifier": lambda v: text("identifier", v, SHORT_MAX),
        "phase_class": lambda v: enum("phase_class", v, PHASE_CLASSES),
        "verdict": lambda v: enum("verdict", v, VERDICTS),
        "verdict_reason": lambda v: text("verdict_reason", v, TEXT_MAX),
        "archive_reason": lambda v: text("archive_reason", v, TEXT_MAX),
        "source_url": lambda v: url("source_url", v),
        "note": lambda v: text("note", v, LONG_TEXT_MAX),
        "run_id": lambda v: None if v is None else external_id(v, "run"),
        "sort_order": lambda v: order("order", v),
    }, partial=partial)  # fmt: skip
    if not partial:
        for column, field in (("kind", "kind"), ("title", "title"), ("verdict", "verdict")):
            if not out.get(column):
                raise CareError("missing_field", field)
    return out


def finish_option(current: dict | None, changes: dict) -> dict:
    """The write rule: recommended / watch only with phase3 | standard |
    registered; an early option only archived, with a reason."""
    merged = {**(current or {}), **changes}
    for column, field in (("kind", "kind"), ("title", "title"), ("verdict", "verdict")):
        if not merged.get(column):
            raise CareError("missing_field", field)
    verdict, phase = merged.get("verdict"), merged.get("phase_class")
    if verdict in POSITIVE_VERDICTS and phase not in POSITIVE_PHASES:
        raise CareError("verdict_not_allowed", "verdict",
                        f"{verdict} needs phase_class {' | '.join(POSITIVE_PHASES)}")  # fmt: skip
    if phase == "early" and verdict != "archived":
        raise CareError("verdict_not_allowed", "verdict", "an early option is only archived")
    if verdict == "archived" and not merged.get("archive_reason"):
        raise CareError("missing_field", "archive_reason")
    if verdict != "archived" and merged.get("archive_reason"):
        changes = {**changes, "archive_reason": None}
    return changes


def _common_view(row: dict) -> dict:
    return {"version": row.get("version"), "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"), "updated_via": row.get("updated_via"),
            "updated_channel": channel_of(row.get("updated_by"))}  # fmt: skip


def run_view(row: dict) -> dict:
    out = {"id": row["id"]}
    out.update({field: row.get(column) for field, column in RUN_FIELDS.items()})
    out.update(_common_view(row))
    return out


def option_view(row: dict, run_external: dict[int, str] | None = None) -> dict:
    out = {"id": row["id"]}
    out.update({field: row.get(column) for field, column in OPTION_FIELDS.items()
                if column != "run_id"})  # fmt: skip
    out["run"] = (run_external or {}).get(row.get("run_id")) if row.get("run_id") else None
    out.update(_common_view(row))
    return out


# ── area four: signals + sources ─────────────────────────────────────────

SIGNAL_VERDICTS = ("fits", "does_not_fit", "archived")
LIVE_SIGNAL_VERDICTS = ("fits", "does_not_fit")
SOURCE_FIELDS: dict[str, str] = {
    "external_id": "external_id", "name": "name", "url": "url", "scope": "scope",
    "note": "note", "last_checked": "last_checked_date", "status": "status",
    "archive_reason": "archive_reason",
}  # fmt: skip
SOURCE_COLUMNS = tuple(SOURCE_FIELDS.values())
SIGNAL_FIELDS: dict[str, str] = {
    "external_id": "external_id", "title": "title", "summary": "summary_text",
    "signal_date": "signal_date", "url": "url", "source": "source_id",
    "verdict": "verdict", "verdict_reason": "verdict_reason",
    "archive_reason": "archive_reason",
}  # fmt: skip
SIGNAL_COLUMNS = tuple(SIGNAL_FIELDS.values())


def validate_source(data: Any, *, partial: bool) -> dict:
    out = _validate(data, SOURCE_FIELDS, {
        "name": lambda v: text("name", v, SHORT_MAX),
        "url": lambda v: url("url", v),
        "scope": lambda v: text("scope", v, SHORT_MAX),
        "note": lambda v: text("note", v, TEXT_MAX),
        "last_checked_date": lambda v: parse_day("last_checked", v),
        "status": lambda v: enum("status", v, STATUSES),
        "archive_reason": lambda v: text("archive_reason", v, TEXT_MAX),
    }, partial=partial)  # fmt: skip
    if not partial:
        out["status"] = out.get("status") or "active"
    return out


def finish_source(current: dict | None, changes: dict) -> dict:
    merged = {**(current or {}), **changes}
    if not merged.get("name"):
        raise CareError("missing_field", "name")
    return finish_run(current, changes)  # the same archive rule


def validate_signal(data: Any, *, partial: bool) -> dict:
    """``source`` is the external id of a stored source (resolved by the caller)."""
    return _validate(data, SIGNAL_FIELDS, {
        "title": lambda v: text("title", v, SHORT_MAX),
        "summary_text": lambda v: text("summary", v, LONG_TEXT_MAX),
        "signal_date": lambda v: parse_day("signal_date", v),
        "url": lambda v: url("url", v),
        "source_id": lambda v: None if v is None else external_id(v, "source"),
        "verdict": lambda v: enum("verdict", v, SIGNAL_VERDICTS),
        "verdict_reason": lambda v: text("verdict_reason", v, TEXT_MAX),
        "archive_reason": lambda v: text("archive_reason", v, TEXT_MAX),
    }, partial=partial)  # fmt: skip


def finish_signal(current: dict | None, changes: dict) -> dict:
    merged = {**(current or {}), **changes}
    for column in ("title", "verdict"):
        if not merged.get(column):
            raise CareError("missing_field", column)
    if merged.get("verdict") == "archived" and not merged.get("archive_reason"):
        raise CareError("missing_field", "archive_reason")
    if merged.get("verdict") != "archived" and merged.get("archive_reason"):
        changes = {**changes, "archive_reason": None}
    return changes


def source_view(row: dict) -> dict:
    out = {"id": row["id"]}
    out.update({field: row.get(column) for field, column in SOURCE_FIELDS.items()})
    out.update(_common_view(row))
    return out


def signal_view(row: dict, source_external: dict[int, str] | None = None) -> dict:
    out = {"id": row["id"]}
    out.update({field: row.get(column) for field, column in SIGNAL_FIELDS.items()
                if column != "source_id"})  # fmt: skip
    out["source"] = (source_external or {}).get(row.get("source_id")) if row.get(
        "source_id") else None  # fmt: skip
    out.update(_common_view(row))
    return out


# per area: its columns and its fixed read order (never from the caller)
AREA_COLUMNS: dict[str, tuple[str, ...]] = {
    "agent_rules": RULE_COLUMNS + RULE_STATE_COLUMNS,
    "doctor_questions": QUESTION_COLUMNS,
    "care_runs": RUN_COLUMNS,
    "care_options": OPTION_COLUMNS,
    "care_sources": SOURCE_COLUMNS,
    "care_signals": SIGNAL_COLUMNS,
}
# per area: the column holding its status (care options: the verdict)
AREA_STATUS: dict[str, str] = {
    "agent_rules": "status", "doctor_questions": "status", "care_runs": "status",
    "care_options": "verdict", "care_sources": "status", "care_signals": "verdict",
}  # fmt: skip
AREA_ORDER: dict[str, str] = {
    "agent_rules": "COALESCE(section, ''), COALESCE(sort_order, 0), id",
    "doctor_questions": "COALESCE(sort_order, 0), id",
    "care_runs": "COALESCE(run_date, '') DESC, id DESC",
    "care_options": "COALESCE(sort_order, 0), id",
    "care_sources": "name, id",
    "care_signals": "COALESCE(signal_date, '') DESC, id DESC",
}

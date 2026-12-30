"""Outreach CRM: vocabularies and validation (#1175, migration 121).

Outreach = the institutions and people contacted about phase-3 trials,
registered treatment and second opinions, plus the communication history.
Oncofiles is its system of record (tables ``outreach_leads``,
``outreach_messages``, ``outreach_events``); the dashboard artifact and the
agent read and write it through the user tools in ``tools/outreach.py``.

Rules enforced here, pure (no I/O):

* **Oncofiles never sends anything**; it only records. A draft is text.
* **No clinical values.** A lead references the record only through
  ``record_refs`` (``document_ids`` + ``fact_codes``); free text carrying a
  number with a lab / dose unit is refused (``clinical_value``).
* **Never a birth number, a date of birth or the patient's address.** A field
  named like a birth date is refused (``birth_date_field``), a slash-form
  birth number anywhere (``birth_number``), a date written after a birth word
  (``birth_date_text``).
* **Work contacts only.** A contact flagged private (``contact_private``) is
  refused (``private_contact``). A contact on a consumer webmail domain is
  accepted with the warning ``personal_mail_domain`` (maintainer decision
  2026-12-06: some doctors use one for work). A personal
  mobile number cannot be told from a work one generically, so the tool
  descriptions tell the agent "work contacts only".
* **An unverified contact** (no verified date, or neither a source URL nor
  the Gmail id of the received e-mail it came from) is stored with
  ``contact_status = needs_verification`` and never returned as an address.

Every refusal is an :class:`OutreachError` carrying a code and the field name
(never the value).
"""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime
from typing import Any

from oncofiles import link_check

# ── vocabularies (vocab.py loads them from here) ───────────────────────────

STAGES: tuple[str, ...] = (
    "candidate",
    "proposed",
    "sent_waiting",
    "replied",
    "waiting_trigger",
    "closed",
)
CLOSED = "closed"
WAITING_ON: tuple[str, ...] = ("caregiver", "agent", "response", "trigger", "nobody")
LEAD_TYPES: tuple[str, ...] = (
    "trial_site",
    "sponsor",
    "manufacturer",
    "expert",
    "home_centre",
    "second_opinion",
    "tumor_board",
)
CHANNELS: tuple[str, ...] = (
    "email",
    "phone",
    "web_form",
    "letter",
    "in_person",
    "video_call",
    "linkedin",
    "other",
)
CONTACT_STATUSES: tuple[str, ...] = ("verified", "needs_verification")
NEEDS_VERIFICATION = "needs_verification"
TRIGGER_TYPES: tuple[str, ...] = ("study", "signal", "state")
DIRECTIONS: tuple[str, ...] = ("sent", "received", "internal")
ACTORS: tuple[str, ...] = ("agent", "dashboard", "chat", "operator")
EVENT_ACTIONS: tuple[str, ...] = ("lead_created", "lead_updated", "stage_set", "message_added")
LANGS: tuple[str, ...] = ("sk", "cs", "en", "de", "hu", "pl", "fr", "it", "es")

# ── limits ─────────────────────────────────────────────────────────────────

SHORT_MAX = 200  # names, roles, subjects, places, ids
URL_MAX = 500
TEXT_MAX = 2_000  # why it fits, motivation, ask, note, next step, summary
DRAFT_MAX = 8_000  # the message draft body
MAX_REF_DOCUMENTS = 50
MAX_REF_CODES = 50
IMPORT_MAX_LEADS = 200
IMPORT_MAX_MESSAGES = 1_000
LIST_MAX = 500
SUMMARY_MESSAGES_PER_LEAD = 200  # outreach_summary: newest messages kept per lead

SCORE_COMPONENTS: dict[str, int] = {
    "score_diagnosis": 30,
    "score_molecular": 25,
    "score_evidence": 20,
    "score_availability": 15,
    "score_contact": 10,
}

# Lead fields a caller may set (outreach_upsert_lead / outreach_import).
LEAD_SHORT = (
    "institution", "person", "person_role", "country", "city", "close_reason",
    "contact", "contact_source", "trigger_ref", "draft_subject",
)  # fmt: skip
LEAD_TEXT = (
    "why_fits", "addressee_motivation", "ask", "trigger_text", "next_step", "note",
)  # fmt: skip
LEAD_URLS = ("contact_source_url",)
LEAD_DATES = ("contact_verified_date", "next_step_date", "added_date")
LEAD_ENUMS = {
    "lead_type": LEAD_TYPES,
    "stage": STAGES,
    "waiting_on": WAITING_ON,
    "channel": CHANNELS,
    "trigger_type": TRIGGER_TYPES,
    "draft_lang": LANGS,
}
LEAD_FIELDS: frozenset[str] = frozenset(
    {
        *LEAD_SHORT, *LEAD_TEXT, *LEAD_URLS, *LEAD_DATES, *LEAD_ENUMS, *SCORE_COMPONENTS,
        "external_id", "distance_km", "match_score", "draft_text", "record_refs",
        "contact_private", "stage_at", "contact_source_gmail_message_id",
    }
)  # fmt: skip
# Stored columns of a lead (what the DB helpers write).
LEAD_COLUMNS: tuple[str, ...] = (
    "external_id", *LEAD_SHORT, *LEAD_TEXT, *LEAD_URLS, *LEAD_DATES, *LEAD_ENUMS,
    *SCORE_COMPONENTS, "distance_km", "match_score", "draft_text", "record_refs_json",
    "contact_status", "stage_at", "contact_source_gmail_message_id",
)  # fmt: skip

MESSAGE_SHORT = ("sender", "recipient", "subject", "source_account", "thread_id",
                 "gmail_message_id", "external_id")  # fmt: skip
MESSAGE_FIELDS: frozenset[str] = frozenset(
    {*MESSAGE_SHORT, "message_date", "direction", "channel", "summary", "thread_url"}
)
MESSAGE_COLUMNS: tuple[str, ...] = (
    *MESSAGE_SHORT, "message_date", "direction", "channel", "summary", "thread_url",
)  # fmt: skip

# ── refusal ────────────────────────────────────────────────────────────────


class OutreachError(ValueError):
    """A refused write: ``code`` (stable) and the offending field name."""

    def __init__(self, code: str, field: str | None = None, detail: str = "") -> None:
        self.code = code
        self.field = field
        self.detail = detail
        super().__init__(f"{code}{f' ({field})' if field else ''}{f': {detail}' if detail else ''}")

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"error": self.code}
        if self.field:
            out["field"] = self.field
        if self.detail:
            out["detail"] = self.detail
        return out


# ── privacy checks on any text ─────────────────────────────────────────────

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f‪-‮⁦-⁩]")
# A field NAME that carries a birth date / birth number / home address.
_BIRTH_FIELD_RE = re.compile(
    r"birth|(?<![a-z])dob(?![a-z])|narod|rodn|geburt|home_?address|patient_?address|bydlisk",
    re.I,
)
# Slovak / Czech birth number with its slash (YYMMDD/NNN[N]); month 01-12, 51-62
# (+20 / +70 forms too), day 01-31.
_BIRTH_NUMBER_RE = re.compile(
    r"(?<![\d/])\d{2}(?:[05][1-9]|[16][0-2]|[27][1-9]|[38][0-2])"
    r"(?:0[1-9]|[12]\d|3[01])\s?/\s?\d{3,4}(?![\d/])"
)
_BIRTH_DATE_TEXT_RE = re.compile(
    r"(?:d[aá]tum\s+narodenia|d[aá]t\.?\s*nar\.?|\bnar\.|narodený|narodená|narozen[aý]?"
    r"|date\s+of\s+birth|\bborn\b|\bdob\b|geb\.|geboren)"
    r"\s*(?:dňa|on|am)?\s*[:\-]?\s*\d{1,4}\s*[./-]\s*\d{1,2}\s*[./-]\s*\d{1,4}",
    re.I,
)
# A number followed by a lab / dose unit: a clinical value in free text.
_CLINICAL_VALUE_RE = re.compile(
    r"\d+(?:[.,]\d+)?\s*(?:mg/dl|mg/l|mmol/l|µmol/l|umol/l|μmol/l|g/l|g/dl|u/ml|ku/l|iu/ml"
    r"|ng/ml|pg/ml|µg/l|ug/l|mg/m2|mg/m²|mg/kg|x\s?10\^?\d+\s?/\s?l|10\^\d+\s?/\s?l)(?![a-z])",
    re.I,
)
# Consumer webmail domains: an address there is a private one, never a work contact.
PRIVATE_MAIL_DOMAINS: frozenset[str] = frozenset(
    {
        "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "ymail.com",
        "outlook.com", "hotmail.com", "live.com", "msn.com", "icloud.com", "me.com",
        "mac.com", "aol.com", "proton.me", "protonmail.com", "gmx.com", "gmx.de",
        "gmx.net", "web.de", "t-online.de", "mail.ru", "yandex.ru", "azet.sk",
        "centrum.sk", "post.sk", "zoznam.sk", "pobox.sk", "atlas.sk", "seznam.cz",
        "email.cz", "centrum.cz", "post.cz", "volny.cz", "atlas.cz", "wp.pl",
        "onet.pl", "o2.pl", "interia.pl", "freemail.hu", "citromail.hu",
    }
)  # fmt: skip
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@([A-Za-z0-9.\-]+\.[A-Za-z]{2,})")
_EXTERNAL_ID_RE = re.compile(r"[A-Za-z]{1,4}-?\d{1,6}")
_FACT_CODE_RE = re.compile(r"[A-Z0-9_]{1,20}")
_GMAIL_ID_RE = re.compile(r"[A-Za-z0-9_\-]{1,100}")


def clean_text(value: str) -> str:
    """Line endings normalised, control and bidi characters stripped, trimmed."""
    return _CONTROL_RE.sub("", value.replace("\r\n", "\n").replace("\r", "\n")).strip()


def check_text(field: str, value: str) -> None:
    """Refuse a birth number, a date of birth or a clinical value in ``value``."""
    if _BIRTH_NUMBER_RE.search(value):
        raise OutreachError("birth_number", field)
    if _BIRTH_DATE_TEXT_RE.search(value):
        raise OutreachError("birth_date_text", field)
    if _CLINICAL_VALUE_RE.search(value):
        raise OutreachError(
            "clinical_value", field, "reference the record by document_ids / fact_codes instead"
        )


def check_field_names(data: dict, allowed: frozenset[str]) -> None:
    for key in data:
        name = str(key)
        if _BIRTH_FIELD_RE.search(name):
            raise OutreachError("birth_date_field", name[:64])
    unknown = sorted(str(k)[:64] for k in data if str(k) not in allowed)
    if unknown:
        raise OutreachError("unknown_field", unknown[0], f"{len(unknown)} unknown field(s)")


def private_mail_domain(value: str) -> bool:
    return any(m.group(1).lower() in PRIVATE_MAIL_DOMAINS for m in _EMAIL_RE.finditer(value))


def _text(field: str, value: Any, limit: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise OutreachError("invalid_value", field, "text expected")
    text = clean_text(value)
    if not text:
        return None
    if len(text) > limit:
        raise OutreachError("too_long", field, f"max {limit} characters")
    check_text(field, text)
    return text


def _url(field: str, value: Any) -> str | None:
    text = _text(field, value, URL_MAX)
    if text is None:
        return None
    if (why := link_check.problem(text, schemes=link_check.WEB)) is not None:
        raise OutreachError("invalid_value", field, why)
    return text


def parse_day(field: str, value: Any, *, allow_future: bool = True) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise OutreachError("invalid_value", field, "ISO date expected")
    try:
        day = date.fromisoformat(value.strip()[:10])
    except ValueError as exc:
        raise OutreachError("invalid_value", field, "ISO date expected") from exc
    if not allow_future and day > datetime.now(UTC).date():
        raise OutreachError("invalid_value", field, "date in the future")
    return day.isoformat()


def parse_instant(field: str, value: Any) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise OutreachError("invalid_value", field, "ISO date or instant expected")
    text = value.strip()
    try:
        if len(text) == 10:
            return f"{date.fromisoformat(text).isoformat()}T00:00:00Z"
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise OutreachError("invalid_value", field, "ISO date or instant expected") from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _enum(field: str, value: Any, allowed: tuple[str, ...]) -> str | None:
    if value is None or value == "":
        return None
    if value not in allowed:
        raise OutreachError("invalid_value", field, f"one of {', '.join(allowed)}")
    return value


def _int_in(field: str, value: Any, low: int, high: int) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise OutreachError("invalid_value", field, f"integer {low}-{high}")
    return value


def external_id(field: str, value: Any) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not _EXTERNAL_ID_RE.fullmatch(value.strip()):
        raise OutreachError("invalid_value", field, "an id like O-01 / K-07")
    return value.strip()


def gmail_id(field: str, value: Any) -> str | None:
    """A Gmail message / thread id, or None for an empty value."""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not _GMAIL_ID_RE.fullmatch(value.strip()):
        raise OutreachError("invalid_value", field, "a Gmail id")
    return value.strip()


def record_refs(value: Any) -> dict | None:
    """``{"document_ids": [int], "fact_codes": ["CODE"]}`` (both optional), or None."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise OutreachError("invalid_value", "record_refs", "object expected")
    extra = set(value) - {"document_ids", "fact_codes"}
    if extra:
        raise OutreachError("unknown_field", "record_refs", "only document_ids and fact_codes")
    ids = value.get("document_ids") or []
    codes = value.get("fact_codes") or []
    if (
        not isinstance(ids, list)
        or len(ids) > MAX_REF_DOCUMENTS
        or any(isinstance(i, bool) or not isinstance(i, int) or i <= 0 for i in ids)
    ):
        raise OutreachError("invalid_value", "record_refs.document_ids", "list of document ids")
    if (
        not isinstance(codes, list)
        or len(codes) > MAX_REF_CODES
        or any(not isinstance(c, str) or not _FACT_CODE_RE.fullmatch(c) for c in codes)
    ):
        raise OutreachError("invalid_value", "record_refs.fact_codes", "list of fact codes")
    if not ids and not codes:
        return None
    return {"document_ids": sorted(set(ids)), "fact_codes": sorted(set(codes))}


def contact_status(
    contact: str | None,
    source_url: str | None,
    verified: str | None,
    source_gmail_id: str | None = None,
) -> str | None:
    """``verified`` only with a contact, a verified date and a source: a public
    source URL or the Gmail message id of the received e-mail the contact came
    from (caregiver feedback 2026-12-15). Like the URL, the id is a pointer the
    caller vouches for; it is validated as a Gmail id, not fetched."""
    if not contact:
        return None
    return "verified" if (source_url or source_gmail_id) and verified else NEEDS_VERIFICATION


def contact_warnings(values: dict) -> list[str]:
    """Warning codes for a validated lead write (never a refusal)."""
    contact = values.get("contact")
    return ["personal_mail_domain"] if contact and private_mail_domain(contact) else []


def validate_lead(data: dict, *, partial: bool) -> dict:
    """Validated column values of a lead write.

    ``partial`` (an update): only the given fields are returned; a field set to
    ``None`` / ``""`` clears it. A new lead needs ``lead_type``; ``stage``
    defaults to ``candidate``. ``record_refs`` becomes ``record_refs_json``
    (still a dict here; the caller checks its document ids).
    """
    if not isinstance(data, dict):
        raise OutreachError("invalid_value", "lead", "object expected")
    check_field_names(data, LEAD_FIELDS)
    if data.get("contact_private") is True:
        raise OutreachError("private_contact", "contact", "work contacts only")
    if data.get("contact_private") not in (None, False):
        raise OutreachError("invalid_value", "contact_private", "boolean expected")
    out: dict[str, Any] = {}
    for f in LEAD_SHORT:
        if f in data:
            out[f] = _text(f, data[f], SHORT_MAX)
    for f in LEAD_TEXT:
        if f in data:
            out[f] = _text(f, data[f], TEXT_MAX)
    if "draft_text" in data:
        out["draft_text"] = _text("draft_text", data["draft_text"], DRAFT_MAX)
    for f in LEAD_URLS:
        if f in data:
            out[f] = _url(f, data[f])
    for f in LEAD_DATES:
        if f in data:
            out[f] = parse_day(f, data[f])
    for f, allowed in LEAD_ENUMS.items():
        if f in data:
            out[f] = _enum(f, data[f], allowed)
    for f, high in SCORE_COMPONENTS.items():
        if f in data:
            out[f] = _int_in(f, data[f], 0, high)
    if "match_score" in data:
        out["match_score"] = _int_in("match_score", data["match_score"], 0, 100)
    if "distance_km" in data:
        km = data["distance_km"]
        if km is not None and (
            isinstance(km, bool) or not isinstance(km, int | float) or not 0 <= km <= 40_000
        ):
            raise OutreachError("invalid_value", "distance_km", "number 0-40000")
        out["distance_km"] = None if km is None else float(km)
    if "external_id" in data:
        out["external_id"] = external_id("external_id", data["external_id"])
    if "record_refs" in data:
        out["record_refs_json"] = record_refs(data["record_refs"])
    if "stage_at" in data:
        out["stage_at"] = parse_instant("stage_at", data["stage_at"])
    if "contact_source_gmail_message_id" in data:
        out["contact_source_gmail_message_id"] = gmail_id(
            "contact_source_gmail_message_id", data["contact_source_gmail_message_id"]
        )
    # maintainer decision 2026-12-06: a doctor may use a consumer webmail
    # address for work, so it is accepted; the tools answer a warning
    # (``contact_warnings``) and the agent says so to the caregiver
    if not partial:
        if not out.get("lead_type"):
            raise OutreachError("missing_field", "lead_type")
        out["stage"] = out.get("stage") or "candidate"
        if not (out.get("institution") or out.get("person")):
            raise OutreachError("missing_field", "institution")
    else:
        for f in ("lead_type", "stage"):
            if f in out and not out[f]:
                raise OutreachError("missing_field", f)
    return out


def finish_lead(current: dict | None, changes: dict) -> dict:
    """Derived columns from the merged row: contact_status, the closed rule."""
    merged = {**(current or {}), **changes}
    if merged.get("stage") == CLOSED and not merged.get("close_reason"):
        raise OutreachError("missing_field", "close_reason", "a closed lead needs a reason")
    if not (merged.get("institution") or merged.get("person")):
        raise OutreachError("missing_field", "institution")
    status = contact_status(
        merged.get("contact"),
        merged.get("contact_source_url"),
        merged.get("contact_verified_date"),
        merged.get("contact_source_gmail_message_id"),
    )
    if current is None or status != current.get("contact_status"):
        changes["contact_status"] = status
    return changes


def validate_message(data: dict) -> dict:
    if not isinstance(data, dict):
        raise OutreachError("invalid_value", "message", "object expected")
    check_field_names(data, MESSAGE_FIELDS)
    out: dict[str, Any] = {}
    for f in ("sender", "recipient", "subject", "source_account"):
        if f in data:
            out[f] = _text(f, data[f], SHORT_MAX)
    for f in ("thread_id", "gmail_message_id"):
        value = gmail_id(f, data.get(f))
        if value:
            out[f] = value
    if "summary" in data:
        out["summary"] = _text("summary", data["summary"], TEXT_MAX)
    if "thread_url" in data:
        out["thread_url"] = _url("thread_url", data["thread_url"])
    out["external_id"] = external_id("external_id", data.get("external_id"))
    out["message_date"] = parse_day("message_date", data.get("message_date"))
    if not out["message_date"]:
        raise OutreachError("missing_field", "message_date")
    out["direction"] = _enum("direction", data.get("direction"), DIRECTIONS)
    if not out["direction"]:
        raise OutreachError("missing_field", "direction")
    out["channel"] = _enum("channel", data.get("channel"), CHANNELS)
    return out


def actor(value: Any, *, is_admin: bool) -> str:
    """The caller's label from the fixed list; ``operator`` only for an admin."""
    label = value or "agent"
    if label not in ACTORS:
        raise OutreachError("invalid_value", "actor", f"one of {', '.join(ACTORS)}")
    if label == "operator" and not is_admin:
        raise OutreachError("invalid_value", "actor", "operator is for admin callers only")
    return label


def channel_of(agent: str | None) -> str | None:
    """The verified channel of a stored agent (#1414): ``assistant`` |
    ``person`` | None, by ``fact_labels.review_channel`` (the #1388 rule; the
    older ``user:`` / ``mcp-bearer:`` / ``local`` values, all written by the
    MCP tools, read as ``assistant``). The declared ``actor`` label never
    counts."""
    from oncofiles.fact_labels import review_channel  # local: avoids an import cycle

    return review_channel(agent)


def lead_view(row: dict) -> dict:
    """A stored lead as tools return it. An unverified contact is never an address."""
    out = {k: row.get(k) for k in ("id", *LEAD_COLUMNS, "version", "created_at",
                                   "updated_at", "updated_via")}  # fmt: skip
    out["updated_channel"] = channel_of(row.get("updated_by"))
    refs = out.pop("record_refs_json", None)
    out["record_refs"] = json.loads(refs) if refs else None
    if out.get("contact_status") != "verified":
        out["contact_unverified"] = out.get("contact")
        out["contact"] = None
    return out


def message_view(row: dict) -> dict:
    out = {k: row.get(k) for k in ("id", "lead_id", *MESSAGE_COLUMNS, "created_at",
                                   "created_via")}  # fmt: skip
    out["created_channel"] = channel_of(row.get("created_by"))
    return out


def event_view(row: dict) -> dict:
    """One ``outreach_events`` row as tools return it: the verified
    ``channel`` instead of the stored agent value (never returned)."""
    out = {k: v for k, v in row.items() if k != "actor_hash"}
    out["channel"] = channel_of(row.get("actor_hash"))
    return out

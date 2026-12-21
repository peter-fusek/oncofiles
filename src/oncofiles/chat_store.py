"""Chat statements: what a person asked an AI assistant to save (#1558, epic #1552).

``chat_statements`` is the AUTHORITATIVE source. A statement keeps what was
said, tidied (canonical code and unit, a real date) by the separate tidy step,
which hands this module :class:`TidyItem` objects. Nothing here parses text and
nothing here calls a model.

Rules:

* **Sealed text.** Every free-text field (``name_as_said``, ``said_span``,
  ``unit_as_said``, ``dose``, ``symptom``) is one AES-GCM blob (``text_enc``)
  with ``secrets_keys.chat_statement_key()`` (from the mandatory
  ``HOLDING_STORE_SECRET``), associated data ``stmt|<patient_id>|<row_uuid>``.
  No key = nothing stored (``storage_key_missing``). Never logged.
* **Idempotency.** With an ``external_id`` the key is (patient, grant family,
  external_id): the same payload again returns the earlier receipt and writes
  nothing; a different payload is ``external_id_reused`` and the whole call
  writes nothing.
* **Content dedupe.** The same code + day + value (or, uncoded, the same kind
  + text) as an ACTIVE statement is a ``duplicate``: the active statement's
  ``seen_count`` grows, its effective date never changes; the repeat is kept
  only as a ``superseded`` row without text when it carries an external_id
  (so a retry of it stays idempotent).
* **Printed values win.** A printed value (a document fact) of the same code
  on a day of its span (#826 span rule) makes the statement
  ``same_as_document`` (no derived fact: the printed one stands) or
  ``differs_from_document`` (derived, unverified, the conflict named).
* **Derived facts.** Only coded ``lab_result`` / ``vital_sign`` /
  ``biomarker`` statements with a value and a day become ``clinical_records``
  rows: ``extracted_by = assistant:<client kind>`` (the #1387 family:
  ``verify_fact`` refuses them through an assistant, ``not_llm_sql`` and the
  trusted views leave them out), ``verification`` unverified with
  ``said_in_chat`` (confirmed → verified, corrected → corrected, from the
  statement's confirmation), ``source_document_id`` NULL, a stable id
  (``fact_identity.chat_fact_id``), one provenance row naming the statement.
  A derived fact never replaces a document, device or other writer's row.
* **Rebuild.** :func:`rebuild` re-derives every fact from the statements and
  re-applies their confirmation; it is idempotent and never downgrades a row a
  person confirmed.
* **Retract.** Soft: the statement's status, its derived fact soft-deleted with
  an audit row. Only an unconfirmed statement of the same owner.
* **Caps.** ``MAX_ITEMS_PER_CALL`` per call, ``MAX_PER_DAY`` rows per record
  and UTC day, ``CHAT_STATEMENTS_LIVE_CAP`` active statements per record.

Every DB call runs on the event loop, one after another, under one process
lock (single connection, one transaction per call). Logs carry counts and
codes only, never a value or text.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import os
import re
import unicodedata
import uuid
from dataclasses import asdict, dataclass, fields
from datetime import UTC, date, datetime, timedelta

from oncofiles import fact_identity
from oncofiles.curated.facts_rules import range_window
from oncofiles.database._tenant import require_patient_id

logger = logging.getLogger(__name__)

KINDS = (
    "lab_result", "vital_sign", "biomarker", "diagnosis", "medication", "allergy",
    "symptom", "procedure", "vaccination", "visit",
)  # fmt: skip
# no "note" kind (#1560, red-team rule): a statement is never a whole utterance
# kind → fact_codes categories a derived fact of that kind may carry (MVP)
DERIVED_KINDS: dict[str, frozenset[str]] = {
    "lab_result": frozenset({"lab", "tumor_marker"}),
    "vital_sign": frozenset({"vital", "device_metric"}),
    "biomarker": frozenset({"biomarker", "genetic_variant", "tumor_marker"}),
}
DATE_SOURCES = ("said", "assistant_resolved", "unknown")
DATE_PRECISIONS = ("year", "month", "day", "datetime")
COMPARATORS = ("<", "<=", ">", ">=")
STATUSES = ("active", "retracted", "superseded")
RETRACT_REASONS = ("wrong", "duplicate", "not_mine", "outdated")
CONFIRMATION_STATES = ("none", "confirmed", "corrected", "dismissed")
CONFIRMED_CHANNELS = ("dashboard", "assistant")
CHANNEL_PERSON_CONFIRMATION = "dashboard"  # the person's own channel (#1582)
DOCUMENT_RELATIONS = ("same_as_document", "differs_from_document")
# usage.CLIENT_KINDS; anything unverified is 'other'
CLIENT_KINDS = ("claude", "chatgpt", "loopback", "bearer", "stdio", "other")
# sealed free-text fields → max characters
TEXT_FIELDS: dict[str, int] = {
    "name_as_said": 80,
    "said_span": 120,
    "unit_as_said": 40,
    "dose": 80,
    "symptom": 80,
}
VALUE_TEXT_MAX = 40

# vocab chat_unit_source: how the unit of a statement is known (#1582)
UNIT_SOURCES: tuple[str, ...] = ("said", "inferred")
COMPOSITE_KEY_MAX = 80  # a learned composite's folded name (#1582)
MAX_ITEMS_PER_CALL = 20
MAX_PER_DAY = 200
LIVE_CAP_ENV = "CHAT_STATEMENTS_LIVE_CAP"
DEFAULT_LIVE_CAP = 5000
MAX_FUTURE = timedelta(days=1)
MIN_YEAR = 1900

SAID_IN_CHAT = "said_in_chat"
DIFFERS_FROM_DOCUMENT = "differs_from_document"
DERIVED_RESULT_STATUS = "final"
_VERIFICATION_OF = {"none": "unverified", "confirmed": "verified", "corrected": "corrected"}
_PROTECTED = fact_identity.PROTECTED
# an owner part that names nobody in particular never retracts anything
_ANONYMOUS_OWNERS = frozenset({"", "unknown", "unkeyed"})

_MAGIC = b"CS1"
_EXTERNAL_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_VALUE_TEXT_RE = re.compile(r"^[^\W\d_][\w +\-/.]{0,39}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

_LOCK = asyncio.Lock()


class ChatStoreError(ValueError):
    """A refused call; ``code`` is a short reason code, ``index`` the item."""

    def __init__(self, code: str, *, index: int | None = None, field: str | None = None):
        super().__init__(code)
        self.code = code
        self.index = index
        self.field = field

    def as_dict(self) -> dict:
        out: dict = {"error": self.code}
        if self.index is not None:
            out["index"] = self.index
        if self.field is not None:
            out["field"] = self.field
        return out


@dataclass(frozen=True)
class TidyItem:
    """One statement as the tidy step hands it over (already normalised).

    ``value_num`` is in ``unit_canonical`` (the code's canonical unit);
    ``effective_date`` is ``YYYY`` / ``YYYY-MM`` / ``YYYY-MM-DD`` or an ISO
    instant with zone, per ``date_precision``. The free-text fields are sealed;
    ``value_text`` is a short result token (e.g. ``positive``), stored plain.
    ``external_id`` is the caller's id of the item (idempotency), optional."""

    kind: str
    code: str | None = None
    value_num: float | None = None
    value_text: str | None = None
    value_comparator: str | None = None
    unit_canonical: str | None = None
    effective_date: str | None = None
    date_precision: str | None = None
    date_source: str = "unknown"
    name_as_said: str | None = None
    said_span: str | None = None
    unit_as_said: str | None = None
    dose: str | None = None
    symptom: str | None = None
    external_id: str | None = None
    # #1582: the caller's external_id of the reading this item was split from
    split_of: str | None = None
    # #1582: "inferred" when the local model named the unit (checked by the
    # tidy), None when the person said it
    unit_source: str | None = None
    # #1582: the learned composite (``fact_code_composites.name_key``) that
    # split this part, and its ordered component codes as a JSON list; only
    # with ``split_of``. A person's confirmation counts for that very mapping.
    composite_key: str | None = None
    composite_components: str | None = None


# ── helpers ────────────────────────────────────────────────────────────────


def _now() -> datetime:
    """The current UTC time (one place, so tests can fix the clock)."""
    return datetime.now(UTC)


def live_cap() -> int:
    raw = os.environ.get(LIVE_CAP_ENV, "")
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_LIVE_CAP
    return value if value > 0 else DEFAULT_LIVE_CAP


def owner_of(agent: str | None) -> str:
    """The account part of an agent ``assistant:<client kind>:<who>``: two
    assistants of one account share it. Any other agent is its own owner."""
    agent = agent or ""
    if agent.startswith("assistant:"):
        parts = agent.split(":", 2)
        return parts[2] if len(parts) == 3 else ""
    return agent


def _fold(text: str | None) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(text.casefold().split())


def _num_key(value: float | None) -> str:
    return "" if value is None else repr(round(float(value), 6))


def _meta(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        out = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return out if isinstance(out, dict) else {}


# ── crypto ─────────────────────────────────────────────────────────────────


def _key() -> bytes:
    from oncofiles.secrets_keys import HoldingStoreSecretMissingError, chat_statement_key

    try:
        return chat_statement_key()
    except HoldingStoreSecretMissingError as exc:
        raise ChatStoreError("storage_key_missing") from exc


def _hash_key() -> bytes:
    from oncofiles.secrets_keys import HoldingStoreSecretMissingError, chat_statement_hash_key

    try:
        return chat_statement_hash_key()
    except HoldingStoreSecretMissingError as exc:
        raise ChatStoreError("storage_key_missing") from exc


def storage_available() -> bool:
    try:
        _key()
    except ChatStoreError:
        return False
    return True


def _aad(patient_id: str, row_uuid: str) -> bytes:
    if not patient_id or not row_uuid:
        raise ValueError("patient and row required")
    return f"stmt|{patient_id}|{row_uuid}".encode()


def seal(text_fields: dict, patient_id: str, row_uuid: str) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    raw = json.dumps(text_fields, ensure_ascii=False, sort_keys=True).encode("utf-8")
    nonce = os.urandom(12)
    return _MAGIC + nonce + AESGCM(_key()).encrypt(nonce, raw, _aad(patient_id, row_uuid))


def unseal(blob: bytes, patient_id: str, row_uuid: str) -> dict:
    """Decrypt one ``text_enc``; raises ``ValueError`` (malformed),
    ``ChatStoreError`` (no key) or ``cryptography.exceptions.InvalidTag``."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    blob = bytes(blob)
    if not blob.startswith(_MAGIC) or len(blob) < len(_MAGIC) + 12 + 16:
        raise ValueError("malformed")
    nonce = blob[len(_MAGIC) : len(_MAGIC) + 12]
    raw = AESGCM(_key()).decrypt(nonce, blob[len(_MAGIC) + 12 :], _aad(patient_id, row_uuid))
    out = json.loads(raw.decode("utf-8"))
    if not isinstance(out, dict):
        raise ValueError("malformed")
    return out


def open_text(row: dict, patient_id: str) -> tuple[dict | None, bool]:
    """(the sealed text fields or None, unreadable flag) of one statement."""
    blob = row.get("text_enc")
    if blob is None:
        return None, False
    try:
        return unseal(blob, patient_id, row.get("row_uuid") or ""), False
    except Exception:  # no key, a wrong key, a tampered blob: unreadable, never raised
        return None, True


def export_row(row: dict, patient_id: str) -> dict:
    """One exported ``chat_statements`` row (#856): the readable columns plus
    ``text`` (the sealed free-text fields, decrypted) and ``text_unreadable``
    when it cannot be opened. ``text_enc`` and ``row_uuid`` are dropped; the
    keyed hashes and ``created_by`` never reach here (data_rights)."""
    out = {k: v for k, v in row.items() if k not in ("text_enc", "row_uuid")}
    text, unreadable = open_text(row, patient_id)
    out["text"] = text
    if unreadable:
        out["text_unreadable"] = True
    return out


def _keyed(payload: dict, purpose: str) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hmac.new(_hash_key(), f"{purpose}|{raw}".encode(), hashlib.sha256).hexdigest()


# ── validation ─────────────────────────────────────────────────────────────


def _check_date(item: TidyItem, index: int, now: datetime) -> str | None:
    """The stored effective date (UTC ``Z`` for an instant) or None."""
    raw, precision = item.effective_date, item.date_precision
    if raw is None:
        if precision is not None:
            raise ChatStoreError("invalid_item", index=index, field="date_precision")
        return None
    if precision not in DATE_PRECISIONS or not isinstance(raw, str):
        raise ChatStoreError("invalid_item", index=index, field="date_precision")
    try:
        if precision == "year":
            if not re.fullmatch(r"\d{4}", raw):
                raise ValueError
            first = date(int(raw), 1, 1)
            out = raw
        elif precision == "month":
            if not re.fullmatch(r"\d{4}-\d{2}", raw):
                raise ValueError
            first = date(int(raw[:4]), int(raw[5:]), 1)
            out = raw
        elif precision == "day":
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
                raise ValueError
            first = date.fromisoformat(raw)
            out = raw
        else:
            at = datetime.fromisoformat(raw)
            if at.tzinfo is None:
                raise ValueError  # an instant needs its zone, never a guessed one
            at = at.astimezone(UTC).replace(microsecond=0)
            if at > now + MAX_FUTURE:
                raise ChatStoreError("invalid_item", index=index, field="effective_date")
            first = at.date()
            out = at.strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError as exc:
        if isinstance(exc, ChatStoreError):
            raise
        raise ChatStoreError("invalid_item", index=index, field="effective_date") from None
    if first.year < MIN_YEAR or first > (now + MAX_FUTURE).date():
        raise ChatStoreError("invalid_item", index=index, field="effective_date")
    return out


def _validate(item: object, index: int, codes: dict[str, dict], now: datetime) -> dict:
    """One item as the column values of a statement (plus its text fields)."""
    if not isinstance(item, TidyItem):
        raise ChatStoreError("invalid_item", index=index)
    if item.kind not in KINDS:
        raise ChatStoreError("invalid_item", index=index, field="kind")
    if item.date_source not in DATE_SOURCES:
        raise ChatStoreError("invalid_item", index=index, field="date_source")
    if item.value_comparator is not None and item.value_comparator not in COMPARATORS:
        raise ChatStoreError("invalid_item", index=index, field="value_comparator")
    if item.external_id is not None and (
        not isinstance(item.external_id, str) or not _EXTERNAL_ID_RE.match(item.external_id)
    ):
        raise ChatStoreError("invalid_item", index=index, field="external_id")
    if item.split_of is not None and (
        not isinstance(item.split_of, str)
        or not _EXTERNAL_ID_RE.match(item.split_of)
        or not isinstance(item.external_id, str)
        or not item.external_id.startswith(item.split_of + ":")
    ):
        raise ChatStoreError("invalid_item", index=index, field="split_of")
    if item.unit_source is not None and item.unit_source not in UNIT_SOURCES:
        raise ChatStoreError("invalid_item", index=index, field="unit_source")
    components = _composite_components(item, index, codes)
    value = item.value_num
    if value is not None:
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ChatStoreError("invalid_item", index=index, field="value_num")
        value = float(value)
        if not math.isfinite(value):
            raise ChatStoreError("invalid_item", index=index, field="value_num")
    if item.value_text is not None and (
        not isinstance(item.value_text, str) or not _VALUE_TEXT_RE.match(item.value_text)
    ):
        raise ChatStoreError("invalid_item", index=index, field="value_text")
    if value is not None and item.value_text is not None:
        raise ChatStoreError("invalid_item", index=index, field="value_text")
    if item.value_comparator is not None and value is None:
        raise ChatStoreError("invalid_item", index=index, field="value_comparator")
    unit = item.unit_canonical
    if item.code is not None:
        row = codes.get(item.code)
        if row is None:
            raise ChatStoreError("invalid_item", index=index, field="code")
        canonical = row.get("unit_canonical")
        if unit is None and value is not None:
            unit = canonical
        elif unit is not None and canonical and unit != canonical:
            raise ChatStoreError("invalid_item", index=index, field="unit_canonical")
        lo, hi = row.get("plausible_low"), row.get("plausible_high")
        if value is not None and (
            (lo is not None and value < lo) or (hi is not None and value > hi)
        ):
            raise ChatStoreError("invalid_item", index=index, field="value_num")
    if unit is not None and (not isinstance(unit, str) or len(unit) > 20):
        raise ChatStoreError("invalid_item", index=index, field="unit_canonical")
    text: dict[str, str] = {}
    for name, cap in TEXT_FIELDS.items():
        raw = getattr(item, name)
        if raw is None or raw == "":
            continue
        if not isinstance(raw, str) or len(raw) > cap or _CONTROL_RE.search(raw):
            raise ChatStoreError("invalid_item", index=index, field=name)
        text[name] = raw.strip()
    effective = _check_date(item, index, now)
    if item.code is None and value is None and item.value_text is None and not text:
        raise ChatStoreError("invalid_item", index=index)  # an empty statement
    return {
        "kind": item.kind,
        "code": item.code,
        "value_num": value,
        "value_text": item.value_text,
        "value_comparator": item.value_comparator,
        "unit_canonical": unit,
        "effective_date": effective,
        "date_precision": item.date_precision,
        "date_source": item.date_source,
        "external_id": item.external_id,
        "split_of": item.split_of,
        "unit_source": item.unit_source,
        "composite_key": item.composite_key if components else None,
        "composite_components": components,
        "_text": text,
    }


def _composite_components(item: TidyItem, index: int, codes: dict[str, dict]) -> str | None:
    """The validated ``composite_components`` of a split part (#1582), or None.
    Both composite fields together or neither, only on a part (``split_of``):
    a folded key, a JSON list of known codes holding the item's own code, as
    ``fact_code_composites.components_json`` stores it."""
    key, raw = item.composite_key, item.composite_components
    if key is None and raw is None:
        return None
    if (
        not isinstance(key, str)
        or not key
        or len(key) > COMPOSITE_KEY_MAX
        or key != " ".join(key.split())
        or _CONTROL_RE.search(key)
        or item.split_of is None
    ):
        raise ChatStoreError("invalid_item", index=index, field="composite_key")
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        parsed = None
    if (
        not isinstance(parsed, list)
        or len(parsed) < 2  # noqa: PLR2004 - a composite has two or more parts
        or not all(isinstance(c, str) and c in codes for c in parsed)
        or len(set(parsed)) != len(parsed)
        or item.code not in parsed
    ):
        raise ChatStoreError("invalid_item", index=index, field="composite_components")
    return json.dumps(parsed)


def _day(effective: str | None, precision: str | None) -> str:
    return (effective or "")[:10] if precision in ("day", "datetime") else (effective or "")


def _content(v: dict) -> dict:
    """What the statement says, for the content dedupe: code + day + value
    (a coded statement is the code's, whatever kind the caller chose); an
    uncoded one by its kind and its folded name / symptom / dose."""
    out = {
        "code": v["code"],
        "day": _day(v["effective_date"], v["date_precision"]),
        "cmp": v["value_comparator"] or "",
        "num": _num_key(v["value_num"]),
        "text": _fold(v["value_text"]),
        "unit": v["unit_canonical"] or "",
    }
    if v["code"] is None:
        out["kind"] = v["kind"]
        out["said"] = [_fold(v["_text"].get(k)) for k in ("name_as_said", "symptom", "dose")]
    return out


def _payload(v: dict) -> dict:
    """Everything the caller sent for the item except its external_id (and an
    unset ``split_of``, so an item saved before #1582 keeps its payload hash).
    The composite fields are never part of it: they say which learned row
    split the reading, not what was said."""
    skip = ("external_id", "_text", "composite_key", "composite_components") + tuple(
        k for k in ("split_of", "unit_source") if v.get(k) is None
    )
    return {k: v[k] for k in v if k not in skip} | {"text": v["_text"]}


def value_key(code_value: dict) -> str:
    """The canonical value of a derived fact (part of its stable id)."""
    if code_value.get("value_num") is not None:
        main = _num_key(code_value["value_num"])
    else:
        main = "t:" + _fold(code_value.get("value_text"))
    return (
        f"{code_value.get('value_comparator') or ''}{main}|{code_value.get('unit_canonical') or ''}"
    )


# ── printed comparison (#826 span rule) ─────────────────────────────────────

_NO_START, _NO_END = "0000-00-00", "9999-99-99"


def _span(occurred_at: str | None, meta: dict) -> tuple[str, str] | None:
    day = (occurred_at or "")[:10]
    if window := range_window(meta):
        return window
    if meta.get("date_range_open"):
        end = str(meta.get("date_range_end") or day or "")[:10]
        return (_NO_START, end or _NO_END)
    return (day, day) if day else None


def _same_value(stmt: dict, printed: dict) -> bool:
    if (stmt.get("value_comparator") or "") != (printed.get("value_comparator") or ""):
        return False
    if stmt.get("value_num") is not None:
        theirs = printed.get("value_canonical")
        if theirs is None and (printed.get("unit_canonical") or printed.get("unit")) in (
            None,
            stmt.get("unit_canonical"),
        ):
            theirs = printed.get("value_num")
        if theirs is None:
            return False
        return math.isclose(float(stmt["value_num"]), float(theirs), rel_tol=1e-9, abs_tol=1e-9)
    if stmt.get("value_text") is not None:
        return _fold(stmt["value_text"]) == _fold(printed.get("value_text"))
    return False


async def _document_relation(db, patient_id: str, stmt: dict) -> tuple[str | None, int | None]:
    """(``same_as_document`` | ``differs_from_document`` | None, printed row id)."""
    code = stmt.get("code")
    if not code or stmt.get("date_precision") not in ("day", "datetime"):
        return None, None
    if stmt.get("value_num") is None and stmt.get("value_text") is None:
        return None, None
    day = (stmt.get("effective_date") or "")[:10]
    differs: int | None = None
    for row in await db.chat_printed_rows(patient_id=patient_id, code=code):
        span = _span(row.get("occurred_at"), _meta(row.get("metadata_json")))
        if span is None or not (span[0] <= day <= span[1]):
            continue
        if _same_value(stmt, row):
            return "same_as_document", row["id"]
        if differs is None:
            differs = row["id"]
    return (DIFFERS_FROM_DOCUMENT, differs) if differs is not None else (None, None)


# ── derivation ─────────────────────────────────────────────────────────────


def _effective_value(stmt: dict) -> dict:
    """The value a derived fact carries: the said one, or the person's
    correction for a corrected statement."""
    base = {
        k: stmt.get(k)
        for k in (
            "value_num", "value_text", "value_comparator", "unit_canonical",
            "effective_date", "date_precision",
        )
    }  # fmt: skip
    if stmt.get("confirmation_state") == "corrected":
        correction = _meta(stmt.get("correction_json"))
        base.update({k: correction[k] for k in base if k in correction})
    return base


def _desired(stmt: dict, codes: dict[str, dict]) -> dict | None:
    """The ``clinical_records`` row this statement derives now, or None."""
    if stmt.get("status") != "active" or stmt.get("confirmation_state") == "dismissed":
        return None
    kind, code = stmt.get("kind"), stmt.get("code")
    code_row = codes.get(code or "")
    if kind not in DERIVED_KINDS or code_row is None:
        return None
    if code_row.get("category") not in DERIVED_KINDS[kind]:
        return None
    if stmt.get("document_relation") == "same_as_document":
        return None  # the printed value stands; the said one is hidden behind it
    said = {
        k: stmt.get(k)
        for k in ("value_num", "value_text", "value_comparator", "unit_canonical",
                  "effective_date", "date_precision")
    }  # fmt: skip
    value = _effective_value(stmt)
    if value["value_num"] is None and value["value_text"] is None:
        return None
    if value["date_precision"] not in ("day", "datetime") or not value["effective_date"]:
        return None
    if said["date_precision"] not in ("day", "datetime") or not said["effective_date"]:
        return None
    verification = _VERIFICATION_OF.get(stmt.get("confirmation_state") or "none", "unverified")
    client = stmt.get("client_kind") or "other"
    meta: dict = {
        "source_statement_id": stmt["id"],
        "statement_uuid": stmt["statement_uuid"],
        "authored_by": "assistant",
        "client_kind": client,
        "date_source": stmt.get("date_source"),
    }
    if verification == "unverified":
        reasons = [SAID_IN_CHAT]
        if stmt.get("document_relation") == DIFFERS_FROM_DOCUMENT:
            reasons.append(DIFFERS_FROM_DOCUMENT)
        meta["unverified_reasons"] = reasons
    if stmt.get("document_relation") == DIFFERS_FROM_DOCUMENT:
        meta["document_conflict_record_id"] = stmt.get("document_record_id")
    if stmt.get("confirmation_state") == "corrected":
        meta["corrected_from"] = {k: said[k] for k in said if said[k] != value[k]}
    at = value["effective_date"]
    day = at[:10]
    row = {
        "record_type": code_row.get("category"),
        "code": code,
        "occurred_at": at,
        "value_num": value["value_num"],
        "value_text": value["value_text"],
        "value_comparator": value["value_comparator"],
        "unit": value["unit_canonical"],
        "value_canonical": value["value_num"],
        "unit_canonical": value["unit_canonical"],
        "effective_start": day if value["date_precision"] == "day" else at,
        "effective_end": day if value["date_precision"] == "day" else at,
        "effective_precision": value["date_precision"],
        "result_status": DERIVED_RESULT_STATUS,
        "extracted_by": f"assistant:{client}",
        "verification": verification,
        # the id follows what was first SAID, so a correction keeps the fact's id
        "fhir_id": fact_identity.chat_fact_id(
            stmt["patient_id"], code=code, when=said["effective_date"], value_key=value_key(said)
        ),
    }
    digest_src = {k: row[k] for k in row if k != "fhir_id"} | {"meta": meta}
    meta["digest"] = hashlib.sha256(
        json.dumps(digest_src, sort_keys=True, default=str).encode()
    ).hexdigest()[:32]
    row["metadata_json"] = json.dumps(meta, ensure_ascii=False, sort_keys=True)
    return row


async def _reconcile(db, patient_id: str, stmt: dict, codes: dict, agent: str) -> str:
    """Bring the statement's derived fact in line with the statement.
    Returns ``inserted`` | ``versioned`` | ``unchanged`` | ``removed`` |
    ``kept_protected`` | ``id_taken`` | ``none``."""
    want = _desired(stmt, codes)
    have = await db.chat_derived_row(patient_id=patient_id, statement_id=stmt["id"])
    dismissed = stmt.get("confirmation_state") == "dismissed"
    gone = stmt.get("status") != "active" or dismissed
    if want is None:
        if have is None:
            return "none"
        if have["verification"] in _PROTECTED and not gone:
            return "kept_protected"  # a person's decision is never undone by a rebuild
        reason = (
            "chat statement retracted" if stmt.get("status") == "retracted"
            else "chat statement dismissed" if dismissed
            else "chat statement: printed value of the same day stands"
        )  # fmt: skip
        await db.soft_delete_chat_fact(
            patient_id=patient_id, record_id=have["id"], agent=agent, reason=reason
        )
        return "removed"
    if have is not None:
        if have["verification"] in _PROTECTED and want["verification"] not in _PROTECTED:
            return "kept_protected"  # never downgrade a confirmed fact
        digest = _meta(want["metadata_json"]).get("digest")
        if _meta(have["metadata_json"]).get("digest") == digest and (
            have["verification"] == want["verification"]
        ):
            return "unchanged"
        await db.soft_delete_chat_fact(
            patient_id=patient_id, record_id=have["id"], agent=agent,
            reason="chat statement: new version of the derived fact",
        )  # fmt: skip
    taken = await db.chat_fact_id_taken(patient_id=patient_id, fhir_id=want["fhir_id"])
    if taken is not None and _meta(taken["metadata_json"]).get("source_statement_id") != stmt["id"]:
        return "id_taken"  # another writer holds this id: never replaced
    version = await db.chat_fact_next_version(patient_id=patient_id, fhir_id=want["fhir_id"])
    await db.insert_chat_fact(
        patient_id=patient_id, row=want, statement_id=stmt["id"], agent=agent, version=version
    )
    return "versioned" if have is not None else "inserted"


async def _codes(db) -> dict[str, dict]:
    return {r["code"]: r for r in await db.fact_code_vocabulary()}


async def _require_patient(db, patient_id: str) -> None:
    require_patient_id(patient_id)
    if not await db.chat_patient_active(patient_id=patient_id):
        raise ChatStoreError("not_found")  # an unknown / inactive patient


def _receipt(index: int, stmt: dict, result: str, fact: str | None = None) -> dict:
    """What a caller learns about one item: never seen_count, never text."""
    out = {
        "index": index,
        "statement_id": stmt["statement_uuid"],
        "result": result,
        "document_relation": stmt.get("document_relation"),
    }
    if fact is not None:
        out["fact"] = fact
    return out


# ── public API ─────────────────────────────────────────────────────────────


async def save(
    db,
    *,
    patient_id: str,
    items: list,
    grant_key_hash: str,
    client_kind: str,
    created_by: str,
) -> dict:
    """Store already tidied items for one record, in ONE transaction.

    ``grant_key_hash`` is the keyed hash of the caller's OAuth grant family or
    key id; ``client_kind`` the verified client kind; ``created_by`` the review
    agent (``assistant:<client kind>:<who>``). Raises ``ChatStoreError``
    (``not_found``, ``storage_key_missing``, ``too_many_items``,
    ``invalid_item`` + index/field, ``external_id_reused`` + index,
    ``daily_limit``, ``live_cap_reached``) before anything is written.

    Returns ``{"results": [receipt per item], "counts": {...}}``; a receipt's
    ``result`` is ``stored`` | ``duplicate`` | ``replayed``."""
    if not isinstance(items, list) or not items:
        raise ChatStoreError("invalid_input")
    if len(items) > MAX_ITEMS_PER_CALL:
        raise ChatStoreError("too_many_items")
    if not isinstance(grant_key_hash, str) or not grant_key_hash:
        raise ChatStoreError("invalid_input")
    if client_kind not in CLIENT_KINDS:
        client_kind = "other"
    if not isinstance(created_by, str) or not created_by:
        raise ChatStoreError("invalid_input")
    _key()  # fail closed before any read
    async with _LOCK:
        await _require_patient(db, patient_id)
        codes = await _codes(db)
        now = _now()
        checked = [_validate(item, i, codes, now) for i, item in enumerate(items)]
        # idempotency first: a replay writes nothing, a reused key refuses the call
        plans: list[tuple[str, dict, dict | None]] = []
        for i, v in enumerate(checked):
            v["payload_hash"] = _keyed(_payload(v), "payload")
            v["content_hash"] = _keyed(_content(v), "content")
            earlier = None
            if v["external_id"] is not None:
                earlier = await db.chat_statement_by_external(
                    patient_id=patient_id, grant_key_hash=grant_key_hash,
                    external_id=v["external_id"],
                )  # fmt: skip
            if earlier is not None:
                if not hmac.compare_digest(earlier["payload_hash"], v["payload_hash"]):
                    raise ChatStoreError("external_id_reused", index=i)
                plans.append(("replay", v, earlier))
            else:
                plans.append(("write", v, None))
        ids = [v["external_id"] for _, v, _ in plans if v["external_id"]]
        if len(ids) != len(set(ids)):
            index = next(i for i, x in enumerate(checked) if ids.count(x["external_id"]) > 1)
            raise ChatStoreError("external_id_reused", index=index)
        writes = sum(1 for kind, _, _ in plans if kind == "write")
        day_start = now.strftime("%Y-%m-%dT00:00:00Z")
        counts_now = await db.chat_statement_counts(patient_id=patient_id, since=day_start)
        if counts_now["today"] + writes > MAX_PER_DAY:
            raise ChatStoreError("daily_limit")
        if counts_now["active"] + writes > live_cap():
            raise ChatStoreError("live_cap_reached")
        results: list[dict] = []
        counts = {"stored": 0, "duplicate": 0, "replayed": 0, "derived": 0}
        try:
            for i, (kind, v, earlier) in enumerate(plans):
                if kind == "replay":
                    target = earlier
                    if earlier.get("duplicate_of_id"):
                        target = (
                            await db.chat_statement_by_id(
                                patient_id=patient_id, statement_id=earlier["duplicate_of_id"]
                            )
                            or earlier
                        )
                    counts["replayed"] += 1
                    results.append(_receipt(i, target, "replayed"))
                    continue
                active = await db.chat_statement_by_content(
                    patient_id=patient_id, content_hash=v["content_hash"]
                )
                if active is not None:
                    await db.bump_chat_statement_seen(
                        patient_id=patient_id, statement_id=active["id"]
                    )
                    if v["external_id"] is not None:
                        await _insert(db, patient_id, v, grant_key_hash, client_kind, created_by,
                                      duplicate_of=active["id"])  # fmt: skip
                    counts["duplicate"] += 1
                    results.append(_receipt(i, active, "duplicate"))
                    continue
                stmt = await _insert(db, patient_id, v, grant_key_hash, client_kind, created_by)
                outcome = await _reconcile(db, patient_id, stmt, codes, created_by)
                if outcome in ("inserted", "versioned"):
                    counts["derived"] += 1
                counts["stored"] += 1
                results.append(_receipt(i, stmt, "stored", fact=outcome))
            await db.db.commit()
        except BaseException:
            await db.db.rollback()
            raise
    logger.info(
        "chat_store: save stored=%d duplicate=%d replayed=%d derived=%d",
        counts["stored"], counts["duplicate"], counts["replayed"], counts["derived"],
    )  # fmt: skip
    return {"results": results, "counts": counts}


async def preview(
    db,
    *,
    patient_id: str,
    items: list,
    grant_key_hash: str | None = None,
) -> dict:
    """What :func:`save` would do with these items, writing NOTHING (#1560).

    The same validation, idempotency lookup, content dedupe and printed
    comparison as ``save``, read-only. Without a hash key (no
    ``HOLDING_STORE_SECRET``, e.g. the play cell) or without a grant key the
    idempotency and content dedupe cannot be checked: the receipt then says
    ``dedupe: "unchecked"``. A per-item validation failure is that item's
    ``result: "invalid"`` (``error`` + ``field``), never a raised error.

    Returns ``{"results": [...]}``; ``result`` is ``would_store`` |
    ``duplicate`` | ``replayed`` | ``external_id_reused`` | ``invalid``."""
    if not isinstance(items, list) or not items:
        raise ChatStoreError("invalid_input")
    if len(items) > MAX_ITEMS_PER_CALL:
        raise ChatStoreError("too_many_items")
    await _require_patient(db, patient_id)
    codes = await _codes(db)
    now = _now()
    keyed = bool(grant_key_hash) and storage_available()
    results: list[dict] = []
    seen_ext: set[str] = set()
    seen_content: set[str] = set()
    for i, item in enumerate(items):
        try:
            v = _validate(item, i, codes, now)
        except ChatStoreError as exc:
            results.append({"index": i, "result": "invalid", "error": exc.code, "field": exc.field})
            continue
        relation, record_id = await _document_relation(db, patient_id, v)
        out: dict = {"index": i, "result": "would_store", "document_relation": relation,
                     "document_record_id": record_id,
                     "dedupe": "checked" if keyed else "unchecked"}  # fmt: skip
        if keyed:
            payload_hash = _keyed(_payload(v), "payload")
            content_hash = _keyed(_content(v), "content")
            ext = v["external_id"]
            if ext is not None and ext in seen_ext:
                out["result"] = "external_id_reused"
            elif (
                ext is not None
                and (
                    earlier := await db.chat_statement_by_external(
                        patient_id=patient_id, grant_key_hash=grant_key_hash, external_id=ext
                    )
                )
                is not None
            ):
                same = hmac.compare_digest(earlier["payload_hash"], payload_hash)
                out["result"] = "replayed" if same else "external_id_reused"
                if same:
                    out["statement_id"] = earlier["statement_uuid"]
            elif (
                content_hash in seen_content
                or (
                    await db.chat_statement_by_content(
                        patient_id=patient_id, content_hash=content_hash
                    )
                )
                is not None
            ):
                out["result"] = "duplicate"
            if ext is not None:
                seen_ext.add(ext)
            seen_content.add(content_hash)
        results.append(out)
    return {"results": results}


async def _insert(
    db,
    patient_id: str,
    v: dict,
    grant_key_hash: str,
    client_kind: str,
    created_by: str,
    *,
    duplicate_of: int | None = None,
) -> dict:
    """Insert one statement row (sealing its text) and return it as stored."""
    row_uuid = str(uuid.uuid4())
    relation, record_id = (None, None)
    if duplicate_of is None:
        relation, record_id = await _document_relation(db, patient_id, v)
    text = v["_text"] if duplicate_of is None else {}
    row = {
        **{
            k: v[k]
            for k in (
                "kind",
                "code",
                "value_num",
                "value_text",
                "value_comparator",
                "unit_canonical",
                "effective_date",
                "date_precision",
                "date_source",
                "external_id",
                "split_of",
                "unit_source",
                "composite_key",
                "composite_components",
                "payload_hash",
                "content_hash",
            )
        },  # fmt: skip
        "row_uuid": row_uuid,
        "statement_uuid": str(uuid.uuid4()),
        "grant_key_hash": grant_key_hash,
        "text_enc": seal(text, patient_id, row_uuid) if text else None,
        "client_kind": client_kind,
        "created_by": created_by,
        "status": "superseded" if duplicate_of is not None else "active",
        "duplicate_of_id": duplicate_of,
        "confirmation_state": "none",
        "document_relation": relation,
        "document_record_id": record_id,
        "seen_count": 1,
        "last_said_at": _now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "created_at": _now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "version": 1,
    }
    new_id = await db.insert_chat_statement(patient_id=patient_id, row=row)
    stored = await db.chat_statement_by_id(patient_id=patient_id, statement_id=new_id)
    return stored


async def rebuild(db, *, patient_id: str, agent: str = "chat-store:rebuild") -> dict:
    """Re-derive every fact of the record from its statements: the printed
    comparison again (a document that arrived later now hides a said value),
    then each derived fact reconciled with its statement and its confirmation.
    Idempotent: a second run changes nothing. Never downgrades a confirmed fact."""
    async with _LOCK:
        await _require_patient(db, patient_id)
        codes = await _codes(db)
        counts: dict[str, int] = {}
        try:
            for stmt in await db.chat_statements_of_patient(patient_id=patient_id):
                if stmt["status"] == "active":
                    relation, record_id = await _document_relation(db, patient_id, stmt)
                    if (relation, record_id) != (
                        stmt.get("document_relation"),
                        stmt.get("document_record_id"),
                    ):
                        await db.update_chat_statement(
                            patient_id=patient_id, statement_id=stmt["id"],
                            fields={"document_relation": relation,
                                    "document_record_id": record_id},
                            expected_version=stmt["version"],
                        )  # fmt: skip
                        stmt = await db.chat_statement_by_id(
                            patient_id=patient_id, statement_id=stmt["id"]
                        )
                outcome = await _reconcile(db, patient_id, stmt, codes, agent)
                counts[outcome] = counts.get(outcome, 0) + 1
            await db.db.commit()
        except BaseException:
            await db.db.rollback()
            raise
    summary = ",".join(f"{k}={v}" for k, v in sorted(counts.items()))
    logger.info("chat_store: rebuild %s", summary)
    return counts


async def retract(db, *, patient_id: str, statement_id: str, reason: str, actor: str) -> dict:
    """Retract one statement (soft). Only an ACTIVE, UNCONFIRMED statement of
    the same owner (``owner_of(actor) == owner_of(created_by)``); anything else
    is ``not_retractable``; a foreign or unknown id is ``not_found``. Its
    derived fact is soft-deleted with an audit row."""
    if reason not in RETRACT_REASONS:
        raise ChatStoreError("invalid_input", field="reason")
    async with _LOCK:
        await _require_patient(db, patient_id)
        if not isinstance(statement_id, str):
            raise ChatStoreError("not_found")
        stmt = await db.chat_statement_by_uuid(patient_id=patient_id, statement_uuid=statement_id)
        if stmt is None or stmt["status"] == "superseded":
            raise ChatStoreError("not_found")
        if stmt["status"] == "retracted":
            return {"statement_id": statement_id, "result": "already_retracted"}
        owner = owner_of(actor)
        if (
            stmt["confirmation_state"] != "none"
            or owner in _ANONYMOUS_OWNERS
            or owner != owner_of(stmt["created_by"])
        ):
            raise ChatStoreError("not_retractable")
        derived = await db.chat_derived_row(patient_id=patient_id, statement_id=stmt["id"])
        if derived is not None and derived["verification"] in _PROTECTED:
            raise ChatStoreError("not_retractable")  # a person confirmed the fact itself
        codes = await _codes(db)
        try:
            ok = await db.update_chat_statement(
                patient_id=patient_id, statement_id=stmt["id"],
                fields={"status": "retracted", "retract_reason": reason,
                        "retracted_at": _now().strftime("%Y-%m-%dT%H:%M:%SZ")},
                expected_version=stmt["version"],
            )  # fmt: skip
            if not ok:
                raise ChatStoreError("conflict")
            stmt = await db.chat_statement_by_id(patient_id=patient_id, statement_id=stmt["id"])
            outcome = await _reconcile(db, patient_id, stmt, codes, actor)
            await db.db.commit()
        except BaseException:
            await db.db.rollback()
            raise
    logger.info("chat_store: retract fact=%s", outcome)
    return {"statement_id": statement_id, "result": "retracted", "fact": outcome}


async def set_confirmation(
    db,
    *,
    patient_id: str,
    statement_id: str,
    state: str,
    channel: str,
    agent: str,
    correction: dict | None = None,
    expected_version: int | None = None,
) -> dict:
    """A person's decision on one statement (the confirmation card, #1552):
    ``confirmed`` | ``corrected`` (with ``correction``: the corrected
    structured fields) | ``dismissed``; its derived fact follows at once.
    ``expected_version`` (the dashboard card, #1562): the version the person
    saw; another stored version is ``conflict`` and nothing is written."""
    if state not in CONFIRMATION_STATES or state == "none":
        raise ChatStoreError("invalid_input", field="state")
    if channel not in CONFIRMED_CHANNELS:
        raise ChatStoreError("invalid_input", field="channel")
    allowed = {"value_num", "value_text", "value_comparator", "unit_canonical",
               "effective_date", "date_precision"}  # fmt: skip
    if state == "corrected":
        if not isinstance(correction, dict) or not correction or set(correction) - allowed:
            raise ChatStoreError("invalid_input", field="correction")
    elif correction is not None:
        raise ChatStoreError("invalid_input", field="correction")
    async with _LOCK:
        await _require_patient(db, patient_id)
        stmt = await db.chat_statement_by_uuid(patient_id=patient_id, statement_uuid=statement_id)
        if stmt is None or stmt["status"] != "active":
            raise ChatStoreError("not_found")
        if expected_version is not None and stmt["version"] != expected_version:
            raise ChatStoreError("conflict")
        codes = await _codes(db)
        if state == "corrected":
            merged = {**_effective_value(stmt), **correction}
            probe = TidyItem(kind=stmt["kind"], code=stmt["code"], date_source="said",
                             **{k: merged[k] for k in allowed})  # fmt: skip
            v = _validate(probe, 0, codes, _now())
            correction = {k: v[k] for k in allowed}
        try:
            ok = await db.update_chat_statement(
                patient_id=patient_id, statement_id=stmt["id"],
                fields={"confirmation_state": state, "confirmed_channel": channel,
                        "confirmed_at": _now().strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "correction_json": json.dumps(correction, sort_keys=True)
                        if correction else None},
                expected_version=stmt["version"],
            )  # fmt: skip
            if not ok:
                raise ChatStoreError("conflict")
            await _composite_review(db, patient_id, stmt["id"], state, channel)
            stmt = await db.chat_statement_by_id(patient_id=patient_id, statement_id=stmt["id"])
            outcome = await _reconcile(db, patient_id, stmt, codes, agent)
            await db.db.commit()
        except BaseException:
            await db.db.rollback()
            raise
    return {"statement_id": statement_id, "result": state, "fact": outcome}


async def _composite_review(db, patient_id: str, statement_id: int, state: str,
                            channel: str) -> None:  # fmt: skip
    """#1582: a part of a learned composite split counts one confirmation of
    that row when a PERSON (the dashboard channel) confirms it as is; a
    dismissal takes its own back. An assistant's confirmation never counts (a
    model mapping shared by every record must never certify itself), and a
    correction neither counts nor takes back (it changes the value, never the
    code)."""
    if state == "confirmed" and channel == CHANNEL_PERSON_CONFIRMATION:
        confirmed = True
    elif state == "dismissed":
        confirmed = False
    else:
        return
    count = await db.set_composite_confirmation(
        patient_id=patient_id, statement_id=statement_id, confirmed=confirmed
    )
    if count is not None:
        outcome = f"state={state} confirmations={count}"  # codes and a count only
        logger.info("chat_store: composite_confirmation %s", outcome)


def item_fields() -> tuple[str, ...]:
    """The field names of :class:`TidyItem` (for the tidy step and its tests)."""
    return tuple(f.name for f in fields(TidyItem))


def item_as_dict(item: TidyItem) -> dict:
    return asdict(item)

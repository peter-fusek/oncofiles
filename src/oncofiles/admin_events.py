"""Administrative events with a validity period (#1674): sick leave, benefit
decisions, disability assessments, insurance, other paperwork.

* **Events are stored, the state is derived.** A row says what happened
  (started, extended, ended, decided). :func:`periods` puts the rows of a kind
  in order and says since when and until when it holds, so an extension never
  leaves an old state behind and a start told later falls into its place.
* **What is not known is said.** :func:`periods` names the missing dates of a
  sick leave (``missing``); no date is ever guessed. A period past its end
  without an ``ended`` event is ``end_passed``, not "ended": the record only
  shows that the paper ran out.
* **Written by the person through an assistant**: the admin kinds of
  ``health_facts_save``, with its receipts, unverified until the person
  confirms. Text is sealed AES-GCM; logs carry counts and codes only.
* **Private**: shown to the record's caregiver only, never on a public link nor
  to a viewer or a read-only key. Reported as said, no legal reading of it.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

KINDS = (
    "sick_leave", "benefit_decision", "disability_assessment", "insurance", "admin_other",
)  # fmt: skip
ACTIONS = ("started", "extended", "ended", "decided")
FORMS = ("paper", "electronic")
STATUSES = ("active", "retracted")
RETRACT_REASONS = ("wrong", "duplicate", "not_mine", "outdated")
DATE_FIELDS = ("event_date", "valid_from", "valid_until")
# states of a period (derived, never stored)
ACTIVE, UPCOMING, ENDED = "active", "upcoming", "ended"
END_PASSED, END_UNKNOWN = "end_passed", "end_unknown"

ISSUED_BY_MAX = 80
MAX_PER_DAY = 50
MAX_AHEAD = timedelta(days=366 * 10)
END_PASSED_DAYS = 30
_RANK = {"started": 0, "decided": 0, "extended": 1, "ended": 2}
_REQUIRED = ("external_id", "kind", "name_as_said", "said_span", "action")
_OPTIONAL = ("when_as_said", "when_iso", "valid_from", "valid_until", "issued_by", "document_form")
_LIMITS = {
    "name_as_said": 80, "said_span": 120, "issued_by": ISSUED_BY_MAX, "when_as_said": 60,
    "when_iso": 10, "valid_from": 10, "valid_until": 10,
}  # fmt: skip
_MAGIC = b"AE1"
_LOCK = asyncio.Lock()
MISSING_HINT = (
    "Saved. The record does not know the dates in `missing`: ask the person once and send "
    "the answer as another item (a start as action 'started'). Never guess a date."
)


@dataclass
class Tidied:
    """One admin item after :func:`tidy`: ``value`` when it may be stored."""

    outcome: str
    reason: str | None = None
    field: str | None = None
    value: dict | None = None


# ── input ──────────────────────────────────────────────────────────────────


def is_admin_item(item: Any) -> bool:
    return isinstance(item, dict) and item.get("kind") in KINDS


def _iso(value: str) -> date | None:
    try:
        return date.fromisoformat(value) if len(value) == 10 else None
    except ValueError:
        return None


def tidy(item: dict, ctx) -> Tidied:
    """Check and normalise one item. ``ctx`` is a ``chat_tidy.TidyContext``
    (today, birth date). Never raises for bad input and never guesses: an
    unclear date is asked back, a missing one stays missing."""
    from oncofiles import chat_tidy as ct
    from oncofiles.chat import dates as chat_dates

    clean: dict[str, str] = {}
    for name in item:
        if name not in _REQUIRED + _OPTIONAL:
            return Tidied(ct.OUTCOME_INVALID, "unknown_field", str(name)[:64])
    for name in _REQUIRED + _OPTIONAL:
        raw = item.get(name)
        if raw is not None and not isinstance(raw, str):
            return Tidied(ct.OUTCOME_INVALID, "invalid_value", name)
        text = ct.sanitize_text(raw)
        if not text:
            if name in _REQUIRED:
                return Tidied(ct.OUTCOME_INVALID, "missing_field", name)
            continue
        if len(text) > _LIMITS.get(name, 64):
            return Tidied(ct.OUTCOME_INVALID, "too_long", name)
        if code := ct.refusal_code(text):
            return Tidied(ct.OUTCOME_REFUSED, code, name)
        clean[name] = text
    if not ct._EXTERNAL_ID_RE.fullmatch(clean["external_id"]):
        return Tidied(ct.OUTCOME_INVALID, "invalid_value", "external_id")
    if clean["action"] not in ACTIONS:
        return Tidied(ct.OUTCOME_INVALID, "invalid_value", "action")
    if clean.get("document_form") not in (None, *FORMS):
        return Tidied(ct.OUTCOME_INVALID, "invalid_value", "document_form")

    out: dict[str, Any] = {k: clean.get(k) for k in ("external_id", "kind", "action",
                                                     "document_form")}  # fmt: skip
    sources: dict[str, str] = {}
    try:
        day, precision, source = ct._resolve_date(
            clean.get("when_as_said"), clean.get("when_iso"), ctx
        )
    except ct._Stop as stop:
        return Tidied(stop.outcome, stop.reason, stop.field_name)
    if precision == "month":  # a period needs days
        return Tidied(ct.OUTCOME_NEEDS_INFO, "date_ambiguous", "when_as_said")
    out["event_date"] = day
    if day:
        sources["event_date"] = source
    said_days = {str(w.start) for w in chat_dates.parse(clean["said_span"], ctx.today) if w.single}
    for name in ("valid_from", "valid_until"):
        out[name] = None
        if name not in clean:
            continue
        parsed = _iso(clean[name])
        if parsed is None or parsed.year < ct.MIN_YEAR or parsed == ctx.birth_date:
            return Tidied(ct.OUTCOME_NEEDS_INFO, "date_ambiguous", name)
        if parsed > ctx.today + MAX_AHEAD:
            return Tidied(ct.OUTCOME_NEEDS_INFO, "date_ambiguous", name)
        out[name] = parsed.isoformat()
        sources[name] = "said" if out[name] in said_days else "assistant_resolved"
    # a start is the first day, an end the last one: the same date, not a guess
    edge = {"started": "valid_from", "ended": "valid_until"}.get(out["action"])
    if edge and out[edge] is None and day:
        out[edge], sources[edge] = day, "derived"
    if out["valid_from"] and out["valid_until"] and out["valid_from"] > out["valid_until"]:
        return Tidied(ct.OUTCOME_NEEDS_INFO, "date_ambiguous", "valid_until")
    out["date_sources"] = sources
    out["text"] = {k: clean[k] for k in ("name_as_said", "said_span", "issued_by") if k in clean}
    return Tidied(ct.OUTCOME_TIDIED, value=out)


# ── sealed text ────────────────────────────────────────────────────────────


def _aad(patient_id: str, row_uuid: str) -> bytes:
    if not patient_id or not row_uuid:
        raise ValueError("patient and row required")
    return f"admin|{patient_id}|{row_uuid}".encode()


def _seal(text: dict, patient_id: str, row_uuid: str) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from oncofiles.secrets_keys import admin_event_key

    nonce = os.urandom(12)
    raw = json.dumps(text, ensure_ascii=False, sort_keys=True).encode()
    return (
        _MAGIC + nonce + AESGCM(admin_event_key()).encrypt(nonce, raw, _aad(patient_id, row_uuid))
    )


def open_text(row: dict, patient_id: str) -> dict | None:
    """The sealed text fields, or None when they cannot be opened."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from oncofiles.secrets_keys import admin_event_key

    try:
        blob = bytes(row["text_enc"])
        if not blob.startswith(_MAGIC):
            return None
        nonce, body = blob[3:15], blob[15:]
        out = json.loads(
            AESGCM(admin_event_key()).decrypt(nonce, body, _aad(patient_id, row["row_uuid"]))
        )
        return out if isinstance(out, dict) else None
    except Exception:  # noqa: BLE001 - no key, a wrong key, a tampered blob
        return None


def export_row(row: dict, patient_id: str) -> dict:
    """One exported row (#856): readable columns plus the text decrypted."""
    out = {k: v for k, v in row.items() if k not in ("text_enc", "row_uuid")}
    out["text"] = open_text(row, patient_id)
    if out["text"] is None:
        out["text_unreadable"] = True
    return out


def _keyed(payload: dict, purpose: str) -> str:
    from oncofiles.secrets_keys import admin_event_hash_key

    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hmac.new(admin_event_hash_key(), f"{purpose}|{raw}".encode(), hashlib.sha256).hexdigest()


# ── saving ─────────────────────────────────────────────────────────────────


async def save(
    db,
    *,
    patient_id: str,
    value: dict,
    grant_key_hash: str | None,
    client_kind: str,
    created_by: str,
    dry_run: bool = False,
) -> tuple[str, dict | None]:
    """Store one tidied event. Returns (result, row): ``stored`` |
    ``duplicate`` (the same event is there) | ``replayed`` (the same item sent
    again) | ``external_id_reused`` | ``daily_limit`` | ``would_store``."""
    payload = _keyed({k: v for k, v in value.items() if k != "external_id"}, "payload")
    content = _keyed({k: value[k] for k in ("kind", "action", *DATE_FIELDS)}, "content")
    async with _LOCK:
        if grant_key_hash:
            earlier = await db.admin_event_by_external(
                patient_id=patient_id, grant_key_hash=grant_key_hash,
                external_id=value["external_id"],
            )  # fmt: skip
            if earlier is not None:
                same = hmac.compare_digest(earlier["payload_hash"], payload)
                return ("replayed", earlier) if same else ("external_id_reused", None)
        active = await db.admin_event_by_content(patient_id=patient_id, content_hash=content)
        if active is not None:
            return "duplicate", active
        today = datetime.now(UTC).strftime("%Y-%m-%dT00:00:00Z")
        if await db.admin_events_saved_since(patient_id=patient_id, since=today) >= MAX_PER_DAY:
            return "daily_limit", None
        if dry_run:
            return "would_store", None
        row_uuid = str(uuid.uuid4())
        row = await db.insert_admin_event(
            patient_id=patient_id,
            row={
                **{k: value[k] for k in ("external_id", "kind", "action", "document_form",
                                         *DATE_FIELDS)},
                "event_uuid": str(uuid.uuid4()),
                "row_uuid": row_uuid,
                "grant_key_hash": grant_key_hash,
                "payload_hash": payload,
                "content_hash": content,
                "date_sources_json": json.dumps(value["date_sources"], sort_keys=True),
                "text_enc": _seal(value["text"], patient_id, row_uuid),
                "verification": "unverified",
                "extracted_by": f"assistant:{client_kind}",
                "client_kind": client_kind,
                "created_by": created_by,
            },
        )  # fmt: skip
    logger.info("admin_events: stored=1")
    return "stored", row


async def retract(db, *, patient_id: str, event_uuid: str, reason: str) -> str:
    """Withdraw one event an assistant saved and the person has not confirmed."""
    row = await db.admin_event_by_uuid(patient_id=patient_id, event_uuid=event_uuid)
    if row is None:
        return "not_found"
    if row["status"] == "retracted":
        return "already_retracted"
    if not str(row["created_by"]).startswith("assistant:") or row["verification"] != "unverified":
        return "not_retractable"
    done = await db.retract_admin_event(patient_id=patient_id, event_uuid=event_uuid, reason=reason)
    return "retracted" if done else "not_retractable"


# ── a person's decision (the dashboard card, #1562) ─────────────────────────


def corrected_dates(row: dict, corrections: dict, ctx) -> dict | None:
    """``{valid_from, valid_until}`` after a correction (YYYY-MM-DD each), or
    None when it is no valid period. An empty field keeps the stored date."""
    out = {k: row[k] for k in ("valid_from", "valid_until")}
    for key, value in corrections.items():
        if not (text := (value or "").strip()):
            continue
        day = _iso(text)
        if day is None or day.year < 1900 or day > ctx.today + MAX_AHEAD or day == ctx.birth_date:
            return None
        out[key] = day.isoformat()
    if out["valid_from"] and out["valid_until"] and out["valid_from"] > out["valid_until"]:
        return None
    return out


async def review(
    db, *, patient_id: str, row: dict, action: str, dates: dict | None, agent: str
) -> bool:
    """Confirm, correct or dismiss ``row`` as the version it holds. False = it
    changed or was decided meanwhile."""
    if action == "dismiss":
        values = {"status": "retracted", "retract_reason": "wrong", "reviewed_by": agent,
                  "retracted_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}  # fmt: skip
    elif action == "correct" and dates:
        content = {"kind": row["kind"], "action": row["action"],
                   "event_date": row["event_date"], **dates}  # fmt: skip
        before = {k: row[k] for k in dates}
        values = {
            "verification": "corrected", "reviewed_by": agent,
            "valid_from_date": dates["valid_from"], "valid_until_date": dates["valid_until"],
            "corrected_from_json": json.dumps(before, sort_keys=True),
            "content_hash": _keyed(content, "content"),
        }  # fmt: skip
    else:
        values = {"verification": "verified", "reviewed_by": agent}
    return await db.review_admin_event(
        patient_id=patient_id, event_uuid=row["event_uuid"], expected_version=row["version"],
        values=values,
    )  # fmt: skip


# ── the derived state ──────────────────────────────────────────────────────


def _order(row: dict) -> tuple:
    first = ("valid_from", "event_date") if row["action"] == "started" else (
        "event_date", "valid_from", "valid_until")  # fmt: skip
    day = next((row[k] for k in first if row.get(k)), None) or str(row["created_at"])[:10]
    return day, _RANK[row["action"]], row["id"]


def _state(p: dict, today: str) -> str:
    if p["ended_on"]:
        return ENDED if p["ended_on"] < today else ACTIVE
    if p["valid_from"] and p["valid_from"] > today:
        return UPCOMING
    if p["valid_until"]:
        return END_PASSED if p["valid_until"] < today else ACTIVE
    return END_UNKNOWN


def periods(rows: list[dict], today: date) -> list[dict]:
    """The periods the events describe, newest first within a kind. Pure.

    ``started`` and ``decided`` open a period; ``extended`` moves the end of the
    open one, or opens one whose start is unknown; ``ended`` closes it. A second
    ``started`` with the same first day belongs to the same period."""
    out: list[dict] = []
    for kind in KINDS:
        cur: dict | None = None
        found: list[dict] = []
        for r in sorted((r for r in rows if r["kind"] == kind), key=_order):
            action = r["action"]
            opens = action in ("started", "decided")
            if opens and cur and action == "started" and cur["valid_from"] == r["valid_from"]:
                opens = False  # the same start told twice
            if opens or cur is None or cur["ended_on"] or cur["decided"]:
                cur = {"kind": kind, "valid_from": r["valid_from"] if opens else None,
                       "valid_until": None, "ended_on": None, "events": [],
                       "from_event": r if opens and r["valid_from"] else None,
                       "until_event": None,
                       "decided": action == "decided"}  # fmt: skip
                found.append(cur)
            if action == "ended":
                cur["ended_on"] = cur["valid_until"] = r["valid_until"] or r["event_date"]
                cur["until_event"] = r
            elif r["valid_until"]:
                cur["valid_until"], cur["until_event"] = r["valid_until"], r
            cur["events"].append(r)
        for p in reversed(found):
            p["state"] = _state(p, today.isoformat())
            p["missing"] = [
                f for f in ("valid_from", "valid_until") if kind == "sick_leave" and not p[f]
            ]
            del p["decided"]
            out.append(p)
    return out


def _weakest(period: dict) -> dict:
    """The event that speaks for the period's verification: a period counts as
    confirmed only when every event giving a date or a shown detail is."""
    giving = [e for e in (period["from_event"], period["until_event"]) if e]
    giving.append(period["events"][-1])  # its issuer, form and action are shown
    order = ("unverified", "machine", "corrected", "verified")
    return min(giving, key=lambda e: order.index(e["verification"]))


def view(period: dict, patient_id: str) -> dict:
    """One period as the read tools return it."""
    from oncofiles import vocab
    from oncofiles.fact_labels import verification_label
    from oncofiles.health_facts import clean_text

    last, weakest = period["events"][-1], _weakest(period)
    text = open_text(last, patient_id) or {}
    return {
        "kind": period["kind"],
        "label": {lang: vocab.label("admin_event_kind", period["kind"], lang)
                  for lang in ("sk", "en")},
        "state": period["state"],
        "valid_from": period["valid_from"],
        "valid_until": period["valid_until"],
        "missing": period["missing"],
        "last_action": last["action"],
        "last_event_date": last["event_date"],
        "issued_by": clean_text(text.get("issued_by"), ISSUED_BY_MAX),
        "document_form": last["document_form"],
        "source": "document" if last["source_document_id"] else "said",
        "source_document_id": last["source_document_id"],
        "verification": weakest["verification"],
        "verification_label": verification_label(
            weakest["verification"], weakest["extracted_by"], weakest["reviewed_by"]
        ),
        "event_ids": [e["event_uuid"] for e in period["events"]],
    }  # fmt: skip


async def current(db, patient_id: str, today: date | None = None) -> list[dict]:
    """The newest period of each kind plus every other one still running."""
    from oncofiles.chat import clock

    today = today or date.fromisoformat(clock.today())
    out, seen = [], set()
    for p in periods(await db.admin_event_rows(patient_id=patient_id), today):
        if p["kind"] not in seen or p["state"] in (ACTIVE, UPCOMING):
            out.append(view(p, patient_id))
        seen.add(p["kind"])
    return out


def worth_showing(item: dict, today: date) -> bool:
    """For the visit brief: everything still running, and a period whose paper
    ran out lately (an ended one, or an old one, is history)."""
    if item["state"] == END_PASSED:
        return item["valid_until"] >= (today - timedelta(days=END_PASSED_DAYS)).isoformat()
    return item["state"] != ENDED


def may_see(patient_id: str) -> bool:
    """The caregiver only: never a viewer of the record nor a read-only key."""
    from oncofiles.persistent_oauth import builder_key_for_caller, viewer_grants_for_caller

    return patient_id not in viewer_grants_for_caller() and builder_key_for_caller() is None

"""Administrative events read from documents, offered for confirmation (#1674).

The LOCAL model reads them (``curated.llm_extract_admin``); a person decides.

* **A suggestion is never part of the record.** It lives in its own table
  (``admin_event_suggestions``) and no reader of the record sees it. Only a
  confirmation on the dashboard card, with its Google step-up, writes the event
  into ``admin_events``.
* **One suggestion per event**, however many documents print it: the same kind,
  action and dates find the same row and add their document to it. An event the
  record already holds is not suggested, a dismissed one never comes back.
* **A contradiction is shown, never resolved.** :func:`effect` derives the
  periods with and without the event; when a date or a running period of the
  record would change, the card shows both.
* **The issuer is left out**: a name on a stamp or in handwriting is often
  misread and the check against the same misread text cannot see it.

The printed words are sealed AES-GCM; logs carry counts and codes only.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections import Counter
from datetime import date

from oncofiles import admin_events as ae

logger = logging.getLogger(__name__)

STATES = ("open", "accepted", "dismissed")
MAX_SOURCES = 10
EVIDENCE_MAX = 200
_CREATED_BY = "document"


def _content_hash(item: dict) -> str:
    return ae._keyed({k: item[k] for k in ("kind", "action", *ae.DATE_FIELDS)}, "content")


def sources_of(row: dict) -> list[dict]:
    try:
        found = json.loads(row["sources_json"])
    except ValueError:
        return []
    return [s for s in found if isinstance(s, dict) and isinstance(s.get("document_id"), int)]


async def suggest(
    db, *, patient_id: str, document_id: int, items: list[dict], extracted_by: str
) -> dict[str, int]:
    """Keep what one document prints. Counts per outcome: ``suggested`` |
    ``source_added`` (another document of a known one) | ``known`` (this
    document is listed already) | ``in_record`` | ``decided`` (accepted or
    dismissed before)."""
    from oncofiles.curated.llm_extract_admin import compare

    out: Counter = Counter()
    for item in items:
        source = {"document_id": document_id, "page": item.get("page_number")}
        content = _content_hash(item)
        async with ae._LOCK:
            row = await db.admin_suggestion_by_content(patient_id=patient_id, content_hash=content)
            if row is not None:
                known = sources_of(row)
                if row["state"] != "open":
                    out["decided"] += 1
                elif any(s["document_id"] == document_id for s in known):
                    out["known"] += 1
                elif len(known) < MAX_SOURCES and await db.add_admin_suggestion_source(
                    patient_id=patient_id, suggestion_uuid=row["suggestion_uuid"],
                    expected_version=row["version"], sources_json=json.dumps([*known, source]),
                ):  # fmt: skip
                    out["source_added"] += 1
                else:
                    out["known"] += 1
                continue
            stored = await db.admin_event_rows(patient_id=patient_id)
            if compare(item, stored) == "matches":
                out["in_record"] += 1
                continue
            row_uuid = str(uuid.uuid4())
            await db.insert_admin_suggestion(
                patient_id=patient_id,
                row={
                    "suggestion_uuid": str(uuid.uuid4()),
                    "row_uuid": row_uuid,
                    "content_hash": content,
                    "kind": item["kind"],
                    "action": item["action"],
                    "event_date": item["event_date"],
                    "valid_from_date": item["valid_from"],
                    "valid_until_date": item["valid_until"],
                    "sources_json": json.dumps([source]),
                    "text_enc": ae._seal(
                        {"evidence": str(item["evidence"])[:EVIDENCE_MAX]}, patient_id, row_uuid
                    ),
                    "extracted_by": extracted_by,
                },
            )
            out["suggested"] += 1
    logger.info("admin_suggestions: %s", dict(sorted(out.items())))
    return dict(sorted(out.items()))


# ── what a confirmation would change ───────────────────────────────────────


def _short(p: dict) -> dict:
    return {k: p[k] for k in ("valid_from", "valid_until", "state")}


def _ends_inside(item: dict, period: dict) -> bool:
    """An end printed for a day before the period the record knows runs out."""
    day = (item["valid_until"] or item["event_date"]) if item["action"] == "ended" else None
    return bool(
        day
        and period["valid_until"]
        and (period["valid_from"] or "") <= day < period["valid_until"]
    )


def effect(rows: list[dict], item: dict, today: date) -> dict | None:
    """``{before, after}`` (the periods of this kind, newest first) when the
    event contradicts the record, else None. It contradicts when a period of
    the record would lose one of its dates or stop running, or when the paper
    ends it earlier than the record does; filling in a date the record does not
    know is no contradiction. Pure."""
    same = [r for r in rows if r["kind"] == item["kind"]]
    new = {**{k: item[k] for k in ("kind", "action", *ae.DATE_FIELDS)},
           "id": max((r["id"] for r in same), default=0) + 1,
           "created_at": today.isoformat()}  # fmt: skip
    before = [_short(p) for p in ae.periods(same, today)]
    after = [_short(p) for p in ae.periods([*same, new], today)]

    def kept(old: dict) -> bool:
        return any(
            all(old[k] in (None, p[k]) for k in ("valid_from", "valid_until"))
            and not (old["state"] in (ae.ACTIVE, ae.UPCOMING) and p["state"] == ae.ENDED)
            for p in after
        )

    if all(kept(p) and not _ends_inside(item, p) for p in before):
        return None
    return {"before": before, "after": after}


# ── the card ───────────────────────────────────────────────────────────────


async def _live_documents(db, patient_id: str, rows: list[dict]) -> dict:
    from oncofiles import source_refs

    ids = sorted({s["document_id"] for r in rows for s in sources_of(r)})
    return await source_refs.document_rows(db, patient_id, ids)


def _open(row: dict, live: dict, stored: list[dict]) -> list[dict]:
    """The row's documents that still exist; none = nothing to decide on, also
    when the record holds the event already."""
    from oncofiles.curated.llm_extract_admin import compare

    if compare(row, stored) == "matches":
        return []
    return [s for s in sources_of(row) if s["document_id"] in live]


async def still_offered(db, patient_id: str, row: dict) -> bool:
    """Is this suggestion one the card would show now?"""
    stored = await db.admin_event_rows(patient_id=patient_id)
    return bool(_open(row, await _live_documents(db, patient_id, [row]), stored))


async def pending(db, patient_id: str) -> list[dict]:
    """The undecided suggestions as items of the confirmation card. Left out:
    one whose documents are all gone, and one whose event reached the record
    another way meanwhile (:func:`_open`)."""
    from oncofiles.chat import clock

    rows = await db.open_admin_suggestions(patient_id=patient_id)
    if not rows:
        return []
    today = date.fromisoformat(clock.today())
    stored = await db.admin_event_rows(patient_id=patient_id)
    live = await _live_documents(db, patient_id, rows)
    out = []
    for row in rows:
        if sources := _open(row, live, stored):
            out.append(_card_item(row, patient_id, sources, effect(stored, row, today)))
    return out


def _card_item(row: dict, patient_id: str, sources: list[dict], change: dict | None) -> dict:
    from oncofiles.health_facts import clean_text

    text = ae.open_text(row, patient_id) or {}
    return {
        "statement_id": row["suggestion_uuid"],
        "version": row["version"],
        "kind": row["kind"],
        "admin": {
            "action": row["action"],
            **{k: row[k] for k in ae.DATE_FIELDS},
            "issued_by": None,
            "document_form": None,
        },
        "client_kind": None,
        "saved_day": str(row["created_at"])[:10],
        "flags": [],
        "conflict": None,
        "document": {
            "evidence": clean_text(text.get("evidence"), EVIDENCE_MAX),
            "sources": sources,
            "changes_record": change,
        },
    }


async def review(
    db, *, patient_id: str, row: dict, action: str, dates: dict | None, agent: str
) -> bool:
    """The person's decision on the version they saw. Confirm and correct write
    the event into the record; dismiss only closes the suggestion. False = it
    was decided, changed, or is no longer offered; nothing was written."""
    async with ae._LOCK:  # one at a time with every other save of an event
        return await _review(
            db, patient_id=patient_id, row=row, action=action, dates=dates, agent=agent
        )


async def _review(db, *, patient_id: str, row: dict, action: str, dates, agent: str) -> bool:
    key = {"patient_id": patient_id, "suggestion_uuid": row["suggestion_uuid"],
           "expected_version": row["version"], "agent": agent}  # fmt: skip
    if action == "dismiss":
        return await db.decide_admin_suggestion(**key, event=None)
    stored = await db.admin_event_rows(patient_id=patient_id)
    sources = _open(row, await _live_documents(db, patient_id, [row]), stored)
    if not sources:
        return False
    corrected = dates if action == "correct" else None
    held = {k: row[k] for k in ("kind", "action", *ae.DATE_FIELDS)} | (corrected or {})
    content = _content_hash(held)
    if any(e["content_hash"] == content for e in stored):  # corrected to a known event
        return False
    row_uuid = str(uuid.uuid4())
    text = ae.open_text(row, patient_id) or {}
    event = {
        "event_uuid": row["suggestion_uuid"],
        "row_uuid": row_uuid,
        "grant_key_hash": _CREATED_BY,  # no connection saved it: no idempotency key
        "payload_hash": row["content_hash"],
        "content_hash": content,
        "kind": held["kind"],
        "action": held["action"],
        "event_date": held["event_date"],
        "valid_from_date": held["valid_from"],
        "valid_until_date": held["valid_until"],
        "date_sources_json": "{}",
        "text_enc": ae._seal(text, patient_id, row_uuid),
        "source_document_id": sources[0]["document_id"],
        "page_number": sources[0].get("page"),
        "verification": "corrected" if corrected else "verified",
        "extracted_by": row["extracted_by"],
        "client_kind": "other",
        "created_by": _CREATED_BY,
        "reviewed_by": agent,
        "corrected_from_json": (
            json.dumps({k: row[k] for k in corrected}, sort_keys=True) if corrected else None
        ),
    }
    return await db.decide_admin_suggestion(**key, event=event)

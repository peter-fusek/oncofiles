"""Outreach triggers, phase 2 (#1175): computed at read time, never sent.

For every OPEN lead (stage other than ``closed``) since its anchor (the
stage change, else its last update, else its creation):

* ``document``: a document of the patient received or dated after the
  anchor whose institution token, title or file name names the lead's
  institution (``visit_brief.place_matches``: folded, CamelCase split,
  every significant word's stem). A new report from a contacted place;
* ``state``: only for a lead whose ``trigger_type`` is ``state``: a record
  change after the anchor in the treatment / condition / imaging timeline
  (a new treatment line or cycle, a diagnosis, an imaging conclusion).

Facts only: kind, date, document id and category; never a value or text of
the record. At most ``MAX_SIGNALS_PER_LEAD`` per lead (``signals_omitted``).
Reads are sequential (one DB connection), bounded by the earliest anchor.
"""

from __future__ import annotations

from oncofiles.outreach import CLOSED

MAX_SIGNALS_PER_LEAD = 5
STATE_KINDS = ("treatment", "condition", "imaging")
_TIMELINE_LIMIT = 500


def _day(value) -> str | None:
    text = str(value or "")[:10]
    return text if len(text) == 10 else None


def anchor(lead: dict) -> str | None:
    """The day after which a change counts for this lead."""
    return (
        _day(lead.get("stage_at")) or _day(lead.get("updated_at")) or _day(lead.get("created_at"))
    )


def _doc_day(doc: dict) -> str | None:
    return _day(doc.get("created_at")) or _day(doc.get("document_date"))


def document_signals(lead: dict, docs: list[dict]) -> list[dict]:
    """Pure: documents after the lead's anchor that name its institution."""
    from oncofiles.tools.visit_brief import place_matches

    start, place = anchor(lead), (lead.get("institution") or "").strip()
    if not start or not place:
        return []
    out = []
    for d in docs:
        day = _doc_day(d)
        if not day or day <= start:
            continue
        row = {
            "doc_institution": d.get("institution"),
            "title": d.get("title") or d.get("filename"),
        }
        if place_matches(place, row):
            out.append({"type": "document", "document_id": d["id"], "date": day,
                        "category": d.get("category")})  # fmt: skip
    return out


def state_signals(lead: dict, rows: list[dict]) -> list[dict]:
    """Pure: treatment / condition / imaging timeline rows after the anchor,
    only for a lead waiting on a ``state`` trigger."""
    start = anchor(lead)
    if lead.get("trigger_type") != "state" or not start:
        return []
    out = []
    for r in rows:
        day = _day(r.get("at"))
        if r.get("kind") in STATE_KINDS and day and day > start:
            out.append({"type": "state", "kind": r["kind"], "date": day,
                        "document_id": r.get("source_document_id")})  # fmt: skip
    return out


async def signals(db, patient_id: str, leads: list[dict]) -> dict[int, dict]:
    """``{lead_id: {"signals": [...], "signals_omitted": n}}`` for open leads
    with at least one signal. Two bounded reads in all."""
    open_leads = [lead for lead in leads if lead.get("stage") != CLOSED and anchor(lead)]
    if not open_leads:
        return {}
    since = min(anchor(lead) for lead in open_leads)
    docs = await db.outreach_signal_documents(patient_id=patient_id, since=since)
    state_rows: list[dict] = []
    if any(lead.get("trigger_type") == "state" for lead in open_leads):
        state_rows = await db.timeline_rows(
            patient_id=patient_id, date_from=since, kinds=list(STATE_KINDS),
            limit=_TIMELINE_LIMIT,
        )  # fmt: skip
    out: dict[int, dict] = {}
    for lead in open_leads:
        found = document_signals(lead, docs) + state_signals(lead, state_rows)
        found.sort(key=lambda s: s["date"], reverse=True)
        if found:
            out[lead["id"]] = {
                "signals": found[:MAX_SIGNALS_PER_LEAD],
                "signals_omitted": max(0, len(found) - MAX_SIGNALS_PER_LEAD),
            }
    return out

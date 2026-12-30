"""Visit brief (#1258 phase 1): what is new since the last visit, facts only.

``visit_brief(since=None)`` collects, for one patient, what a person may want
to look at before a doctor's visit: new documents by category, lab values
measured since then next to the previous value of the same code, new imaging
conclusions as printed, planned dates from today on, and documents still
waiting for a person's review.

Facts only: every item carries its ``source_ref`` (``source_refs.build``) and
its verification; nothing is interpreted. No judgement or trend words, no
computed change: a value stands next to the previous one and the lab's own
flag. A flag computed from a generic range (the lab printed none, #929) says
so (``flag_source: generic`` + ``flag_note``). Unverified items say so.

``since`` (ISO date): the argument, else the day of the most recent PAST
visit in ``timeline_v`` (an encounter before today; planned and cancelled
ones never count), else ``DEFAULT_WINDOW_DAYS`` back. After a visit the
window starts the day after it (that day's results were at the visit);
otherwise it starts on ``since`` itself. ``window_start`` says which day.
With ``institution`` (and no ``since``) the anchor is the most recent past
visit whose place matches it (``since_source: last_visit_institution``): the
encounter's organisation / department code or name, its source document's
institution token or its title, compared folded (case and diacritics
dropped, CamelCase split) by whole text or by every significant word's
stem. No match: the default anchor, ``institution_match: none``. The default
anchor deliberately stays the most recent visit of any kind (no generic
signal tells a rehabilitation visit from a clinic visit).

Planned items printed more than once (the same day, kind and text from
repeated pages or several documents) are shown once
(``planned.duplicates_hidden``).

Bounded: every section is capped and says how many items it left out
(``omitted``). Read-only (SELECTs only). Patient scope through
``_resolve_patient_id`` (caregiver ACL, #497); an admin must pass
``patient_slug``. Device measurements (#1304) are not part of the lab section
(daily counts would crowd it out; they have no source document).
"""

from __future__ import annotations

import re
import unicodedata
from datetime import UTC, date, datetime, timedelta

from fastmcp import Context

from oncofiles import admin_events, document_stage, source_refs, vocab
from oncofiles.curated.facts_rules import _unit_key
from oncofiles.fact_labels import FLAG_GENERIC, flag_source, is_device
from oncofiles.tools._helpers import _get_db, _is_admin_caller, _resolve_patient_id
from oncofiles.tools.clinical_facts import (
    UNIT_PRINTED,
    _date_fields,
    _dedupe,
    _dump,
    _imaging_ranking,
    _llm_marks,
    _meta,
    _ref_context,
)

READ = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
        "openWorldHint": False}  # fmt: skip

DEFAULT_WINDOW_DAYS = 90
LAB_CATEGORIES = ("lab", "tumor_marker", "vital")
IMAGING_CONCLUSION = "IMAGING_CONCLUSION"
# caps per section (each section says how many it left out)
DOCS_MAX = 40
LAB_CODES_MAX = 30
LAB_VALUES_PER_CODE = 5
IMAGING_MAX = 10
PLANNED_MAX = 10
REVIEW_MAX = 20
_PLANNED_FETCH = 200

SINCE_ARGUMENT = "argument"
SINCE_LAST_VISIT = "last_visit"
SINCE_DEFAULT = "default_window"
SINCE_LAST_VISIT_INSTITUTION = "last_visit_institution"
INSTITUTION_MAX_CHARS = 120
STEM_LETTERS = 5  # a word's stem: its first letters (Slovak declension)
MIN_WORD_LETTERS = 3  # shorter words of the argument are ignored (unless all are short)
_PAST_VISITS_FETCH = 200

GENERIC_FLAG_NOTE = {
    "en": "Flag against a generic reference range; the lab printed none for this value.",
    "sk": "Príznak podľa všeobecného referenčného rozsahu; laboratórium pri hodnote žiadny "
    "nevytlačilo.",
}
NOTE = (
    "Facts from the records only, each with its source (source_ref: dashboard_url = "
    "'Open in Oncofiles', drive_url = 'View original'). Nothing here is an assessment: "
    "a value stands next to the previous value of the same code and the lab's own flag. "
    "flag_source='generic' means the flag comes from a generic range because the lab "
    "printed none; say so. Items with unverified=true were machine-read from uncertain "
    "text or speech: say they are unverified and link the source. 'omitted' counts what "
    "a section left out."
)
NOTE_SK = (
    "Len fakty zo záznamov, každý so zdrojom. Nič z toho nie je hodnotenie: hodnota stojí "
    "vedľa predchádzajúcej hodnoty toho istého ukazovateľa a príznaku laboratória. "
    "Položky s unverified=true sú neoverené."
)


def _exam_name(meta: dict) -> str | None:
    """The examination name as printed (a string), never the stored identity
    dict (#1645 U-027: the dashboard printed ``[object Object]``)."""
    printed = meta.get("printed")
    if isinstance(printed, dict):
        name = printed.get("exam_as_printed")
        if isinstance(name, str) and name.strip():
            return name.strip()
    name = meta.get("examination")
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


def _today() -> date:
    from oncofiles.chat import clock

    pinned = clock.pinned_today()  # the play cell's invented "today" (#1588), else None
    return date.fromisoformat(pinned) if pinned else datetime.now(UTC).date()


def _parse_day(value: str) -> date | None:
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None


def _unverified(verification: str | None) -> bool:
    return verification == "unverified"


def _after_visit(visit: dict, source: str) -> dict | None:
    day = _parse_day(visit["at"])
    if day is None:
        return None
    return {
        "since": day.isoformat(),
        "since_source": source,
        "window_start": (day + timedelta(days=1)).isoformat(),
        "last_visit": visit,
    }


async def _resolve_since(
    db, pid: str, since: str | None, today: date, institution: str | None = None
) -> dict | None:
    """``{since, since_source, window_start, last_visit}``; None for an
    unreadable ``since``. With ``institution`` also ``institution_match``
    (``matched`` | ``none``)."""
    if since is not None:
        day = _parse_day(since)
        if day is None:
            return None
        return {"since": day.isoformat(), "since_source": SINCE_ARGUMENT,
                "window_start": day.isoformat(), "last_visit": None}  # fmt: skip
    yesterday = (today - timedelta(days=1)).isoformat()
    if institution:
        rows = await db.past_visit_rows(patient_id=pid, before=yesterday, limit=_PAST_VISITS_FETCH)
        for row in rows:
            if place_matches(institution, row) and (
                found := _after_visit(row, SINCE_LAST_VISIT_INSTITUTION)
            ):
                return {**found, "institution_match": "matched"}
        found = await _resolve_since(db, pid, None, today)
        return {**found, "institution_match": "none"}
    visits = await db.timeline_rows(patient_id=pid, date_to=yesterday, kinds=["encounter"], limit=1)
    day = _parse_day(visits[0]["at"]) if visits else None
    if day is not None:
        return {
            "since": day.isoformat(),
            "since_source": SINCE_LAST_VISIT,
            "window_start": (day + timedelta(days=1)).isoformat(),
            "last_visit": visits[0],
        }
    start = (today - timedelta(days=DEFAULT_WINDOW_DAYS)).isoformat()
    return {"since": start, "since_source": SINCE_DEFAULT, "window_start": start,
            "last_visit": None}  # fmt: skip


_WORD = re.compile(r"[^\W\d_]+|\d+")


def fold(text) -> str:
    """CamelCase split, diacritics and case dropped, punctuation as spaces."""
    raw = str(text or "")
    split = "".join(
        " " + c if i and c.isupper() and raw[i - 1].islower() else c for i, c in enumerate(raw)
    )
    norm = unicodedata.normalize("NFKD", split)
    plain = "".join(c for c in norm if not unicodedata.combining(c)).lower()
    return " ".join(_WORD.findall(plain))


def _stems(words: list[str]) -> set[str]:
    return {w[:STEM_LETTERS] for w in words}


def place_matches(query: str, row: dict) -> bool:
    """Whether one past visit's place words match ``query`` (folded)."""
    q = fold(query)
    if not q:
        return False
    fields = [row.get(k) for k in ("org_code", "org_name", "dept_code", "dept_name",
                                   "doc_institution", "title", "location")]  # fmt: skip
    folded = [fold(f) for f in fields if f]
    if any(q == f or f" {q} " in f" {f} " for f in folded):
        return True
    words = q.split()
    significant = [w for w in words if len(w) >= MIN_WORD_LETTERS] or words
    have = _stems(" ".join(folded).split())
    return all(w[:STEM_LETTERS] in have for w in significant)


def _category_label(category: str | None) -> dict:
    cat = category or "other"
    return {
        "sk": vocab.label("document_category", cat, "sk") or cat,
        "en": vocab.label("document_category", cat, "en") or cat,
    }


def _institution(value) -> str | None:
    text = str(value or "").strip()
    return text if text and text.lower() != "unknown" else None


def _documents(rows: list[dict], window_start: str, docs: dict, tokens) -> dict:
    shown = rows[:DOCS_MAX]
    totals: dict[str, int] = {}
    for r in rows:
        totals[r["category"] or "other"] = totals.get(r["category"] or "other", 0) + 1
    groups: dict[str, list[dict]] = {}
    for r in shown:
        day = str(r["document_date"])[:10] if r.get("document_date") else None
        ref = source_refs.build(docs.get(r["id"]) or r, document_id=r["id"],
                                patient_tokens=tokens)  # fmt: skip
        groups.setdefault(r["category"] or "other", []).append({
            "document_id": r["id"],
            "date": ref["date"],
            "date_precision": ref["date_precision"],
            "received": str(r.get("created_at") or "")[:10] or None,
            "new_by": "document_date" if day and day >= window_start else "received",
            # #1645 U-057: where the document is from (the stored token, never "Unknown")
            "institution": _institution(r.get("institution")),
            "source_ref": ref,
        })  # fmt: skip
    return {
        "count": len(rows),
        "omitted": len(rows) - len(shown),
        "by_category": [
            {
                "category": cat,
                "label": _category_label(cat),
                "count": totals[cat],
                "omitted": totals[cat] - len(items),
                "documents": items,
            }
            for cat, items in sorted(groups.items(), key=lambda kv: (-totals[kv[0]], kv[0]))
        ],  # fmt: skip
    }


def _flag_fields(r: dict) -> dict:
    source = flag_source(r.get("flag"), r.get("metadata_json"))
    out = {"flag": r.get("flag"), "flag_source": source}
    if source == FLAG_GENERIC:
        out["flag_note"] = dict(GENERIC_FLAG_NOTE)
    return out


def _fact_ref(r: dict, docs: dict, tokens, fact_ids: dict, date_kind: str = "sample") -> dict:
    did = r.get("source_document_id")
    ranged = _meta(r).get("date_precision") == "range"
    return source_refs.build(
        docs.get(did),
        document_id=did,
        fact_id=fact_ids.get(r["id"]),
        page=r.get("page_number"),
        evidence=r.get("evidence"),
        date=r.get("effective_at"),
        date_kind=date_kind,
        date_precision="range" if ranged else None,
        verification=r.get("verification"),
        extracted_by=r.get("extracted_by"),
        patient_tokens=tokens,
    )


def _lab_point(r: dict, docs: dict, tokens, fact_ids: dict) -> dict:
    ref = _fact_ref(r, docs, tokens, fact_ids)
    point = {
        "at": r.get("effective_at"),
        **_date_fields(r),
        "value": r["value_canonical"] if r.get("value_canonical") is not None
        else r.get("value_text"),
        "unit": r.get("unit_canonical"),
        "original": " ".join(
            str(x) for x in (r.get("label_original"), r.get("value_num") or r.get("value_text"),
                             r.get("unit")) if x is not None
        ),
        "ref": [r.get("ref_range_low"), r.get("ref_range_high")],
        **_flag_fields(r),
        "verification": ref["verification"],
        "unverified": _unverified(ref["verification"]),
        **_llm_marks(r),
        "fact_id": fact_ids.get(r["id"]),
        "source_ref": ref,
    }  # fmt: skip
    if _unit_key(r.get("unit")):
        point["unit_source"] = UNIT_PRINTED
    return point


def _labs(rows: list[dict], window_start: str) -> tuple[list[tuple[str, list, dict | None]], int]:
    """Per code: (code, rows on or after ``window_start`` newest first, the
    newest row before it or None), newest measurement first."""
    by_code: dict[str, list[dict]] = {}
    for r in rows:
        by_code.setdefault(r["code"], []).append(r)
    out = []
    for code, items in by_code.items():
        after = sorted(
            (r for r in items if (r.get("effective_at") or "") >= window_start),
            key=lambda r: (r.get("effective_at") or "", r["id"]),
            reverse=True,
        )
        if not after:
            continue
        before = [r for r in items if (r.get("effective_at") or "") < window_start]
        previous = max(before, key=lambda r: (r.get("effective_at") or "", r["id"]),
                       default=None)  # fmt: skip
        out.append((code, after, previous))
    out.sort(key=lambda t: (t[1][0].get("effective_at") or "", t[0]), reverse=True)
    return out, len(out)


def planned_key(r: dict) -> tuple:
    """What makes two planned rows the same item: day (or month), kind and
    text, folded; never the source document or page."""
    return (
        str(r.get("at") or "")[:10],
        r.get("entity"),
        fold(r.get("title")),
        fold(r.get("value")),
        fold(r.get("detail")),
    )


def dedupe_planned(rows: list[dict]) -> tuple[list[dict], int]:
    """Planned rows with repeats dropped (first kept, order unchanged) and the
    number dropped."""
    seen: set[tuple] = set()
    out = []
    for r in rows:
        key = planned_key(r)
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out, len(rows) - len(out)


async def build_brief(
    db,
    pid: str,
    *,
    since: str | None = None,
    today: date | None = None,
    institution: str | None = None,
    include_questions: bool = False,
) -> dict:
    """The brief of one patient (``pid`` already ACL-resolved).
    ``include_questions``: fill ``my_questions`` with the caregiver's open
    doctor questions (#1496; never for a viewer or a read-only key)."""
    today = today or _today()
    if institution is not None:
        institution = str(institution).strip()
        if len(institution) > INSTITUTION_MAX_CHARS:
            return {"error": "invalid_value", "param": "institution"}
        institution = institution or None
    window = await _resolve_since(db, pid, since, today, institution)
    if window is None:
        return {"error": "invalid_since", "expected": "YYYY-MM-DD"}
    start = window["window_start"]

    # ── reads (sequential: one DB connection) ──
    doc_rows = await db.visit_brief_documents(patient_id=pid, window_start=start)
    catalog = await db.fact_catalog_rows(patient_id=pid)
    codes = sorted({c["code"] for c in catalog
                    if c.get("code") and c.get("category") in LAB_CATEGORIES
                    and (c.get("last_at") or "") >= start})  # fmt: skip
    lab_rows = await db.fact_series_rows(patient_id=pid, codes=codes) if codes else []
    lab_rows = [r for r in lab_rows if not is_device(r.get("extracted_by"))]
    lab_rows, lab_duplicates = _dedupe(lab_rows)
    lab_groups, lab_total = _labs(lab_rows, start)
    shown_labs = lab_groups[:LAB_CODES_MAX]

    conclusions = await db.fact_series_rows(
        patient_id=pid, codes=[IMAGING_CONCLUSION], date_from=start
    )
    imaging_hidden = 0
    if conclusions:
        ranking, _, _ = await _imaging_ranking(db, pid)
        kept = [r for r in conclusions if r["id"] not in ranking.hidden_facts]
        imaging_hidden = len(conclusions) - len(kept)
        conclusions = sorted(kept, key=lambda r: (r.get("effective_at") or "", r["id"]),
                             reverse=True)  # fmt: skip
    else:
        ranking = None
    planned_fetched = await db.planned_rows(
        patient_id=pid, from_day=today.isoformat(), limit=_PLANNED_FETCH
    )
    planned, planned_duplicates = dedupe_planned(planned_fetched)
    review = await db.curated_review_documents(patient_id=pid)

    fact_rows = [r for _, after, prev in shown_labs
                 for r in after[:LAB_VALUES_PER_CODE] + ([prev] if prev else [])]  # fmt: skip
    fact_rows += conclusions[:IMAGING_MAX]
    fact_ids = await db.fact_ids_for_rows(patient_id=pid, row_ids=[r["id"] for r in fact_rows])
    doc_ids = {r["id"] for r in doc_rows[:DOCS_MAX]} | {r["id"] for r in review[:REVIEW_MAX]}
    doc_ids |= {r.get("source_document_id") for r in fact_rows}
    doc_ids |= {r.get("source_document_id") for r in planned[:PLANNED_MAX]}
    if window["last_visit"]:
        doc_ids.add(window["last_visit"].get("source_document_id"))
    docs, tokens = await _ref_context(db, pid, {d for d in doc_ids if isinstance(d, int)})

    # ── assembly (pure) ──
    labs = []
    for code, after, prev in shown_labs:
        first = after[0]
        labs.append({
            "code": code,
            "name_en": first.get("name_en"),
            "name_sk": first.get("name_sk"),
            "values": [_lab_point(r, docs, tokens, fact_ids) for r in after[:LAB_VALUES_PER_CODE]],
            "values_omitted": max(0, len(after) - LAB_VALUES_PER_CODE),
            "previous": _lab_point(prev, docs, tokens, fact_ids) if prev else None,
        })  # fmt: skip

    imaging = []
    for r in conclusions[:IMAGING_MAX]:
        meta = _meta(r)
        ref = _fact_ref(r, docs, tokens, fact_ids)
        item = {
            "at": r.get("effective_at"),
            "conclusion": r.get("value_text"),
            "examination": _exam_name(meta),
            "response_printed": meta.get("response_printed"),
            "verification": ref["verification"],
            "unverified": _unverified(ref["verification"]),
            **_llm_marks(r),
            "fact_id": fact_ids.get(r["id"]),
            "source_ref": ref,
        }
        if ranking is not None:
            item.update(ranking.fact_info(r["id"]))
        imaging.append(item)

    planned_items = []
    for r in planned[:PLANNED_MAX]:
        did = r.get("source_document_id")
        ref = source_refs.build(
            docs.get(did), document_id=did, page=r.get("page_number"), date=r.get("at"),
            date_kind="planned", verification=r.get("verification"),
            extracted_by=r.get("extracted_by"), patient_tokens=tokens,
        )  # fmt: skip
        item = {
            "at": r.get("at"),
            "entity": r.get("entity"),
            "title": r.get("title"),
            "value": r.get("value"),
            "detail": r.get("detail"),
            "verification": ref["verification"],
            "unverified": _unverified(ref["verification"]),
            "source_ref": ref,
        }
        for key in ("source", "location", "end_at"):
            if r.get(key) is not None:
                item[key] = r[key]
        planned_items.append(item)

    review_items = []
    for r in review[:REVIEW_MAX]:
        ref = source_refs.build(docs.get(r["id"]) or r, document_id=r["id"],
                                patient_tokens=tokens)  # fmt: skip
        review_items.append({
            "document_id": r["id"],
            "date": ref["date"],
            "category": r.get("category"),
            "label": _category_label(r.get("category")),
            "review_reasons": document_stage.review_reason_codes(r.get("structured_metadata")),
            "source_ref": ref,
        })  # fmt: skip

    last_visit = None
    if window["last_visit"]:
        v = window["last_visit"]
        did = v.get("source_document_id")
        last_visit = {
            "at": v.get("at"),
            "title": v.get("title"),
            "source_ref": source_refs.build(
                docs.get(did), document_id=did, page=v.get("page_number"), date=v.get("at"),
                date_kind="event", verification=v.get("verification"),
                extracted_by=v.get("extracted_by"), patient_tokens=tokens,
            ),
        }  # fmt: skip

    unverified = sum(1 for g in labs for p in g["values"] if p["unverified"])
    unverified += sum(1 for i in imaging if i["unverified"])
    unverified += sum(1 for i in planned_items if i["unverified"])
    out = {
        "today": today.isoformat(),
        "since": window["since"],
        "since_source": window["since_source"],
        "window_start": start,
        "last_visit": last_visit,
        "new_documents": _documents(doc_rows, start, docs, tokens),
        "lab_values": {
            "codes": labs,
            "count": lab_total,
            "omitted": lab_total - len(labs),
            "duplicates_hidden": sum(1 for d in lab_duplicates if (d.get("at") or "") >= start),
        },
        "imaging_conclusions": {
            "items": imaging,
            "count": len(conclusions),
            "omitted": max(0, len(conclusions) - IMAGING_MAX),
            "duplicates_hidden": imaging_hidden,
        },
        "planned": {
            "items": planned_items,
            "count": len(planned),
            "omitted": max(0, len(planned) - PLANNED_MAX),
            "duplicates_hidden": planned_duplicates,
            "more_not_counted": len(planned_fetched) >= _PLANNED_FETCH,
        },
        "needs_review": {
            "items": review_items,
            "count": len(review),
            "omitted": max(0, len(review) - REVIEW_MAX),
        },
        "my_questions": await _my_questions(db, pid) if include_questions else [],
        # #1674: caregiver only, like the questions; ends soon or a date is unknown
        "administrative": [
            p
            for p in await admin_events.current(db, pid, today)
            if admin_events.needs_attention(p, today)
        ]
        if include_questions
        else [],
        "unverified_items": unverified,
        "note": NOTE,
        "note_sk": NOTE_SK,
    }
    if "institution_match" in window:
        out["institution_match"] = window["institution_match"]
    return out


QUESTIONS_MAX = 50


async def _my_questions(db, pid: str) -> list[dict]:
    """The caregiver's open and partly answered doctor questions (#1496), in
    their order, with their references' verification labels (capped)."""
    from oncofiles import care_workspace

    rows = await db.care_rows(
        area="doctor_questions",
        patient_id=pid,
        statuses=care_workspace.OPEN_STATUSES,
        limit=QUESTIONS_MAX,
    )
    out = []
    for r in rows:
        refs = care_workspace.refs_of(r) or {}
        labels = await db.care_fact_labels(patient_id=pid, fact_ids=refs.get("fact_ids") or [])
        view = care_workspace.question_view(r, labels)
        out.append({k: view.get(k) for k in ("external_id", "topic", "question", "answer",
                                             "status", "asked_date", "record_refs")})  # fmt: skip
    return out


def _caregiver_view(pid: str) -> bool:
    """The doctor questions are the caregiver's own notes: never for a viewer
    of this patient or a read-only builder key (#1496)."""
    from oncofiles.persistent_oauth import builder_key_for_caller, viewer_grants_for_caller

    return pid not in viewer_grants_for_caller() and builder_key_for_caller() is None


async def visit_brief(
    ctx: Context,
    since: str | None = None,
    patient_slug: str | None = None,
    institution: str | None = None,
) -> str:
    """What is new since the last visit: one brief to read before a doctor's visit.

    Facts from the records only, each with its ``source_ref`` (document, page,
    date, verification, ``dashboard_url`` = "Open in Oncofiles", ``drive_url`` =
    "View original"); nothing is interpreted:

    * ``new_documents``: documents dated or received since then, by category;
    * ``lab_values``: per code the values measured since then (newest first)
      next to ``previous``, the newest value of the same code before then; the
      lab's own flag, or ``flag_source: generic`` with ``flag_note`` when the
      flag comes from a generic range (the lab printed none);
    * ``imaging_conclusions``: radiologists' conclusions as printed;
    * ``planned``: planned dates from today on;
    * ``needs_review``: documents still waiting for a person's review;
    * ``my_questions``: the caregiver's open doctor questions (own notes,
      not facts); empty for a read-only share.

    The values carry no judgement or trend words. ``unverified=true``
    items are unverified. Every section is capped and says how many
    items it left out (``omitted``). ``since_source``: ``argument``,
    ``last_visit`` (the most recent past visit of any kind; ``window_start``
    is the day after it), ``last_visit_institution`` (the most recent past
    visit of the place named by ``institution``) or ``default_window`` (the
    last 90 days). Planned items printed more than once are shown once
    (``planned.duplicates_hidden``). Read-only.

    Args:
        since: Optional ISO date YYYY-MM-DD; defaults to the most recent past
            visit, else 90 days back.
        patient_slug: Optional patient slug; defaults to the connection's
            patient. Admins must pass it.
        institution: Optional place to anchor on instead of the last visit
            of any kind, e.g. the oncology clinic or department as printed
            ("Klinika klinickej onkologie") or its token; matched without
            case or diacritics. Ignored when ``since`` is given. No match:
            the default anchor and ``institution_match: none``.
    """
    if _is_admin_caller() and not patient_slug:
        raise ValueError(
            "Admin callers must pass patient_slug=<slug>; there is no implicit admin patient scope."
        )
    pid = await _resolve_patient_id(patient_slug, ctx)
    return _dump(await build_brief(_get_db(ctx), pid, since=since, institution=institution,
                                   include_questions=_caregiver_view(pid)))  # fmt: skip


def register(mcp):
    mcp.tool(annotations=READ)(visit_brief)

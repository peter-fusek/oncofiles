"""Store the verified non-lab items of ONE document (#726 item 4, #711 phase 2b).

Mapping (design ``docs/architecture/hard_data_model.md`` §3):

* diagnoses → ``conditions`` (+ ``cancer_stages`` when a stage is printed,
  + an MKCH-10 ``codings`` row when an ICD-10-shaped code is printed);
* biomarkers / genomic results → ``clinical_records`` record_type
  ``biomarker`` / ``genetic_variant`` (+ HGVS ``codings`` for printed variants);
* treatment courses / cycles / medication doses → ``treatment_courses`` /
  ``treatment_cycles`` / ``medication_events``;
* procedures, imaging, radiotherapy → ``procedures``; the examination a
  radiology report reports (``examinations`` item, #1104 v15) → one imaging
  ``procedures`` row per examination and document (``metadata.derived_from =
  report_examination``), the anchor of the report's own findings;
* CT lesion sizes → ``clinical_records`` record_type ``imaging``, code
  ``LESION_SIZE`` (mm), ``param`` = lesion label, linked to the imaging
  procedure of the same document in ``metadata.imaging_procedure_id``; a
  printed previous size of the same lesion ("13mm/p.8mm", #1095) stays in that
  row's metadata (``previous_size_printed``, ``previous_dims_mm``,
  ``compared_to``), never a LESION_SIZE row of its own;
* size-less imaging findings (#1095) → ``clinical_records`` record_type
  ``imaging``, code ``IMAGING_FINDING``, ``param`` = the site as printed (or
  empty), ``value_text`` = the finding as printed; the radiologist's
  conclusion → code ``IMAGING_CONCLUSION``, ``value_text`` = the verbatim
  conclusion, a printed response category in ``metadata.response_printed``;
* planned dates → a ``treatment_cycles`` row with ``status = planned`` when
  the document names exactly one course, else a planned ``encounters`` row;
* general-health kinds (#815, profile ``general``): allergies → ``conditions``
  (category ``problem-list-item``, ``metadata.condition_kind = allergy``,
  substance and reaction as printed); vaccinations → ``procedures`` kind
  ``vaccination`` (vaccine name as ``printed_text``, the printed dose and its
  number in metadata); screenings / preventive examinations → ``procedures``
  kind ``screening`` (printed result in ``outcome``). Chronic diagnoses use
  the diagnoses mapping; general genetic results (carrier, pharmacogenomic,
  risk variant) use the biomarker mapping.

Every row carries patient_id, source_document_id, page, evidence,
extracted_by = extractor version + model, verification, and gets one
``provenance`` row (activity extract, agent_role assembler, the extractor
device). Links between rows of a document are made only when unambiguous
(a cycle's printed regimen, the only course of the document, a medication's
printed cycle number, the only primary tumour); otherwise they stay empty.
A cycle without exactly one matching course gets a course derived from a
regimen / drug name printed in its own evidence (#799: unverified, reason
``derived_from_cycle``, provenance activity ``derive``, deduplicated only
within the document, never merged with a printed course); without such a
name the cycle is dropped (``cycle_without_course``).

Re-extraction of a document is a union keyed per document (#819): an old
row of this extractor family is replaced only when the new run stored an item
with the same ``UNION_KEYS`` key; an old row whose key the new run did not
return stays (``kept_missing_in_rerun``), because the local model samples
non-deterministically and a shorter answer is not evidence that a fact is
gone. A ``verified`` / ``corrected`` row (and every row such a row, or a kept
row, points to) is never touched; a new item equal to a kept row reuses it.
The user-invoked retract still removes every unprotected row.

A row the re-run did not return is NOT kept when the reason it was
unverified no longer holds (#1100): an unprotected row whose
``unverified_reasons`` hold transcription reasons (``handwritten``,
``cowork_ocr``, ``spoken_transcript``, ``ocr_uncertain``) of which none is
reported any more by the current source for that page (the sidecar's
``handwritten`` / ``handwritten_pages`` / engine, as ``_source_reason`` and
``_source_reason_pages`` read them; ``ocr_uncertain`` only when its uncertain
evidence is no longer on the current page text) is stale and removed, counted
``removed_stale_transcription`` (a part of ``removed``). Only when the caller
passes the current ``source``; without it the #819 rule applies unchanged.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter

from oncofiles.curated import imaging_exam, verifier
from oncofiles.curated.llm_extract_clinical import EXTRACTOR_FAMILY, EXTRACTOR_VERSION
from oncofiles.curated.verifier_clinical import CLINICAL_VERIFIER_VERSION, parse_stage
from oncofiles.database._facts import PROTECTED_VERIFICATION
from oncofiles.models import (
    CancerStage,
    Coding,
    Condition,
    Device,
    MedicationEvent,
    Procedure,
    ProvenanceRecord,
    TreatmentCourse,
    TreatmentCycle,
)

MKCH10_SYSTEM = "urn:oid:1.3.158.00165387.100.10.25"  # MKCH-10 (SK ICD-10), as printed
HGVS_SYSTEM = "http://varnomen.hgvs.org"
LESION_CODE = "LESION_SIZE"
FINDING_CODE = "IMAGING_FINDING"  # #1095, migration 113
CONCLUSION_CODE = "IMAGING_CONCLUSION"  # #1095, migration 113
SITE_CODES = frozenset({LESION_CODE, FINDING_CODE})  # rows told apart by their site
TEXT_CODES = frozenset({FINDING_CODE, CONCLUSION_CODE})  # text facts, never "coded" rows
CYCLE_STATUSES = ("planned", "administered", "postponed", "cancelled")
ENTITIES = (
    "condition", "cancer_stage", "treatment_course", "treatment_cycle", "medication_event",
    "procedure",
)  # fmt: skip
STAT_OF = {
    "condition": "conditions", "cancer_stage": "cancer_stages",
    "treatment_course": "treatment_courses", "treatment_cycle": "treatment_cycles",
    "medication_event": "medication_events", "procedure": "procedures",
    "biomarker": "biomarkers", "lesion": "lesions", "encounter": "planned_encounters",
    "finding": "findings", "conclusion": "conclusions",
}  # fmt: skip
_PLANNED_KIND = {"cycle": "chemo_cycle", "imaging": "imaging", "visit": "visit"}
_HGVS = re.compile(r"\b[cgmnpr]\.[A-Za-z0-9_*+>:-]+")
_MED_KIND = {"administered": "administration", "prescribed": "request"}
DERIVED_REASON = "derived_from_cycle"  # #799: a course derived from a cycle's evidence
# #819: a re-run that keeps more coded rows than this because its answer no
# longer had them is reported as ``rerun_lost_many`` (document id) for review
RERUN_LOST_MANY = 3


def _fold(s) -> str:
    """Case-, diacritic- and whitespace-insensitive form for matching names."""
    nfkd = unicodedata.normalize("NFKD", str(s or ""))
    return _k("".join(ch for ch in nfkd if not unicodedata.combining(ch)))


def _words(s) -> tuple[str, ...]:
    """The folded alphanumeric words of a name ("mFOLFOX6 cyklus" →
    ("mfolfox6", "cyklus"))."""
    return tuple(re.findall(r"[a-z0-9]+", _fold(s)))


def _within(needle: tuple, hay: tuple) -> bool:
    """``needle`` is a contiguous whole-word run of ``hay`` (never a
    substring of a word: "FOLFOX" is not inside "FOLFOXIRI")."""
    n = len(needle)
    return n > 0 and any(hay[i : i + n] == needle for i in range(len(hay) - n + 1))


def _same_regimen(a, b) -> bool:
    """Whole-word match in either direction on the folded words."""
    wa, wb = _words(a), _words(b)
    return _within(wa, wb) or _within(wb, wa)


def _is_derived(r: dict) -> bool:
    """A course ``store_document`` derived from a cycle's evidence (#799)."""
    try:
        return json.loads(r.get("metadata_json") or "{}").get("derived_from") == "cycle"
    except ValueError:
        return False


def _k(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip().lower()


def _day(v) -> str:
    return str(v or "")[:10]


# natural keys: a new item equal to a kept (verified / corrected) row reuses it
KEYS = {
    "condition": lambda r: (_k(r["printed_text"]),),
    "cancer_stage": lambda r: (r["condition_id"], _k(r["printed"])),
    "treatment_course": lambda r: (_k(r["regimen_printed"]), r.get("start_at")),
    "treatment_cycle": lambda r: (
        r["course_id"], _k(r.get("cycle_number_printed")),
        r.get("actual_at") or r.get("planned_at"), r.get("status"),
    ),
    "medication_event": lambda r: (
        _k(r["ingredient_printed"]), r.get("effective_start"), _k(r.get("dose_printed")), r["kind"],
    ),
    "procedure": lambda r: (r["kind"], r.get("performed_at"), _k(r["printed_text"])),
    "record": lambda r: (
        r["record_type"], r.get("code") or _k(r.get("param")), _k(r.get("value_text")),
        _day(r.get("occurred_at")), r.get("value_canonical"),
        _k(r.get("param")) if r.get("code") in SITE_CODES else "",
    ),
    "encounter": lambda r: (r["kind"], r["start_at"]),
}  # fmt: skip


def _digits(s) -> str:
    m = re.search(r"\d+", str(s or ""))
    return m.group(0) if m else ""


def _cond_key(code, text) -> tuple:
    """A printed ICD-10-shaped code (spacing / case ignored), else the folded text."""
    c = re.sub(r"[^A-Z0-9.]", "", str(code or "").upper())
    return ("condition", c or _fold(text))


def _record_key(code, param, day, text=None, sample=None) -> tuple:
    """(code, day); a lesion or finding also by its site (a finding without a
    site by its text), an uncoded marker by its label; a conclusion is one per
    document and day (#1095). ``sample`` (#1447): a biomarker's (specimen,
    method) codes, so a result of another specimen or method is another key
    and never replaces it."""
    if code == FINDING_CODE:
        site = _fold(param) or _fold(text)
    else:
        site = _fold(param) if not code or code == LESION_CODE else ""
    key = ("record", code or "", site, _day(day))
    return (*key, *sample) if sample else key


BIOMARKER_RECORD_TYPES = frozenset({"genetic_variant", "biomarker"})


def _sample(r: dict) -> tuple[str, str] | None:
    """(specimen, method) codes of a stored or new biomarker record (#1447),
    None for any other record. Empty codes when not printed (rows stored
    before #1447 have none)."""
    if r.get("record_type") not in BIOMARKER_RECORD_TYPES:
        return None
    meta = r.get("metadata") if isinstance(r.get("metadata"), dict) else _metadata(r)
    return (meta.get("specimen") or "", meta.get("method") or "")


def _metadata(r: dict) -> dict:
    try:
        return json.loads(r.get("metadata_json") or "{}")
    except ValueError:
        return {}


# #819 union keys: one key per stored row and per new item, coarser than KEYS
# (no value), so the same fact with a new value replaces the old row and a
# fact the new run did not return at all keeps it. A stage follows its
# condition and a derived course its cycles (None = no own key). A cycle's key
# also holds the folded regimen of its course (``_cycle_key``): known for an
# old row from its linked course, for a new item only once it is linked, so
# the plan before the inserts matches cycles by ``_cycle_hint`` instead.
UNION_KEYS = {
    "condition": lambda r: _cond_key(_metadata(r).get("code_printed"), r["printed_text"]),
    "cancer_stage": lambda r: None,
    "treatment_course": lambda r: (
        None if _is_derived(r) else ("course", _fold(r["regimen_printed"]))
    ),
    "medication_event": lambda r: (
        "medication", _fold(r["ingredient_printed"]), _day(r.get("effective_start")),
    ),
    "procedure": lambda r: (
        "procedure", r["kind"], _day(r.get("performed_at")), _fold(r["printed_text"]),
    ),
    "record": lambda r: _record_key(
        r.get("code"), r.get("param"), r.get("occurred_at"), r.get("value_text"), _sample(r)
    ),
    "encounter": lambda r: ("encounter", r["kind"], _day(r.get("start_at"))),
}  # fmt: skip


def _cycle_key(regimen, number, day) -> tuple:
    """(folded regimen of the cycle's course, cycle number, day)."""
    return ("cycle", _fold(regimen), _digits(number), _day(day))


def _cycle_hint(it: dict) -> tuple | None:
    """(printed regimen or None = any, number, day) of a cycle / planned-cycle
    item, for the plan before the inserts (its course is not linked yet)."""
    f = it["fields"]
    if it["kind"] == "cycles":
        return (f.get("regimen_as_printed") or None, _digits(f.get("cycle_as_printed")),
                _day(_iso(it)))  # fmt: skip
    if it["kind"] == "planned" and f.get("what") == "cycle" and _iso(it):
        return (None, "", _day(_iso(it)))
    return None


def _exam_keys(it: dict) -> list[tuple]:
    """The union key of the examination procedure an imaging item may create
    (#1104), so a re-run replaces it instead of keeping it as missing."""
    ident = (it.get("derived") or {}).get("examination")
    if not ident or (it.get("derived") or {}).get("examination_source") == "report":
        return []  # the report's own examination: its ``examinations`` item covers it
    return [("procedure", "imaging", ident["date"], _fold(it["fields"].get("exam_as_printed")))]


def _item_keys(it: dict) -> list[tuple]:
    """The union keys a new item covers, cycles aside (``_cycle_hint`` before
    the inserts, ``_cycle_key`` of the linked course after)."""
    f, d, kind = it["fields"], it.get("derived") or {}, it["kind"]
    if kind == "diagnoses":
        return [_cond_key(f.get("code_as_printed"), f.get("text_as_printed"))]
    if kind == "treatment_courses":
        return [("course", _fold(f.get("regimen_as_printed")))]
    if kind == "medications":
        return [("medication", _fold(f.get("drug_as_printed")), _day(_iso(it, "start_date")))]
    if kind == "procedures":
        return [("procedure", f.get("type") or "other", _day(_iso(it)),
                 _fold(f.get("description_as_printed")))]  # fmt: skip
    if kind == "examinations":  # stored as an imaging procedure (#1104 v15)
        return [("procedure", "imaging", _day(_iso(it)), _fold(f.get("exam_as_printed")))]
    # general-health kinds (#815) use the keys of the rows they are stored as,
    # so a re-run replaces them instead of keeping them as missing (#819)
    if kind == "allergies":
        return [_cond_key(None, f.get("text_as_printed") or f.get("substance_as_printed"))]
    if kind == "vaccinations":
        return [("procedure", "vaccination", _day(_iso(it)), _fold(f.get("vaccine_as_printed")))]
    if kind == "screenings":
        return [("procedure", "screening", _day(_iso(it)), _fold(f.get("test_as_printed")))]
    if kind == "lesions":
        return [_record_key(LESION_CODE, f.get("lesion_as_printed"), _iso(it)), *_exam_keys(it)]
    if kind == "findings":
        return [_record_key(FINDING_CODE, f.get("site_as_printed"), _iso(it),
                            f.get("finding_as_printed")), *_exam_keys(it)]  # fmt: skip
    if kind == "conclusions":
        return [_record_key(CONCLUSION_CODE, None, _iso(it)), *_exam_keys(it)]
    if kind == "biomarkers":
        sample = (d.get("specimen") or "", d.get("method") or "")
        return [_record_key(d.get("code"), f.get("marker_as_printed"), _iso(it), sample=sample)]
    if kind == "planned":
        day = _iso(it)
        if not day:
            return []
        return [("encounter", _PLANNED_KIND.get(f.get("what") or "", "other"), _day(day))]
    return []


def _exam_meta(derived: dict, ident: dict | None) -> dict:
    """Metadata of an imaging row's examination (#1104): its context, the
    examination identity and key (the read side groups and ranks by it) and
    the examination date as printed in its block."""
    out: dict = {"context": derived.get("context")}
    if ident:
        out["examination_key"] = ident["key"]
        out["examination"] = ident
    if exam_date := derived.get("exam_date"):
        out["exam_date"] = exam_date["iso"]
        out["exam_date_precision"] = exam_date["precision"]
    return out


def extracted_by_for(model: str | None) -> str:
    return f"{EXTRACTOR_VERSION}/{model}" if model else EXTRACTOR_VERSION


async def device_id_for(db, model: str | None) -> int:
    device = await db.upsert_device(
        Device(
            kind="llm-extractor",
            name="oncofiles.curated.llm_extract_clinical",
            version=f"{EXTRACTOR_VERSION}+verifier-{CLINICAL_VERIFIER_VERSION}",
            model=model or None,
            note="local model on stored sidecar text; generic verifier decides machine",
        )
    )
    return device.id


def _iso(item: dict, field: str = "date") -> str | None:
    d = item["dates"].get(field)
    return d["iso"] if d else None


def _meta(item: dict, **extra) -> str:
    meta: dict = {
        "extractor": EXTRACTOR_VERSION,
        "verifier": CLINICAL_VERIFIER_VERSION,
        "printed": {k: v for k, v in item["fields"].items() if v not in (None, "")},
        "dates": {k: {"precision": d["precision"], "printed": d["printed"]}
                  for k, d in item["dates"].items()},
        **{k: v for k, v in extra.items() if v not in (None, "", [], {})},
    }  # fmt: skip
    if item["reasons"]:
        meta["unverified_reasons"] = item["reasons"]
    return json.dumps(meta, ensure_ascii=False)


def _common(item: dict, document_id: int, extracted_by: str, **extra) -> dict:
    return {
        "source_document_id": document_id,
        "page_number": item.get("page_number"),
        "evidence": item["evidence"],
        "extracted_by": extracted_by,
        "verification": item["verification"],
        "metadata_json": _meta(item, **extra),
    }


def _mine(r: dict) -> bool:
    return (r.get("extracted_by") or "").startswith(EXTRACTOR_FAMILY)


def _protected(r: dict) -> bool:
    return r.get("verification") in PROTECTED_VERIFICATION


def source_state(reason: str | None, reason_pages=None, page_texts=None) -> dict:
    """The current source of a document as ``store_document(source=…)`` reads
    it (#1100): the document's source reason (``_source_reason``), the pages it
    covers (``_source_reason_pages``, None = every page) and the current page
    text per page number (for ``ocr_uncertain``; None = unknown)."""
    texts = None
    if page_texts is not None:
        texts = {}
        for n, text in page_texts:
            try:
                texts[int(n)] = str(text or "")
            except (TypeError, ValueError):
                continue
    return {"reason": reason, "pages": reason_pages, "page_texts": texts}


def stale_transcription(r: dict, source: dict | None) -> bool:
    """An unprotected row written under transcription reasons the current
    source no longer reports for its page (#1100). False without a known
    ``source``, for a row with no transcription reason, or when ANY of its
    transcription reasons still holds (fail closed: an unknown page keeps a
    source reason, ``verifier.reason_for_page``; ``ocr_uncertain`` holds while
    its evidence is still on the page or the page text is unknown)."""
    if source is None or _protected(r):
        return False
    held = [x for x in _metadata(r).get("unverified_reasons") or []
            if x in verifier.TRANSCRIPTION_REASONS]  # fmt: skip
    if not held:
        return False
    page = r.get("page_number")
    now = verifier.reason_for_page(source.get("reason"), source.get("pages"), page)
    texts = source.get("page_texts")
    for reason in held:
        if reason == "ocr_uncertain":
            try:
                text = None if texts is None or page is None else texts.get(int(page))
            except (TypeError, ValueError):
                text = None
            evidence = str(r.get("evidence") or "")
            if text is None or not evidence or evidence in text:
                return False
        elif reason == now:
            return False
    return True


async def _plan_removal(
    db,
    *,
    patient_id: str,
    document_id: int,
    new_keys: set | None = None,
    cycle_hints: list | None = None,
    source: dict | None = None,
) -> dict:
    """The active rows of one document and what of it stays: protected
    (verified / corrected) rows, with ``new_keys`` (a re-extraction, #819)
    also every unprotected row whose union key is not among them unless it is
    stale (``stale_transcription`` against ``source``, #1100), and every
    row a staying row points to. Shared by re-extraction (``store_document``)
    and the user-invoked retract (``retract_document``, ``new_keys=None``:
    every unprotected row goes) so both use the same keep / parent logic."""
    pid = patient_id
    rows = {
        "existing": {
            e: await db.hard_rows_of_document(e, patient_id=pid, document_id=document_id)
            for e in ENTITIES
        },
        "records": await db.extracted_records_of_document(
            patient_id=pid, document_id=document_id, family=EXTRACTOR_FAMILY
        ),
        "encounters": await db.planned_encounters_of_document(
            patient_id=pid, document_id=document_id, family=EXTRACTOR_FAMILY
        ),
    }
    return _plan_from(rows, new_keys, cycle_hints=cycle_hints, source=source)


def _plan_from(  # noqa: PLR0912
    rows: dict,
    new_keys: set | None,
    *,
    cycle_hints: list | None = None,
    carry_also: dict | None = None,
    source: dict | None = None,
) -> dict:
    """``_plan_removal`` on rows already read. A re-extraction plans twice on
    the same pre-insert snapshot: before inserting with the keys of every new
    item (cycles by ``cycle_hints``), after it with the keys of the items
    actually stored (a cycle by the regimen of the course it was linked to; a
    dropped item never replaces anything) plus every row the first plan kept
    (``carry_also``), so a kept row a new row links to never goes."""
    existing, records, encounters = rows["existing"], rows["records"], rows["encounters"]
    also = carry_also or {}
    regimen_of = {c["id"]: c["regimen_printed"] for c in existing["treatment_course"]}

    def missing(key) -> bool:
        return new_keys is not None and key is not None and key not in new_keys

    def cycle_missing(r: dict) -> bool:
        reg = regimen_of.get(r.get("course_id")) or ""
        num = _digits(r.get("cycle_number_printed"))
        day = _day(r.get("actual_at") or r.get("planned_at"))
        if not missing(_cycle_key(reg, num, day)):
            return False
        return not any(
            n == num and d == day and (hint is None or _same_regimen(hint, reg))
            for hint, n, d in cycle_hints or ()
        )

    def stale(r: dict) -> bool:
        return new_keys is not None and stale_transcription(r, source)

    keep = {e: {r["id"] for r in rows_ if _protected(r)} for e, rows_ in existing.items()}
    carried: dict[str, set] = {e: set() for e in ENTITIES}
    stale_ids: dict[str, set] = {e: set() for e in (*ENTITIES, "record", "encounter")}
    for e, rows_ in existing.items():
        for r in rows_:
            if not _mine(r) or r["id"] in keep[e]:
                continue
            if r["id"] in also.get(e, ()):
                carried[e].add(r["id"])
                continue
            gone = cycle_missing(r) if e == "treatment_cycle" else missing(UNION_KEYS[e](r))
            if gone and stale(r):
                stale_ids[e].add(r["id"])
            elif gone:
                carried[e].add(r["id"])
    for r in existing["cancer_stage"]:  # a stage stays with its kept condition
        if (
            _mine(r)
            and r["id"] not in keep["cancer_stage"]
            and r.get("condition_id") in carried["condition"]
        ):
            carried["cancer_stage"].add(r["id"])

    def carry(r: dict, kind: str) -> bool:
        if _protected(r):
            return False
        if r["id"] in also.get(kind, ()):
            return True
        if not missing(UNION_KEYS[kind](r)):
            return False
        if stale(r):
            stale_ids[kind].add(r["id"])
            return False
        return True

    carried_records = {r["id"] for r in records if carry(r, "record")}
    carried_encounters = {r["id"] for r in encounters if carry(r, "encounter")}
    for e in ENTITIES:
        keep[e] |= carried[e]
    for r in records:
        if _protected(r) or r["id"] in carried_records:
            proc = _metadata(r).get("imaging_procedure_id")
            if proc:
                keep["procedure"].add(proc)
    parents = (
        ("medication_event", "cycle_id", "treatment_cycle"),
        ("medication_event", "course_id", "treatment_course"),
        ("treatment_cycle", "course_id", "treatment_course"),
        ("cancer_stage", "condition_id", "condition"),
        ("condition", "primary_condition_id", "condition"),
    )
    for _ in range(3):  # medication → cycle → course chains
        for child, col, parent in parents:
            for r in existing[child]:
                if r["id"] in keep[child] and r.get(col):
                    keep[parent].add(r[col])
    hard = [
        (e, r) for e, rows_ in existing.items() for r in rows_
        if _mine(r) and r["id"] not in keep[e]
    ]  # fmt: skip
    return {
        **rows,
        "keep": keep,
        "carried": carried,
        "carried_records": [r for r in records if r["id"] in carried_records],
        "carried_encounters": carried_encounters,
        "stale": stale_ids,
        "remove_hard": hard,
        "remove_records": [
            r for r in records if not _protected(r) and r["id"] not in carried_records
        ],
        "remove_encounters": [
            r for r in encounters if not _protected(r) and r["id"] not in carried_encounters
        ],
    }


_RERUN_FIELDS = (
    ("inserted", "added"), ("removed", "removed"), ("kept_missing", "kept_missing_in_rerun"),
    ("removed_stale_transcription", "removed_stale_transcription"),
)  # fmt: skip
RERUN_FIELDS = tuple(name for name, _ in _RERUN_FIELDS)


def rerun_summary(stored: dict) -> dict:
    """Per kind: rows inserted / removed / kept as missing in the re-run
    (#819 report) and how many of the removed ones were stale transcription
    rows (#1100); counts only, every field present, kinds with any count."""
    out = {}
    for kind, c in stored.items():
        row = {name: int(c.get(src, 0)) for name, src in _RERUN_FIELDS}
        if any(row.values()):
            out[kind] = row
    return out


def _missing_counts(plan: dict) -> tuple[dict[str, int], int]:
    """(``kept_missing_in_rerun`` per target, how many of them are coded: a
    coded biomarker / variant / lesion, a diagnosis with a printed code, a
    procedure)."""
    counts: Counter = Counter()
    coded = 0
    for e, ids in plan["carried"].items():
        counts[STAT_OF[e]] += len(ids)
    for r in plan["existing"]["condition"]:
        if r["id"] in plan["carried"]["condition"] and _metadata(r).get("code_printed"):
            coded += 1
    coded += len(plan["carried"]["procedure"])
    for r in plan["carried_records"]:
        counts[_record_stat(r)] += 1
        coded += bool(r.get("code")) and r.get("code") not in TEXT_CODES
    counts["planned_encounters"] += len(plan["carried_encounters"])
    return {k: n for k, n in counts.items() if n}, coded


def _record_stat(r: dict) -> str:
    return {LESION_CODE: "lesions", FINDING_CODE: "findings",
            CONCLUSION_CODE: "conclusions"}.get(r.get("code"), "biomarkers")  # fmt: skip


def _planned_counts(plan: dict) -> dict[str, Counter]:
    """What ``_soft_delete_planned`` would remove / what stays, per target."""
    stats: dict[str, Counter] = {s: Counter() for s in STAT_OF.values()}
    for e, _ in plan["remove_hard"]:
        stats[STAT_OF[e]]["removed"] += 1
    for e, rows in plan["existing"].items():
        stats[STAT_OF[e]]["kept"] += sum(1 for r in rows if _mine(r) and r["id"] in plan["keep"][e])
    for r in plan["remove_records"]:
        stats[_record_stat(r)]["removed"] += 1
    for r in plan["records"]:
        if _protected(r):
            stats[_record_stat(r)]["kept"] += 1
    stats["planned_encounters"]["removed"] += len(plan["remove_encounters"])
    stats["planned_encounters"]["kept"] += sum(1 for r in plan["encounters"] if _protected(r))
    return stats


async def _soft_delete_planned(
    db, plan: dict, *, patient_id: str, reason: str, stats: dict[str, Counter]
) -> None:
    """Soft-delete the rows ``_plan_removal`` marked (never a hard delete; the
    DB helpers refuse verified / corrected rows on their own as well)."""
    pid = patient_id
    stale = plan.get("stale") or {}

    def count(stat: str, kind: str, row_id: int) -> None:
        stats[stat]["removed"] += 1
        if row_id in stale.get(kind, ()):  # #1100: a part of "removed"
            stats[stat]["removed_stale_transcription"] += 1

    for e, r in plan["remove_hard"]:
        if await db.soft_delete_hard_fact(e, r["id"], patient_id=pid, deleted_by=reason):
            await db.soft_delete_codings_of(e, r["id"], patient_id=pid, deleted_by=reason)
            count(STAT_OF[e], e, r["id"])
    for r in plan["remove_records"]:
        if await db.soft_delete_extracted_record(patient_id=pid, record_id=r["id"], reason=reason):
            await db.soft_delete_codings_of("fact", r["id"], patient_id=pid, deleted_by=reason)
            count(_record_stat(r), "record", r["id"])
    for r in plan["remove_encounters"]:
        if await db.soft_delete_planned_encounter(
            patient_id=pid, encounter_id=r["id"], deleted_by=reason
        ):
            count("planned_encounters", "encounter", r["id"])


async def retract_document(
    db, *, patient_id: str, document_id: int, reason: str, dry_run: bool = True
) -> dict:
    """User-invoked rollback of this extractor's rows of ONE document
    (``curated_clinical_retract``): soft-deletes exactly what a re-extraction
    would remove (same ``_plan_removal``) and adds nothing. Verified /
    corrected rows, the rows they point to and every row another extractor
    wrote (lab rule facts) stay. ``dry_run`` only counts. Counts only.

    No birth-date guard: that guard protects writes of NEW facts dated from
    the page; a retract writes no fact and no date."""
    plan = await _plan_removal(db, patient_id=patient_id, document_id=document_id)
    would = _planned_counts(plan)
    if dry_run:
        stats = would
    else:
        stats = {s: Counter() for s in STAT_OF.values()}
        await _soft_delete_planned(db, plan, patient_id=patient_id, reason=reason, stats=stats)
        for s, c in would.items():
            if c["kept"]:
                stats[s]["kept"] = c["kept"]
    return {"stored": {k: {n: v for n, v in c.items() if v} for k, c in stats.items() if +c}}


REPLACE_TAG_PREFIX = "replace by "
# one replace run: its soft deletes land within this many seconds of each other,
# its inserts within this many seconds before its first soft delete
UNDO_DELETE_WINDOW_S = 600
UNDO_INSERT_WINDOW_S = 3600


def _iso_shift(iso: str, seconds: int) -> str:
    from datetime import datetime, timedelta

    moment = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ") + timedelta(seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def latest_replace(replaced: dict) -> dict | None:
    """The newest replace run among ``db.replaced_rows_of_document`` rows:
    ``{"tag", "replaced_at", "since", "rows"}`` (``rows`` = the rows that run
    soft-deleted: same tag, within ``UNDO_DELETE_WINDOW_S`` of its newest
    delete), or None when the document has none."""
    flat = [("hard", e, r) for e, rows in replaced["hard"].items() for r in rows]
    flat += [("record", None, r) for r in replaced["records"]]
    flat += [("encounter", None, r) for r in replaced["encounters"]]
    if not flat:
        return None
    newest = max(flat, key=lambda x: x[2]["deleted_at"])[2]
    tag, at = newest["tag"], newest["deleted_at"]
    floor = _iso_shift(at, -UNDO_DELETE_WINDOW_S)
    rows = [x for x in flat if x[2]["tag"] == tag and floor <= x[2]["deleted_at"] <= at]
    return {"tag": tag, "replaced_at": at, "since": min(r["deleted_at"] for _, _, r in rows),
            "rows": rows}  # fmt: skip


async def undo_replace_document(
    db, *, patient_id: str, document_id: int, reason: str, dry_run: bool = True,
    expect_replaced_at: str | None = None,
) -> dict:  # fmt: skip
    """The exact inverse of the newest atomic replace of ONE document
    (``curated_clinical_undo_replace``): the rows that replace inserted (written
    by the same extractor, created in its run) are soft-deleted and the rows it
    soft-deleted are restored, in every table (hard facts, clinical_records with
    their codings, planned encounters). Verified / corrected new rows stay.
    ``dry_run`` only counts and names the run (``replaced_at``); a real run
    needs ``expect_replaced_at`` = that value, so an older replace is never
    undone by mistake. Nothing is hard-deleted; calling it again after a
    partial failure finishes the rest."""
    pid = patient_id
    replaced = await db.replaced_rows_of_document(patient_id=pid, document_id=document_id)
    run = latest_replace(replaced)
    if run is None:
        return {"result": "no_replace"}
    extractor = run["tag"][len(REPLACE_TAG_PREFIX) :]
    since = _iso_shift(run["since"], -UNDO_INSERT_WINDOW_S)
    created = await db.created_rows_of_document(
        patient_id=pid, document_id=document_id, extracted_by=extractor, since=since,
        until=run["replaced_at"],
    )  # fmt: skip
    restore: Counter = Counter()
    for kind, entity, _row in run["rows"]:
        restore[STAT_OF[entity] if kind == "hard" else kind] += 1
    remove: Counter = Counter()
    kept_protected: Counter = Counter()
    new_rows = [("hard", e, r) for e, rows in created["hard"].items() for r in rows]
    new_rows += [("record", None, r) for r in created["records"]]
    new_rows += [("encounter", None, r) for r in created["encounters"]]
    for kind, entity, r in new_rows:
        stat = STAT_OF[entity] if kind == "hard" else kind
        (kept_protected if _protected(r) else remove)[stat] += 1
    out = {
        "replaced_at": run["replaced_at"], "replaced_by": extractor,
        "would_restore" if dry_run else "restored": dict(restore),
        "would_remove" if dry_run else "removed": dict(remove),
    }  # fmt: skip
    if kept_protected:
        out["kept_protected"] = dict(kept_protected)
    if dry_run:
        return {"result": "would_undo", **out}
    if expect_replaced_at != run["replaced_at"]:
        return {"result": "refused", "code": "replaced_at_mismatch",
                "replaced_at": run["replaced_at"]}  # fmt: skip
    for kind, entity, r in new_rows:  # the replace's own rows go first (idempotent)
        if _protected(r):
            continue
        if kind == "hard":
            if await db.soft_delete_hard_fact(entity, r["id"], patient_id=pid, deleted_by=reason):
                await db.soft_delete_codings_of(entity, r["id"], patient_id=pid,
                                                deleted_by=reason)  # fmt: skip
        elif kind == "record":
            if await db.soft_delete_extracted_record(patient_id=pid, record_id=r["id"],
                                                     reason=reason):  # fmt: skip
                await db.soft_delete_codings_of("fact", r["id"], patient_id=pid,
                                                deleted_by=reason)  # fmt: skip
        else:
            await db.soft_delete_planned_encounter(patient_id=pid, encounter_id=r["id"],
                                                   deleted_by=reason)  # fmt: skip
    tag = run["tag"]
    for kind, entity, r in run["rows"]:
        if kind == "hard":
            if await db.restore_replaced_hard_fact(entity, r["id"], patient_id=pid, tag=tag):
                await db.restore_codings_of(entity, r["id"], patient_id=pid, deleted_by=tag)
        elif kind == "record":
            if await db.restore_clinical_record(
                r["id"], patient_id=pid, restored_by="oncofiles", source="curated-undo-replace",
                reason=reason,
            ):  # fmt: skip
                await db.restore_codings_of("fact", r["id"], patient_id=pid, deleted_by=tag)
        else:
            await db.restore_replaced_encounter(r["id"], patient_id=pid, tag=tag)
    return {"result": "undone", **out}


async def replace_preview(db, *, patient_id: str, document_id: int) -> dict[str, int]:
    """What a ``store_document(replace=True)`` of ONE document would remove,
    per target: the same rows ``retract_document`` would remove (same
    ``_plan_removal``, read only). Counts only."""
    return (await replace_preview_detail(db, patient_id=patient_id, document_id=document_id))[
        "remove"
    ]


# entities whose own union key decides the replace guard; the others follow
# their parent (a stage its condition, a cycle / medication its course)
_GUARDED = ("condition", "medication_event", "procedure", "treatment_course")


def machine_guard(plan: dict, items: list[dict]) -> dict:
    """The replace guard (2026-12-18, doc 164: a replace whose re-run returned
    no procedures dropped two machine-verified ones): the machine-verified
    rows a replace would remove whose union key no NEW machine item covers.
    They stay (``carry_also`` of ``_plan_from``, so their parents stay too);
    a machine row is only ever replaced by a machine row of the same key.
    ``items``: the new run's stored items."""
    keys = {k for it in items if it.get("verification") == "machine" for k in _item_keys(it)}
    out: dict = {e: set() for e in ENTITIES}
    out["record"], out["encounter"] = set(), set()
    for e in _GUARDED:
        for r in plan["existing"][e]:
            if not _mine(r) or _protected(r) or r.get("verification") != "machine":
                continue
            key = UNION_KEYS[e](r)
            if key is None or key not in keys:
                out[e].add(r["id"])
    for kind, rows in (("record", plan["records"]), ("encounter", plan["encounters"])):
        for r in rows:
            if _protected(r) or r.get("verification") != "machine":
                continue
            if UNION_KEYS[kind](r) not in keys:
                out[kind].add(r["id"])
    return out


def _guard_counts(guard: dict, plan: dict) -> dict[str, int]:
    counts: Counter = Counter()
    for e in ENTITIES:
        counts[STAT_OF[e]] += len(guard.get(e, ()))
    for r in plan["records"]:
        if r["id"] in guard["record"]:
            counts[_record_stat(r)] += 1
    counts["planned_encounters"] += len(guard["encounter"])
    return {k: n for k, n in counts.items() if n}


async def replace_preview_detail(
    db, *, patient_id: str, document_id: int, items: list[dict] | None = None
) -> dict:
    """``replace_preview`` plus, per target, how many of the rows it would
    remove are machine-verified (``machine``): text the verifier found on the
    page, which a replace drops even when the re-run returns nothing in its
    place. A dry replace reports both so a shortfall of verified rows is
    visible before any write (verified / corrected rows are never removed).
    Counts only."""
    base = await _plan_removal(db, patient_id=patient_id, document_id=document_id)
    guard = machine_guard(base, items) if items is not None else None
    plan = _plan_from(base, None, carry_also=guard) if guard is not None else base
    remove = {s: c["removed"] for s, c in _planned_counts(plan).items() if c["removed"]}
    machine: Counter = Counter()
    for e, r in plan["remove_hard"]:
        if r.get("verification") == "machine":
            machine[STAT_OF[e]] += 1
    for r in plan["remove_records"]:
        if r.get("verification") == "machine":
            machine[_record_stat(r)] += 1
    for r in plan["remove_encounters"]:
        if r.get("verification") == "machine":
            machine["planned_encounters"] += 1
    out = {"remove": remove, "machine": dict(machine)}
    if guard is not None:
        out["kept_machine"] = _guard_counts(guard, base)
    return out


async def store_document(  # noqa: PLR0912, PLR0915
    db,
    *,
    patient_id: str,
    document_id: int,
    items: list[dict],
    document_date: str | None,
    birth_dates,
    model: str | None = None,
    source: dict | None = None,
    replace: bool = False,
) -> dict:
    """Merge ``items`` (verified items from ``llm_extract_clinical.
    extract_document``) into this extractor's rows of one document: a row
    whose union key a stored item covers is replaced, a row the run did not
    return stays (#819). Returns counts per target (added / removed /
    kept_protected / kept_missing_in_rerun), dropped items and warnings
    (``rerun_lost_many`` above ``RERUN_LOST_MANY`` coded rows) — no values.

    ``birth_dates`` are the ones the items were verified against: without
    any, the birth-date guard was inactive and nothing is written
    (``verifier.NoBirthDateError``).

    ``source`` (``source_state``: the document's current source reason, its
    pages and page text) lets a row the re-run did not return go when its
    transcription reasons no longer hold (#1100, ``removed_stale_transcription``);
    None keeps every such row as before.

    ``replace`` (the atomic replace of ``curated_clinical_extract(replace=
    true)``): no union. After the items are stored, EVERY unprotected row of
    this extractor that the document had before the run goes, exactly the set
    ``retract_document`` would remove (same ``_plan_removal`` on the same
    pre-insert snapshot); verified / corrected rows and the rows they point to
    stay, and a new item matching one of them reuses it. Inserts first,
    removals last (every DB helper commits on its own): a failure while storing
    leaves the old rows in place. The caller calls this only for a fully
    assessed document, so a failed re-run never empties a document. Counted
    as ``replaced_removed`` per target (= ``removed``)."""
    verifier.require_dob_for_write(birth_dates)
    pid = patient_id
    extracted_by = extracted_by_for(model)
    device_id = await device_id_for(db, model)
    stats: dict[str, Counter] = {s: Counter() for s in STAT_OF.values()}
    dropped: Counter = Counter()

    # ── plan the union (#819): only rows whose key a new item covers are replaced,
    # protected rows and rows the new run did not return stay. Nothing is
    # soft-deleted before the items are stored: the final plan uses the keys
    # of the items actually stored, so a dropped item never replaces a row.
    # With ``replace`` the plan is the retract plan: only protected rows (and
    # their parents) stay, and only they can be reused by a new item.
    if replace:
        plan = await _plan_removal(db, patient_id=pid, document_id=document_id)
    else:
        plan = await _plan_removal(
            db, patient_id=pid, document_id=document_id,
            new_keys={k for it in items for k in _item_keys(it)},
            cycle_hints=[h for it in items if (h := _cycle_hint(it))], source=source,
        )  # fmt: skip
    dropped_items: list[dict] = []
    cycle_keys: set[tuple] = set()  # _cycle_key of every cycle stored / reused
    regimen_by_id = {c["id"]: c["regimen_printed"] for c in plan["existing"]["treatment_course"]}
    existing, records, encounters, keep = (
        plan["existing"], plan["records"], plan["encounters"], plan["keep"],
    )  # fmt: skip

    kept = {e: {KEYS[e](r): r for r in rows if r["id"] in keep[e]} for e, rows in existing.items()}
    kept["record"] = {KEYS["record"](r): r for r in records if _protected(r)}
    kept["encounter"] = {KEYS["encounter"](r): r for r in encounters if _protected(r)}

    async def provenance(target_type: str, target_id: int, item: dict) -> None:
        await db.add_provenance(
            ProvenanceRecord(
                target_type=target_type, target_id=target_id, target_version=1,
                activity="extract", agent_role="assembler", agent_device_id=device_id,
                source_document_id=document_id, page_number=item.get("page_number"),
                quote=item["evidence"], reason=",".join(item["reasons"]) or None,
            ),
            patient_id=pid,
        )  # fmt: skip

    inserters = {
        "condition": db.insert_condition,
        "cancer_stage": db.insert_cancer_stage,
        "treatment_course": db.insert_treatment_course,
        "treatment_cycle": db.insert_treatment_cycle,
        "medication_event": db.insert_medication_event,
        "procedure": db.insert_procedure,
    }

    async def put(entity: str, model, item: dict) -> tuple[int, bool]:
        """(row id, newly inserted?)"""
        hit = kept[entity].get(KEYS[entity](model.model_dump()))
        if hit is not None:
            stats[STAT_OF[entity]]["kept_protected"] += 1
            return hit["id"], False
        saved = await inserters[entity](model, patient_id=pid)
        await provenance(entity, saved.id, item)
        stats[STAT_OF[entity]]["added"] += 1
        return saved.id, True

    async def put_record(stat: str, record: dict, item: dict) -> tuple[int, bool]:
        hit = kept["record"].get(KEYS["record"](record))
        if hit is not None:
            stats[stat]["kept_protected"] += 1
            return hit["id"], False
        rid = await db.insert_extracted_record(
            patient_id=pid, document_id=document_id, record=record, extracted_by=extracted_by
        )
        await provenance("fact", rid, item)
        stats[stat]["added"] += 1
        return rid, True

    def common(item: dict, **extra) -> dict:
        return _common(item, document_id, extracted_by, **extra)

    by_kind: dict[str, list[dict]] = {}
    for it in items:
        by_kind.setdefault(it["kind"], []).append(it)

    # ── diagnoses → conditions (+ stage, + printed code)
    diagnoses = sorted(
        by_kind.get("diagnoses", []), key=lambda i: i["fields"].get("role") != "primary"
    )
    primaries: set[int] = set()
    for it in diagnoses:
        f, d = it["fields"], it["derived"]
        role = f.get("role")
        # a metastasis points to the primary only when the document names exactly one
        primary_id = next(iter(primaries)) if role == "metastasis" and len(primaries) == 1 else None
        cond = Condition(
            printed_text=f["text_as_printed"],
            asserted_at=_iso(it),
            recorded_at=document_date,
            body_site=f.get("site_as_printed"),
            is_primary_cancer=bool(d.get("is_primary_cancer")),
            primary_condition_id=primary_id,
            clinical_certainty=d.get("certainty"),
            **common(it, role=role, code_printed=f.get("code_as_printed")),
        )
        cid, new = await put("condition", cond, it)
        if role == "primary":
            primaries.add(cid)
        if new and d.get("icd10"):
            await db.add_coding(
                Coding(owner_type="condition", owner_id=str(cid), system=MKCH10_SYSTEM,
                       code=d["icd10"], display=f["text_as_printed"], is_original=True),
                patient_id=pid,
            )  # fmt: skip
        if f.get("stage_as_printed"):
            parts = parse_stage(f["stage_as_printed"])
            stage = CancerStage(
                condition_id=cid, printed=f["stage_as_printed"], system=parts.get("system"),
                prefix=parts.get("prefix"), t=parts.get("t"), n=parts.get("n"), m=parts.get("m"),
                stage_group=parts.get("stage_group"), **common(it),
            )  # fmt: skip
            await put("cancer_stage", stage, it)

    # ── allergies → conditions (problem-list item, kind allergy in metadata, #815)
    for it in by_kind.get("allergies", []):
        f = it["fields"]
        cond = Condition(
            printed_text=f.get("text_as_printed") or f["substance_as_printed"],
            category="problem-list-item", asserted_at=_iso(it), recorded_at=document_date,
            **common(it, condition_kind="allergy", substance=f.get("substance_as_printed"),
                     reaction=f.get("reaction_as_printed")),
        )  # fmt: skip
        await put("condition", cond, it)

    # ── treatment courses (a derived course of a kept cycle stays derived, #799)
    courses: list[tuple[int, str]] = []  # printed courses: (id, regimen as printed)
    derived: dict[tuple, int] = {}  # folded words → derived course id (this document only)
    for r in kept["treatment_course"].values():
        if _is_derived(r):
            derived.setdefault(_words(r["regimen_printed"]), r["id"])
        else:
            courses.append((r["id"], r["regimen_printed"]))
    for it in by_kind.get("treatment_courses", []):
        f, d = it["fields"], it["derived"]
        course = TreatmentCourse(
            regimen_printed=f["regimen_as_printed"], line_of_therapy=d.get("line"),
            intent=d.get("intent"), start_at=_iso(it, "start_date"), end_at=_iso(it, "end_date"),
            **common(it, line_printed=f.get("line_as_printed"),
                     intent_printed=f.get("intent_as_printed")),
        )  # fmt: skip
        cid, _ = await put("treatment_course", course, it)
        regimen_by_id.setdefault(cid, f["regimen_as_printed"])
        if all(c != cid for c, _ in courses):
            courses.append((cid, f["regimen_as_printed"]))

    def matching(tokens) -> set[int]:
        """Printed courses of this document whose regimen matches any token
        as whole words (case / diacritics ignored; never inside a word)."""
        return {c for c, reg in courses for t in tokens if _same_regimen(t, reg)}

    def course_for(regimen: str | None) -> int | None:
        """The course a printed regimen names, or the document's only course
        (printed courses only; exactly one candidate, never a pick)."""
        ids = matching([regimen]) if regimen else {c for c, _ in courses}
        return next(iter(ids)) if len(ids) == 1 else None

    drugs = list(dict.fromkeys(
        m["fields"]["drug_as_printed"] for m in by_kind.get("medications", [])
        if m["fields"].get("drug_as_printed")
    ))  # fmt: skip

    def cycle_tokens(it: dict) -> tuple[str | None, list[str]]:
        """Regimen / drug names printed INSIDE the cycle's own evidence:
        (the cycle's printed regimen or None, the document's drug names)."""
        ev = _words(it["evidence"])

        def printed(name) -> bool:
            return bool(name) and len("".join(_words(name))) >= 3 and _within(_words(name), ev)

        reg = it["fields"].get("regimen_as_printed")
        return (reg if printed(reg) else None), [x for x in drugs if printed(x)]

    async def derived_course(token: str, it: dict) -> int:
        """A minimal course named by a token printed in the cycle's evidence:
        always unverified, own provenance (activity derive), deduplicated only
        within this document, never merged with a printed course."""
        key = _words(token)
        if key in derived:
            return derived[key]
        meta = {
            "extractor": EXTRACTOR_VERSION, "verifier": CLINICAL_VERIFIER_VERSION,
            "derived_from": "cycle", "unverified_reasons": [DERIVED_REASON],
        }  # fmt: skip
        course = TreatmentCourse(
            regimen_printed=token, source_document_id=document_id,
            page_number=it.get("page_number"), evidence=it["evidence"],
            extracted_by=extracted_by, verification="unverified",
            metadata_json=json.dumps(meta, ensure_ascii=False),
        )  # fmt: skip
        saved = await db.insert_treatment_course(course, patient_id=pid)
        await db.add_provenance(
            ProvenanceRecord(
                target_type="treatment_course", target_id=saved.id, target_version=1,
                activity="derive", agent_role="assembler", agent_device_id=device_id,
                source_document_id=document_id, page_number=it.get("page_number"),
                quote=it["evidence"], reason=DERIVED_REASON,
            ),
            patient_id=pid,
        )  # fmt: skip
        stats["treatment_courses"]["added"] += 1
        stats["treatment_courses"]["derived"] += 1
        derived[key] = saved.id
        regimen_by_id[saved.id] = token
        return saved.id

    # ── cycles (administered / postponed)
    cycles: list[tuple[int, int, str]] = []  # (cycle id, course id, cycle number)
    for it in by_kind.get("cycles", []):
        f, d = it["fields"], it["derived"]
        course_id = course_for(f.get("regimen_as_printed"))
        if course_id is None:
            # #799: no single printed course → link by the regimen / drug printed in
            # the cycle's evidence when exactly one course matches, else derive one
            reg, found = cycle_tokens(it)
            hits = matching([reg] if reg else found)
            if len(hits) == 1:
                course_id = next(iter(hits))
            elif reg or len(found) == 1:
                course_id = await derived_course(reg or found[0], it)
        if course_id is None:
            dropped["cycle_without_course"] += 1
            dropped_items.append(it)
            continue
        status = f.get("status")
        day = _iso(it)
        cycle = TreatmentCycle(
            course_id=course_id, cycle_number_printed=f.get("cycle_as_printed"),
            actual_at=day if status != "postponed" else None,
            planned_at=day if status == "postponed" else None,
            status=status if status in CYCLE_STATUSES else None,
            status_reason=f.get("reason_as_printed"), **common(it),
        )  # fmt: skip
        cyc_id, _ = await put("treatment_cycle", cycle, it)
        cycles.append((cyc_id, course_id, str(d.get("cycle_number") or "")))
        cycle_keys.add(_cycle_key(regimen_by_id.get(course_id), f.get("cycle_as_printed"), day))

    # ── medication doses
    for it in by_kind.get("medications", []):
        f, d = it["fields"], it["derived"]
        cycle_id = course_id = None
        m = re.search(r"\d+", f.get("cycle_as_printed") or "")
        if m:
            hits = [(c, co) for c, co, num in cycles if num == m.group(0)]
            if len(hits) == 1:
                cycle_id, course_id = hits[0]
        dose_printed = " ".join(
            x for x in (f.get("dose_as_printed"), f.get("unit_as_printed")) if x
        )
        event = MedicationEvent(
            kind=_MED_KIND.get(f.get("status") or "", "statement"), course_id=course_id,
            cycle_id=cycle_id, ingredient_printed=f["drug_as_printed"],
            dose_value=d.get("dose_value"), dose_unit_ucum=d.get("unit_ucum"),
            dose_printed=dose_printed or None, normalization_basis=d.get("basis"),
            route=f.get("route_as_printed"), effective_start=_iso(it, "start_date"),
            effective_end=_iso(it, "end_date"), **common(it, status_printed=f.get("status")),
        )  # fmt: skip
        await put("medication_event", event, it)

    # ── procedures (surgery, biopsy, imaging, radiotherapy, endoscopy, other)
    imaging: list[tuple[int, str]] = [
        (r["id"], _day(r.get("performed_at")))
        for r in kept["procedure"].values()
        if r["kind"] == "imaging"
    ]
    # #1104: examination key -> imaging procedure of this document, and back
    exams: dict[str, int] = {}
    exam_of: dict[int, dict] = {}
    for r in kept["procedure"].values():
        ident = _metadata(r).get("examination") if r["kind"] == "imaging" else None
        if isinstance(ident, dict) and ident.get("key"):
            exams.setdefault(ident["key"], r["id"])
            exam_of[r["id"]] = ident
    for it in by_kind.get("procedures", []):
        f, d = it["fields"], it["derived"]
        ident = d.get("examination") if f.get("type") == "imaging" else None
        extra = _exam_meta(d, ident) if f.get("type") == "imaging" else {}
        proc = Procedure(
            kind=f.get("type") or "other", printed_text=f["description_as_printed"],
            performed_at=_iso(it), performed_end=_iso(it, "end_date"), **common(it, **extra),
        )  # fmt: skip
        proc_id, _ = await put("procedure", proc, it)
        if proc.kind == "imaging" and all(p != proc_id for p, _ in imaging):
            imaging.append((proc_id, _day(proc.performed_at)))
        if ident:
            exams.setdefault(ident["key"], proc_id)
            exam_of.setdefault(proc_id, ident)
    # #1104 v15: the examination a radiology report reports, once per examination
    seen_exams: set[tuple] = set()
    for it in by_kind.get("examinations", []):
        f, d = it["fields"], it["derived"]
        ident = d.get("examination")
        same = (_day(_iso(it)), _fold(f["exam_as_printed"]))
        if (ident and ident["key"] in exams) or same in seen_exams:
            continue  # printed again (a header on every page)
        seen_exams.add(same)
        proc = Procedure(
            kind="imaging", printed_text=f["exam_as_printed"], performed_at=_iso(it),
            **common(it, derived_from="report_examination", **_exam_meta(d, ident)),
        )  # fmt: skip
        proc_id, _ = await put("procedure", proc, it)
        if all(p != proc_id for p, _ in imaging):
            imaging.append((proc_id, _day(proc.performed_at)))
        if ident:
            exams[ident["key"]] = proc_id
            exam_of[proc_id] = ident

    async def examination_of(it: dict) -> tuple[int | None, dict | None]:
        """(imaging procedure id, examination identity) of a lesion / finding /
        conclusion (#1104): the procedure of its examination in this document
        (the same key, or the one key a less specific mention can only mean);
        none yet → one procedure row for the examination, made from the block
        heading. Without an examination of its own: the document's imaging
        procedure of the same day, or its only one for a document-dated item
        (the pre-#1104 rule), with that procedure's examination."""
        f, d = it["fields"], it["derived"]
        ident = d.get("examination")
        if ident:
            canon = imaging_exam.canonical_keys(
                [i for k in exams if (i := imaging_exam.parse_key(k))] + [ident]
            )
            hits = {exams[k] for k in exams if canon.get(k) == canon[ident["key"]]}
            if len(hits) == 1:
                return hits.pop(), ident
            if hits:  # two procedures of this document could be it: never a pick
                return None, ident
            proc = Procedure(
                kind="imaging", printed_text=f["exam_as_printed"], performed_at=ident["date"],
                source_document_id=document_id, page_number=it.get("page_number"),
                evidence=f.get("date_evidence") or it["evidence"], extracted_by=extracted_by,
                verification=it["verification"],
                metadata_json=_meta(it, derived_from="examination_block",
                                    **_exam_meta(d, ident)),
            )  # fmt: skip
            proc_id, _ = await put("procedure", proc, it)
            exams[ident["key"]] = proc_id
            exam_of[proc_id] = ident
            imaging.append((proc_id, _day(ident["date"])))
            return proc_id, ident
        day = _iso(it)
        same_day = [p for p, pday in imaging if day and pday == _day(day)]
        if len(same_day) != 1 and d.get("date_source") == "document" and len(imaging) == 1:
            same_day = [imaging[0][0]]
        if len(same_day) != 1:
            return None, None
        return same_day[0], exam_of.get(same_day[0])

    # ── vaccinations / screenings → procedures (kind vaccination / screening, #815)
    for it in by_kind.get("vaccinations", []):
        f, d = it["fields"], it["derived"]
        proc = Procedure(
            kind="vaccination", printed_text=f["vaccine_as_printed"], performed_at=_iso(it),
            **common(it, dose_printed=f.get("dose_as_printed"),
                     dose_number=d.get("dose_number")),
        )  # fmt: skip
        await put("procedure", proc, it)
    for it in by_kind.get("screenings", []):
        f = it["fields"]
        proc = Procedure(
            kind="screening", printed_text=f["test_as_printed"], performed_at=_iso(it),
            outcome=f.get("result_as_printed"), **common(it),
        )  # fmt: skip
        await put("procedure", proc, it)

    # ── CT lesion sizes → clinical_records LESION_SIZE (mm)
    for it in by_kind.get("lesions", []):
        f, d = it["fields"], it["derived"]
        day = _iso(it)
        proc_id, ident = await examination_of(it)
        dims = d.get("dims_mm") or []
        printed_nums = re.findall(r"\d+(?:[.,]\d+)?", f.get("size_as_printed") or "")
        record = {
            "record_type": "imaging", "code": LESION_CODE, "param": f["lesion_as_printed"],
            "value_num": max(float(n.replace(",", ".")) for n in printed_nums)
            if printed_nums else None,
            "value_text": f.get("size_as_printed") if len(dims) > 1 else None,
            "unit": f.get("unit_as_printed") or d.get("unit"),
            "value_canonical": d.get("size_mm"),
            "unit_canonical": "mm" if d.get("size_mm") is not None else None,
            "occurred_at": day, "page_number": it.get("page_number"), "evidence": it["evidence"],
            "effective_precision": (it["dates"].get("date") or {}).get("precision"),
            "verification": it["verification"],
        }  # fmt: skip
        record["metadata"] = json.loads(_meta(
            it, date_source=d.get("date_source"), dims_mm=dims,
            size_basis="longest_printed_dimension" if len(dims) > 1 else "single",
            imaging_procedure_id=proc_id, **_exam_meta(d, ident),
            # #1095: the comparison value of THIS lesion, never a row of its own
            previous_size_printed=f.get("previous_size_as_printed"),
            previous_dims_mm=d.get("previous_dims_mm"),
            previous_size_mm=d.get("previous_size_mm"),
            compared_to=f.get("compared_to"), compared_to_date=d.get("compared_to_date"),
            organ=f.get("organ_as_printed"), side=f.get("side_as_printed"),
            segment=f.get("segment_as_printed"), is_example=d.get("is_example") or None,
        ))  # fmt: skip
        await put_record("lesions", record, it)

    # ── size-less imaging findings and the radiologist's conclusion (#1095)
    for kind, code in (("findings", FINDING_CODE), ("conclusions", CONCLUSION_CODE)):
        for it in by_kind.get(kind, []):
            f, d = it["fields"], it["derived"]
            text_field = "finding_as_printed" if kind == "findings" else "text_as_printed"
            record = {
                "record_type": "imaging", "code": code,
                "param": f.get("site_as_printed") if kind == "findings" else None,
                "value_text": f[text_field], "occurred_at": _iso(it),
                "page_number": it.get("page_number"), "evidence": it["evidence"],
                "effective_precision": (it["dates"].get("date") or {}).get("precision"),
                "verification": it["verification"],
            }  # fmt: skip
            proc_id, ident = await examination_of(it)
            record["metadata"] = json.loads(_meta(
                it, date_source=d.get("date_source"),
                response_printed=f.get("response_as_printed"),
                presence=f.get("presence"), is_example=d.get("is_example") or None,
                imaging_procedure_id=proc_id, **_exam_meta(d, ident),
            ))  # fmt: skip
            await put_record(kind, record, it)

    # ── biomarkers / genomic results → clinical_records
    for it in by_kind.get("biomarkers", []):
        f, d = it["fields"], it["derived"]
        record = {
            "record_type": d.get("record_type") or "biomarker", "code": d.get("code"),
            "param": f["marker_as_printed"],
            "value_text": f.get("result_as_printed") or f.get("variant_as_printed"),
            "occurred_at": _iso(it), "page_number": it.get("page_number"),
            "evidence": it["evidence"],
            "effective_precision": (it["dates"].get("date") or {}).get("precision"),
            "verification": it["verification"],
        }  # fmt: skip
        record["metadata"] = json.loads(_meta(
            it, date_source=d.get("date_source"), specimen=d.get("specimen"),
            method=d.get("method"), method_evidence_from=d.get("method_evidence_from"),
        ))  # fmt: skip
        rid, new = await put_record("biomarkers", record, it)
        if new:
            for variant in dict.fromkeys(_HGVS.findall(f.get("variant_as_printed") or "")):
                await db.add_coding(
                    Coding(owner_type="fact", owner_id=str(rid), system=HGVS_SYSTEM,
                           code=variant, display=f.get("variant_as_printed"), is_original=True),
                    patient_id=pid,
                )  # fmt: skip

    # ── planned dates → a planned cycle of the only course, else a planned encounter
    for it in by_kind.get("planned", []):
        f = it["fields"]
        day = _iso(it)
        if not day:
            dropped["planned_without_date"] += 1
            continue
        course_id = course_for(None) if f.get("what") == "cycle" else None
        if course_id is not None:
            cycle = TreatmentCycle(
                course_id=course_id, planned_at=day, status="planned",
                **common(it, description=f.get("description_as_printed")),
            )  # fmt: skip
            await put("treatment_cycle", cycle, it)
            cycle_keys.add(_cycle_key(regimen_by_id.get(course_id), "", day))
            continue
        kind = _PLANNED_KIND.get(f.get("what") or "", "other")
        hit = kept["encounter"].get((kind, day))
        if hit is not None:
            stats["planned_encounters"]["kept_protected"] += 1
            continue
        enc_id = await db.insert_planned_encounter(
            patient_id=pid, document_id=document_id, start_at=day, kind=kind,
            title=f.get("description_as_printed"), page_number=it.get("page_number"),
            evidence=it["evidence"], extracted_by=extracted_by,
            verification=it["verification"], metadata=json.loads(_meta(it)),
        )  # fmt: skip
        await provenance("encounter", enc_id, it)
        stats["planned_encounters"]["added"] += 1

    if replace:
        # ── atomic replace: every unprotected row from before the run goes (the
        # retract set on the pre-insert snapshot), except a machine-verified row
        # no new machine item covers (``machine_guard``): it stays, with its parents
        stored_items = [it for it in items if not any(it is x for x in dropped_items)]
        guard = machine_guard(plan, stored_items)
        final = _plan_from(plan, None, carry_also=guard)
        await _soft_delete_planned(
            db, final, patient_id=pid, reason=f"replace by {extracted_by}", stats=stats
        )
        for c in stats.values():
            if c["removed"]:
                c["replaced_removed"] = c["removed"]
        for stat, n in _guard_counts(guard, plan).items():
            stats[stat]["kept_machine"] += n
    else:
        # ── replace only what a stored item covers; report what the re-run did not return
        stored_keys = cycle_keys | {
            k for it in items if not any(it is x for x in dropped_items) for k in _item_keys(it)
        }
        final = _plan_from(plan, stored_keys, source=source, carry_also={
            **plan["carried"],
            "record": {r["id"] for r in plan["carried_records"]},
            "encounter": plan["carried_encounters"],
        })  # fmt: skip
        await _soft_delete_planned(
            db, final, patient_id=pid, reason=f"re-extraction by {extracted_by}", stats=stats
        )
    missing, coded_missing = _missing_counts(final)
    for stat, n in missing.items():
        stats[stat]["kept_missing_in_rerun"] += n
    warnings = []
    if coded_missing > RERUN_LOST_MANY:
        warnings.append(
            {"warning": "rerun_lost_many", "document_id": document_id, "coded_rows": coded_missing}
        )
    stored = {k: dict(c) for k, c in stats.items() if c}
    return {
        "stored": stored,
        "rerun": rerun_summary(stored),
        "dropped": dict(sorted(dropped.items())),
        "extracted_by": extracted_by,
        "warnings": warnings,
    }

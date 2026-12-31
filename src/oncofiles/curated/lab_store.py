"""Store verified LLM lab facts of ONE document (#714, phase 2b for labs).

Labs whose layout has no rule parser get no lab facts from the index: no new
layout parsers are allowed, and the LLM lab extractor (``llm_extract``) ran in
shadow mode only. This module is the write path for its verified output,
**off by default** (``LLM_LAB_WRITE_ENABLED``); the only caller is the tool layer's write
job ``_lab_job``, run by the MCP tool ``curated_lab_extract`` and, since #1137, by the
automatic post-filing stage while ``AUTO_EXTRACT_ENABLED`` is on (lock test
``tests/test_llm_lab_write.py``).

Rules (infra conditions on #714):

* ``extracted_by = llm-lab-v<N>/<model>`` (``N`` follows the extractor's
  ``EXTRACTOR_VERSION``), source ``curated-llm-lab``; family
  ``database._facts.LLM_LAB_FAMILY``. Every row carries page, evidence and
  verification and gets one ``provenance`` row (activity extract, agent role
  assembler, the extractor device).
* Verification is ``machine`` or ``unverified`` only, never ``verified``: a
  fact with any reason is unverified, and a fact read from the reasoning
  channel is unverified with ``llm_reasoning_channel`` whatever else holds.
  Transcription reasons stay as the verifier set them (never removed).
* ``verifier.require_dob_for_write`` before anything is written.
* Dedupe: never stored when the same document already holds a coded fact of
  the same code and day that this family did not write (rule facts first of
  all, but also manual or other extractors' rows) — ``skipped_rule_exists``.
  Days are compared as spans (#726, #826): a value under a printed range
  stands for every day of its window, on EITHER side, so a rule range blocks
  an LLM day or range that overlaps it and an LLM range is blocked by a rule
  day or range inside it; only disjoint spans are two results. An OPEN
  range (``date_range_open``, #933) is a range whose start is unknown: the
  rule parser dates it at the printed end (``occurred_at``) and could not
  read, or could not trust, the start (``facts_rules._date_at_range_end``).
  Its window is therefore every day up to and including that end (and every
  day when no end is known either), so it blocks an LLM day or range that
  reaches into it, the same overlap rule as a closed range. An undated
  LLM fact is blocked by any fact of its code in the document.
  Uncoded facts (label not in ``fact_codes``) are not stored
  (``skipped_uncoded``): there is no code to dedupe or chart them by; nor are
  codes outside the lab categories (``skipped_not_lab``: biomarker / gene
  codes belong to the clinical extractor).
* Stable ids: ``fact_identity`` with ``family = llm-lab``, so an LLM fact id
  never equals a rule fact id (the active ``fhir_id`` index is unique).
* A sampled re-run may leave out a result it read before, so a re-extraction
  is a union (``_unread_rows``, as #819 for the clinical kinds): an old
  ``machine`` row stays when the new run returned nothing for it, no other
  writer holds it, and today's verifier still accepts its quote on today's
  page under the same code (its printed day, transcription reasons and
  birth dates of today included, ``SourceState``). Every other old row is replaced as before.
* Re-extraction goes through ``replace_document_facts(family=llm-lab)``: it
  soft-deletes only this family's rows of the document, with an audit row,
  and never verified / corrected ones; the rule re-extraction
  (``family=None``) never sees this family's rows.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass

from oncofiles.curated import verifier
from oncofiles.curated.facts_rules import Vocabulary, range_window
from oncofiles.curated.llm_extract import EXTRACTOR_VERSION
from oncofiles.database._facts import LLM_LAB_FAMILY, PROTECTED_VERIFICATION
from oncofiles.models import Device, ProvenanceRecord

# llm-extract-v10 → llm-lab-v10: a prompt/schema change of the extractor is a new writer version
WRITER_VERSION = f"{LLM_LAB_FAMILY}-v{EXTRACTOR_VERSION.rsplit('-v', 1)[1]}"
WRITE_LABELS = ("machine", "unverified")  # never verified / corrected
# lab kinds only: biomarker / gene codes belong to the clinical extractor (#726)
LAB_CATEGORIES = frozenset({"lab", "tumor_marker", "vital"})


def extracted_by_for(model: str | None) -> str:
    return f"{WRITER_VERSION}/{model}" if model else WRITER_VERSION


async def device_id_for(db, model: str | None) -> int:
    device = await db.upsert_device(
        Device(
            kind="llm-extractor",
            name="oncofiles.curated.llm_extract",
            version=f"{WRITER_VERSION}+{EXTRACTOR_VERSION}+verifier-{verifier.VERIFIER_VERSION}",
            model=model or None,
            note="local model on stored sidecar text; generic verifier decides machine",
        )
    )
    return device.id


def _label(fact: dict) -> dict:
    """A copy of a verified fact with the write rules applied (labels, reasons)."""
    f = dict(fact)
    meta = dict(f.get("metadata") or {})
    reasons = list(meta.get("unverified_reasons") or [])
    if (
        verifier.REASONING_CHANNEL_NEVER_MACHINE
        and verifier.from_reasoning_channel(f)
        and verifier.REASONING_CHANNEL_REASON not in reasons
    ):
        reasons.append(verifier.REASONING_CHANNEL_REASON)
    if reasons:
        meta["unverified_reasons"] = reasons
    meta["writer"] = WRITER_VERSION
    meta["extractor"] = EXTRACTOR_VERSION
    f["metadata"] = meta
    label = f.get("verification")
    f["verification"] = "machine" if label == "machine" and not reasons else "unverified"
    return f


def _meta(value) -> dict:
    if isinstance(value, dict):
        return value
    try:
        out = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return out if isinstance(out, dict) else {}


# Bounds of an open range window (ISO days compare as strings).
_NO_START = "0000-01-01"
_NO_END = "9999-12-31"


def _span(occurred_at, meta: dict) -> tuple[str, str] | None:
    """(first, last) day a fact stands for: the printed range when it was
    dated under one (#726), else its own day; None when undated.

    An open range (``date_range_open``, #933: start unknown, ``occurred_at`` =
    the printed end) stands for every day up to that end; with no end either,
    for every day."""
    day = (occurred_at or "")[:10]
    if window := range_window(meta):
        return window
    if meta.get("date_range_open"):
        end = str(meta.get("date_range_end") or day or "")[:10]
        return (_NO_START, end or _NO_END)
    return (day, day) if day else None


def _blocked(fact: dict, others: list[dict]) -> bool:
    """Another writer already holds this code on a day of this fact's span."""
    code = fact.get("code")
    mine = _span(fact.get("occurred_at"), _meta(fact.get("metadata")))
    for o in others:
        if o.get("code") != code:
            continue
        if mine is None:
            return True  # undated: any value of this code in the document wins
        theirs = _span(o.get("occurred_at"), _meta(o.get("metadata_json")))
        if theirs and mine[0] <= theirs[1] and theirs[0] <= mine[1]:
            return True
    return False


@dataclass(frozen=True)
class SourceState:
    """What the verifier knows about the document today. Without it (or without
    a known birth date) no old row is kept (fail closed)."""

    birth_dates: frozenset[str]
    source_reason: str | None
    source_reason_pages: list | None
    document_category: str | None
    # the page texts the extraction read (through ``llm_input``); never read here
    pages: dict[int, str]


def _still_valid(row: dict, vocab: Vocabulary, source: SourceState) -> bool:
    """Would today's verifier read the same result out of this row's quote, on
    today's page and with what is known about the source today?"""
    page = row.get("page_number") or 0
    text = source.pages.get(page)
    meta = _meta(row.get("metadata_json"))
    days = {str(d or "")[:10] for d in (row.get("occurred_at"), meta.get("date_range_start"),
                                        meta.get("date_range_end"))}  # fmt: skip
    if days & verifier._birth_isos(source.birth_dates):
        return False
    if not text or verifier.TRANSCRIPTION_REASONS.intersection(verifier.stored_reasons(row)):
        return False
    if not (days := days - {""}) or not all(verifier.date_printed(d, text) for d in days):
        return False  # its day, or both ends of its period, must be printed today
    value = row.get("value_text")
    if value is None and row.get("value_num") is not None:
        value = f"{row['value_num']:g}"
    fact = verifier.verify(
        {"label_as_printed": row.get("param"), "value": value, "unit_as_printed": row.get("unit"),
         "evidence": row.get("evidence")},
        page_text=text, vocab=vocab, birth_dates=source.birth_dates,
        source_reason=verifier.reason_for_page(
            source.source_reason, source.source_reason_pages, page
        ),
        document_category=source.document_category,
    )  # fmt: skip
    reasons = set(fact["metadata"].get("unverified_reasons") or ())
    # the date was checked above; the rebuilt candidate carries none
    reasons -= {"date_unknown", "date_missing", "date_evidence_mismatch"}
    return fact["code"] == row.get("code") and not reasons


def _read_again(row: dict, facts: list[dict]) -> bool:
    """Did the new run return this result (same code, on a day of the row's
    span, or the same value or quote under another day)?"""
    quote = verifier.ws(row.get("evidence"))
    same = [f for f in facts if f.get("code") == row.get("code")]
    mine = {"code": row.get("code"), "occurred_at": row.get("occurred_at"),
            "metadata": _meta(row.get("metadata_json"))}  # fmt: skip
    if _blocked(mine, [{**f, "metadata_json": f.get("metadata")} for f in same]):
        return True
    return any(
        (f.get("value_num"), f.get("value_text")) == (row.get("value_num"), row.get("value_text"))
        or verifier.ws(f.get("evidence")) == quote
        for f in same
    )


async def _unread_rows(
    db,
    *,
    patient_id: str,
    document_id: int,
    facts: list[dict],
    others: list[dict],
    source: SourceState | None,
) -> tuple[set[int], dict[str, dict[str, int]]]:
    """(ids of this family's machine rows a re-run keeps, codes for the report)."""
    kept: Counter = Counter()
    dropped: Counter = Counter()
    keep: set[int] = set()
    rows = await db.extracted_records_of_document(
        patient_id=patient_id, document_id=document_id, family=LLM_LAB_FAMILY
    )
    if source is None or not source.birth_dates:
        return keep, {}
    machine = [r for r in rows if r.get("verification") == "machine"]
    unread = [r for r in machine if not _read_again(r, facts)]
    left_out = {r["id"] for r in unread}
    values = {(f.get("code"), f.get("value_num"), f.get("value_text")) for f in facts}
    # read again, but the same value is not among the new ones: a person looks
    replaced = Counter(
        r["code"]
        for r in machine
        if r["id"] not in left_out
        and (r["code"], r.get("value_num"), r.get("value_text")) not in values
    )
    if not unread:
        return keep, {"replaced_by_other_value": dict(sorted(replaced.items()))} if replaced else {}
    vocab = Vocabulary.from_rows(await db.fact_code_vocabulary())
    for r in unread:
        held = _blocked({**r, "metadata": _meta(r.get("metadata_json"))}, others)
        if not held and _still_valid(r, vocab, source):
            keep.add(r["id"])
            kept[r["code"]] += 1
        else:
            dropped[r["code"]] += 1
    report = {
        "kept_missing_in_rerun": kept,
        "dropped_missing_in_rerun": dropped,
        "replaced_by_other_value": replaced,
    }
    return keep, {k: dict(sorted(c.items())) for k, c in report.items() if c}


async def plan_document(
    db, *, patient_id: str, document_id: int, facts: list[dict], source: SourceState | None = None
) -> dict:
    """What a write of ``facts`` would store: the labelled facts and the
    skipped counts. Reads only; shared by the dry run and the write."""
    others = await db.coded_facts_outside_family(
        patient_id=patient_id, document_id=document_id, family=LLM_LAB_FAMILY
    )
    to_store: list[dict] = []
    skipped: Counter = Counter()
    for f in facts:
        if not f.get("code"):
            skipped["skipped_uncoded"] += 1
        elif f.get("category") not in LAB_CATEGORIES:
            skipped["skipped_not_lab"] += 1
        elif _blocked(f, others):
            skipped["skipped_rule_exists"] += 1
        else:
            to_store.append(_label(f))
    keep, rerun = await _unread_rows(
        db,
        patient_id=patient_id,
        document_id=document_id,
        facts=to_store,
        others=others,
        source=source,
    )
    return {
        "facts": to_store,
        "keep": keep,
        "rerun": rerun,  # machine rows left out or read with another value: {what: {code: n}}
        "skipped": dict(sorted(skipped.items())),
        "would_store": dict(sorted(Counter(f["verification"] for f in to_store).items())),
    }


async def store_document(
    db,
    *,
    patient_id: str,
    document_id: int,
    facts: list[dict],
    birth_dates,
    model: str | None = None,
    source: SourceState | None = None,
) -> dict:
    """Replace this family's facts of one document with ``facts`` (verified
    output of ``llm_extract.extract_document``). Counts only, no values.

    ``birth_dates`` are the ones the facts were verified against: without any,
    the birth-date guard was inactive and nothing is written."""
    verifier.require_dob_for_write(birth_dates)
    plan = await plan_document(
        db, patient_id=patient_id, document_id=document_id, facts=facts, source=source
    )
    extracted_by = extracted_by_for(model)
    device_id = await device_id_for(db, model)
    res = await db.replace_document_facts(
        patient_id=patient_id, document_id=document_id, facts=plan["facts"],
        extracted_by=extracted_by, family=LLM_LAB_FAMILY, keep=plan["keep"],
    )  # fmt: skip
    added: Counter = Counter()
    for row_id, f in res.pop("inserted"):
        meta = f.get("metadata") or {}
        await db.add_provenance(
            ProvenanceRecord(
                target_type="fact", target_id=row_id, target_version=1, activity="extract",
                agent_role="assembler", agent_device_id=device_id,
                source_document_id=document_id, page_number=f.get("page_number"),
                quote=f.get("evidence"),
                reason=",".join(meta.get("unverified_reasons") or []) or None,
            ),
            patient_id=patient_id,
        )  # fmt: skip
        added[f["verification"]] += 1
    stored = {
        "added": res["added"], "removed": res["removed"], "kept_verified": res["kept_verified"],
        "skipped_by_identity": res["skipped_by_identity"], **dict(sorted(added.items())),
        **{k: sum(codes.values()) for k, codes in plan["rerun"].items()},
    }  # fmt: skip
    return {"stored": stored, "skipped": plan["skipped"], "extracted_by": extracted_by}


async def retract_document(
    db, *, patient_id: str, document_id: int, reason: str, dry_run: bool = True
) -> dict:
    """User-invoked rollback (``curated_lab_retract``) of this family's facts
    of ONE document: soft-deletes exactly what a re-extraction would remove
    (every ``llm-lab*`` row that is not verified / corrected), with an audit
    row each, and adds nothing. Rule facts and every other writer's rows stay.
    Counts only. No birth-date guard: a retract writes no fact and no date."""
    rows = await db.extracted_records_of_document(
        patient_id=patient_id, document_id=document_id, family=LLM_LAB_FAMILY
    )
    kept = sum(1 for r in rows if r.get("verification") in PROTECTED_VERIFICATION)
    remove = [r for r in rows if r.get("verification") not in PROTECTED_VERIFICATION]
    if dry_run:
        removed = len(remove)
    else:
        removed = 0
        for r in remove:
            if await db.soft_delete_extracted_record(
                patient_id=patient_id, record_id=r["id"], reason=reason
            ):
                removed += 1
    counts = {k: v for k, v in (("removed", removed), ("kept", kept)) if v}
    return {"stored": {"lab_facts": counts} if counts else {}}

"""LLM-first extraction of the non-lab kinds (#726 item 4, #711 phase 2b).

Sibling of ``curated.llm_extract`` (lab values, #714): the LOCAL model reads
one page of stored sidecar text and lists, as printed, diagnoses, biomarker /
genomic results, treatment courses, cycles, medication doses, procedures
(surgery, biopsy, imaging, radiotherapy, endoscopy), CT lesion sizes and
planned dates — each with its verbatim evidence passage. It never decides
trust: every candidate goes through ``curated.verifier_clinical`` (generic,
no layout knowledge), which accepts it as ``machine`` or keeps it
``unverified`` with reason codes.

Two request profiles (#815): ``oncology`` (the kinds above, the v10 request
byte for byte) and ``general`` for general-health patients and vaccination /
preventive / dental documents (diagnoses incl. chronic ones, allergies,
genetic results incl. carrier / pharmacogenomic / risk variants, medications,
procedures, vaccinations, screenings, planned dates). ``profile_for`` picks it.

Nothing is invented: what a page does not print stays empty. The prompt says
"copy, never compute", items without evidence or without their one required
value are dropped here, and the verifier rejects anything whose evidence is
not on the page or whose key tokens are not inside the evidence.

* One call per page (text, not image), one call at a time (one LM Studio
  slot); must run inside ``cloud_guard.local_only()`` and only ever talks to
  ``curated.llm`` (LM Studio), never to a cloud client.
* Strict JSON instructions (no ``response_format`` by default, v2); the
  answer is parsed defensively. The call itself (settings, fallbacks,
  diagnostics) is the shared path in ``curated.llm_extract_call`` (#767).
  The worked examples (invented data, years 2027+) are built from
  ``EXAMPLES`` and must themselves verify as machine (tested).
* A truncated, empty or unparseable answer leaves the page NOT assessed —
  never "nothing found"; the write path stores nothing for such a document.

Bump ``EXTRACTOR_VERSION`` on ANY change to the prompt, the schema or the
normalisation: it is stored as ``extracted_by`` and in the device row.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from oncofiles import cloud_guard
from oncofiles.curated import llm, verifier_clinical
from oncofiles.curated import llm_extract_call as xcall
from oncofiles.curated.llm_extract import _text
from oncofiles.curated.llm_extract_call import AnswerError, PageResult
from oncofiles.curated.llm_input import (  # noqa: F401 (re-exported, #815)
    EXCLUDED_RAW_GENOTYPE,
    extraction_exclusion,
)
from oncofiles.curated.ocr_markers import strip_charts_pages
from oncofiles.database._facts import LLM_CLINICAL_FAMILY

# v2: no response_format, reasoning fallback; v3: shared call path, sampling
# switch, bounded answer budget and timeout (#767); v4: optional prefilled
# closed think block, timeout override (#770); v5: optional reasoning-off
# marker in the system message instead of /no_think (#770); v6: qwen sampling
# profiles follow the Qwen3.8 model card, prefill removed (#770); v7: the
# evidence must hold the printed date too (date on the line above → the
# evidence spans those lines; outside the evidence, i.e. more than two lines
# from the value → date null), dates copied as printed, one worked example
# for each case (#773); v8: lesion label copied as printed (never translated),
# unit null when none is printed, one worked example with a
# "2,4 x 1,9 cm" size on an imaging line (#773); v9: a truncated page is
# retried once as 2 line-boundary chunks (#773); v10: default request is the
# scorecard-validated one (qwen sampling + reasoning-off marker, env
# LLM_EXTRACT_SAMPLING / LLM_EXTRACT_REASONING_MARKER), also for writes (#773);
# v11: a second request profile "general" (general-health patients and
# vaccination / preventive / dental documents) adds vaccinations, allergies and
# screenings plus general genetics (carrier, pharmacogenomic, risk variant) with
# its own worked examples; the oncology request is byte-identical to v10 (#815);
# v12 (oncology request only, #1095): a lesion label holds organ + side +
# segment copied from the same sentence, a "13mm/p.8mm" comparison value is the
# previous size of the SAME lesion (``previous_size_as_printed`` +
# ``compared_to``, never its own lesion item), size-less imaging findings
# ("findings") and the radiologist's conclusion ("conclusions") are their own
# kinds; worked examples adjusted and one added. The general request is
# unchanged byte for byte. v13 (oncology request only, #1104): every lesion,
# finding and conclusion names the examination it belongs to
# (``exam_as_printed``, ``exam_date_as_printed`` + ``date_evidence``, the block
# heading line counts) and its ``context`` (this_examination |
# quoted_examination | history); a visit report quoting a CT block and a
# request's epicrisis have a worked example each (7 replaced, 10 added).
# v14 (#1104, production dry run: v12/v13 prompts overflowed the 32k context on
# dense pages): the imaging kinds are their own request ("imaging" profile,
# lesions + findings + conclusions with their examination, its own short
# instructions and examples without null fields); the oncology request drops
# them and is back near the v11 size; an oncology page carrying an imaging
# block gets both requests, an imaging document only the imaging one; one
# finding per site, findings beyond MAX_FINDINGS_PER_PAGE counted as dropped.
# The general request is unchanged byte for byte.
# v15 (#1104 production finding: a radiology report's own examination got no
# procedure row, so its findings were never anchored and imaging_overview
# showed the examination as quoted only): an imaging document is read with its
# own request ("imaging_report" profile) that also asks for the examination the
# report reports ("examinations": name and date as printed in its header or
# exam-date line, with ``date_evidence``); its items may leave their exam
# fields out. The oncology, general and imaging (quote) requests are unchanged
# byte for byte. Also v15: the two imaging requests (imaging and imaging_report)
# are cut into parts BY LINES when a page is long or its answer truncates
# (``IMAGING_DENSITY``, the #826 density split with line units: a visit page's
# imaging pass truncated even as two halves, so the page and its document were
# not assessed); each part carries the earlier dated / heading lines as
# "Context:" (rule added to both imaging prompts, so the imaging request
# changed too).
# v16 (#1104 production dry run of v15): when an imaging report's page was
# split into parts, no part returned the report's examination and its items
# stayed unanchored; items under a heading that sat only in a part's Context
# lost their examination; the per-page findings cap dropped real findings of a
# split page. Now the report's examination is its own small request on the
# head of the first page ("examination" request, once per document, never
# split); the per-page imaging_report request asks only for lesions, findings
# and conclusions; both imaging prompts say how an item under a Context
# heading names it; the findings cap scales with the number of parts.
# v17 (#1104 production dry run of v16: no imaging document got its
# examination, the 1-page report regressed from v15): the examination request
# read only the first 25 lines with content, and a real report's header block
# (institution, patient table, requesting doctor) fills them before the
# examination name and date. It now reads the whole first page with content
# (front matter dropped, capped at ``HEAD_MAX_CHARS``) and, when that page
# yields no verified examination of the report, the next page once. The
# preview reports ``imaging.exam_request`` and ``imaging.heading_rescue``
# (counts and codes only).
# v18 (#1104 production dry run of v17, read through its diagnostics): the
# documents are result printouts in which every block opens with a short date
# line ABOVE its examination heading (a stray separator and a modality label
# may stand between); the heading itself prints no date. The verifier now
# takes that line (``verifier_clinical.date_above``, verifier 11); the
# examination request returns the imaging block of such a printout (also when
# the page holds other blocks or visit text, and without a date), and both
# imaging prompts know a spaced-out conclusion heading ("Z á v e r").
# v19 (#1158, 128 production imaging rows named no examination): both imaging
# prompts say a physical (clinical) examination and an endoscopy are not
# imaging, with a worked example (12: palpation lines and a colonoscopy line
# give no item, a slash-dated CT header gives its "- " bullets); a slash date
# ("21/11/2031") marks an imaging block (``has_imaging_block``) and a dated
# Context line of an imaging part. The verifier (13) reads slash dates, drops
# an imaging item of no imaging examination (``not_imaging_examination``) and
# anchors a bullet under a dated modality header. The oncology and general
# requests are unchanged byte for byte.
# v20 (#1137, the p95 cost of v19: about 30k prompt tokens per card): the
# imaging request of an oncology page read the WHOLE page, and its line count
# (prose included) split a visit page into up to 6 parts, each re-sending the
# imaging prompt while most parts held no imaging line. It now reads only the
# page's imaging blocks (``imaging_crop``: from the modality/date header line,
# with a short date line above it, down to the next header or the next
# blank-line-separated section that opens with a non-imaging heading or label;
# stray lines naming a modality kept too) with the page heading and the
# heading above each block as "Context:". A crop that saves less than
# ``IMAGING_CROP_MAX_RATIO`` keeps the whole page (``whole_page``), and a page
# where no block is found keeps it too (``fallback``, counted). Every item is
# still verified against the FULL page. All system prompts are unchanged byte
# for byte; an imaging document is unchanged.
# v21 (the v20 gate failed: a crop answered no JSON and left a whole document
# unassessed; another crop found 0 items where the whole page gave 7): a
# cropped request that is not assessed, or that returns nothing while sending
# clearly less than the page, is asked ONCE more with the whole page (the v19
# request), whose answer replaces the crop's (``crop_fallback_reason``;
# diagnostics ``fallback_reason``, ``crop_seconds``; summary
# ``request_modes["refetch:<reason>"]``).
# v21 is OFF by default (infra review of #1198): with AUTO_EXTRACT_PATIENTS a
# deployed extractor writes, so the deployed request stays v19 (no crop,
# byte-identical to the request before #1192) until the dry scorecard gate
# passes; the scorecard asks for v21 per job (``imaging_crop: "on"``) and the
# maintainer then sets the runtime env ``LLM_CLINICAL_IMAGING_CROP=true``
# (read once at import, so a container restart applies it; only the exact
# value ``true`` turns it on). ``EXTRACTOR_VERSION`` follows the env, so every
# stored row names the request that produced it.
# v22 / v23 (#1473): a visit transcript (category transcript) is read with its
# own request ("transcript" profile): turn lines "[hh:mm:ss] Speaker N: words"
# (``verifier_exercise.model_text``), split by whole turns with the previous
# turns as Context (``TRANSCRIPT_DENSITY``), worked examples of invented Slovak
# dialogue, evidence of one verbatim passage or up to four verbatim pieces
# joined by " ... ", a relative time said as words in ``when_as_spoken`` and
# never a computed day. Every other request is unchanged byte for byte; v22 is
# v19 plus the transcript request, v23 is v21 plus the transcript request.
CLINICAL_V19 = "llm-clinical-v19"
CLINICAL_V21 = "llm-clinical-v21"
CLINICAL_V22 = "llm-clinical-v22"
CLINICAL_V23 = "llm-clinical-v23"
# v24 / v25 (#1447): the oncology and general requests ask a biomarker's
# "specimen_as_printed" and "method_evidence" (the printed line naming its
# method / specimen, e.g. the method
# heading above a result table) and say that a table row is quoted whole, a
# variant is one printed form and a result is copied with its inflection;
# worked example 6 is an NGS result table. v24 is v22 with that change, v25 is
# v23 with it; the imaging, examination and transcript requests are unchanged.
CLINICAL_V24 = "llm-clinical-v24"
CLINICAL_V25 = "llm-clinical-v25"
# v26 / v27 (#1447 follow-up, production dry preview 2026-12-18): the result
# rule says "result_as_printed" holds only words inside the item's evidence (a
# tier or classification printed on another line stays out). v26 is v24 with
# that sentence, v27 is v25 with it; only the oncology and general requests.
# They also ask the "specimen" / "method" codes (the model reads the printed
# words into a code; no word lists in code, maintainer direction 2026-12-18).
CLINICAL_V26 = "llm-clinical-v26"
CLINICAL_V27 = "llm-clinical-v27"
# v28 / v29 (production dry preview of a CT report, 2026-12-18): the
# examination request says a request / referral date above the heading is
# never the examination date, and the date of the result block that follows
# (a "Nález <date> <time>" line, also several lines below the heading) is;
# worked example 3. v28 is v26 with that request, v29 is v27 with it; every
# other request is unchanged.
CLINICAL_V28 = "llm-clinical-v28"
CLINICAL_V29 = "llm-clinical-v29"
IMAGING_CROP_DEFAULT = os.environ.get("LLM_CLINICAL_IMAGING_CROP", "").strip().lower() == "true"


def extractor_version(imaging_crop: bool) -> str:
    """The version of the request with or without the v21 imaging crop (both
    with the v22 transcript request, #1473, and the v24 biomarker rules, #1447)."""
    return CLINICAL_V29 if imaging_crop else CLINICAL_V28


EXTRACTOR_VERSION = extractor_version(IMAGING_CROP_DEFAULT)
EXTRACTOR_FAMILY = LLM_CLINICAL_FAMILY  # prefix of every version: re-extraction scope
METHOD = "stored_sidecar_text"

# the examination an imaging item belongs to (#1104): its name and date as
# printed in the block heading (``date_evidence`` = the line printing the date)
# and whether this page reports it, quotes it or restates it as history
EXAM_FIELDS = ("exam_as_printed", "exam_date_as_printed", "date_evidence", "context")
EXAM_KINDS = ("lesions", "findings", "conclusions")
CONTEXTS = ("this_examination", "quoted_examination", "history")
# the examination a radiology report reports (#1104 v15, imaging_report profile)
EXAMINATION_FIELDS = ("exam_as_printed", "exam_date_as_printed", "date_evidence")

# answer key -> printed fields (each item also has "evidence")
KINDS: dict[str, tuple[str, ...]] = {
    "diagnoses": (
        "text_as_printed", "code_as_printed", "date_as_printed", "role", "site_as_printed",
        "stage_as_printed",
    ),
    "biomarkers": (
        "marker_as_printed", "variant_as_printed", "result_as_printed", "method_as_printed",
        "date_as_printed",
    ),
    "treatment_courses": (
        "regimen_as_printed", "line_as_printed", "intent_as_printed", "start_date_as_printed",
        "end_date_as_printed",
    ),
    "cycles": (
        "regimen_as_printed", "cycle_as_printed", "date_as_printed", "status",
        "reason_as_printed",
    ),
    "medications": (
        "drug_as_printed", "dose_as_printed", "unit_as_printed", "route_as_printed",
        "start_date_as_printed", "end_date_as_printed", "status", "cycle_as_printed",
    ),
    "procedures": ("type", "description_as_printed", "date_as_printed", "end_date_as_printed"),
    "lesions": (
        "lesion_as_printed", "size_as_printed", "unit_as_printed", "date_as_printed",
        "description_as_printed", "previous_size_as_printed", "compared_to",
        "organ_as_printed", "side_as_printed", "segment_as_printed", *EXAM_FIELDS,
    ),
    "planned": ("what", "description_as_printed", "date_as_printed"),
    # imaging report kinds without a size (#1095), oncology profile
    "findings": (
        "site_as_printed", "finding_as_printed", "presence", "date_as_printed", *EXAM_FIELDS,
    ),
    "conclusions": ("text_as_printed", "response_as_printed", "date_as_printed", *EXAM_FIELDS),
    # general-health kinds (#815), asked only in the "general" profile
    "vaccinations": ("vaccine_as_printed", "dose_as_printed", "date_as_printed"),
    "allergies": (
        "text_as_printed", "substance_as_printed", "reaction_as_printed", "date_as_printed",
    ),
    "screenings": ("test_as_printed", "result_as_printed", "date_as_printed"),
    # the examination a radiology report reports (#1104 v15), imaging_report profile
    "examinations": EXAMINATION_FIELDS,
}  # fmt: skip

# Request profiles (#815, #1104 v14). The general profile drops the
# chemotherapy-only kinds and asks for the general-health ones instead. The
# imaging kinds (lesions, findings, conclusions and their examination) are a
# profile of their own since v14: one request holding everything overflowed
# the 32k context on dense pages. All three requests are locked by SHA-256
# tests (general: unchanged since v11).
ONCOLOGY = "oncology"
GENERAL = "general"
IMAGING = "imaging"
IMAGING_REPORT = "imaging_report"
# the report's own examination, asked once per imaging document on the head of
# its first page (#1104 v16): a request, never a document profile
EXAMINATION = "examination"
# a visit transcript (speech to text, #1473): its own request on turn lines
TRANSCRIPT = "transcript"
PROFILE_KINDS: dict[str, tuple[str, ...]] = {
    ONCOLOGY: (
        "diagnoses", "biomarkers", "treatment_courses", "cycles", "medications", "procedures",
        "planned",
    ),
    GENERAL: (
        "diagnoses", "allergies", "biomarkers", "medications", "procedures", "vaccinations",
        "screenings", "planned",
    ),
    IMAGING: ("lesions", "findings", "conclusions"),
    # an imaging document's page request (#1104 v16): the imaging kinds; the
    # report's own examination is the separate "examination" request
    IMAGING_REPORT: ("lesions", "findings", "conclusions"),
    EXAMINATION: ("examinations",),
    # what a visit transcript can say and the verifier can check (#1473): no
    # imaging lesions (a size heard in a conversation has no examination line)
    TRANSCRIPT: (
        "diagnoses", "biomarkers", "treatment_courses", "cycles", "medications", "procedures",
        "planned",
    ),
}  # fmt: skip
# fields only one request asks for (#1473): a transcript says a time relatively
# ("o dva týždne"); it is copied as said and never turned into a day
PROFILE_EXTRA_FIELDS: dict[str, dict[str, tuple[str, ...]]] = {
    # #1447: the specimen a biomarker was measured on, and the printed line
    # naming its method / specimen when it stands apart from the result (a
    # method heading above a result table)
    ONCOLOGY: {"biomarkers": ("specimen_as_printed", "specimen", "method", "method_evidence")},
    GENERAL: {"biomarkers": ("specimen_as_printed", "specimen", "method", "method_evidence")},
    TRANSCRIPT: {"cycles": ("when_as_spoken",), "planned": ("when_as_spoken",)},
}
# what the examination request reads (#1104 v17): a whole page (front matter
# dropped), cut at a line boundary after this many characters; at most this
# many pages are tried until one yields the report's verified examination
HEAD_MAX_CHARS = 8000
EXAM_PAGES_TRIED = 2
# every kind an oncology-patient document can yield (oncology + imaging pages)
ONCOLOGY_DOCUMENT_KINDS = PROFILE_KINDS[ONCOLOGY] + PROFILE_KINDS[IMAGING]
# document categories that use the general profile also for an oncology patient
GENERAL_CATEGORIES = frozenset({"vaccination", "preventive", "dental"})
# documents that ARE imaging reports: every page is read with the imaging_report profile
IMAGING_CATEGORIES = frozenset({"imaging"})
# Findings of one page beyond this are not stored: counted as dropped
# ("findings:over_page_cap"), never silently. A dense CT page lists about a
# dozen organs; more items mean the model restates normal organs.
MAX_FINDINGS_PER_PAGE = 20
# A page split into parts keeps MAX_FINDINGS_PER_PAGE per part, up to this
# bound per page (#1104 v16: a fixed page cap dropped real findings of a long,
# split page; the bound still stops a model restating every organ)
MAX_FINDINGS_PER_SPLIT_PAGE = 80
# The imaging requests (#1104 v15) split a long page BY LINES (an imaging
# finding holds no digit, so the lab's segment count cannot see it): a page
# with more than ``proactive_over`` item lines goes as parts right away, and a
# truncated answer is retried as parts of at most ``per_chunk`` item lines
# (one level, at most ``max_chunks`` parts; worst case 1 + max_chunks calls of
# one timeout each). About a dozen items per part fit the answer budget.
IMAGING_DENSITY = xcall.DensitySplit(per_chunk=10, proactive_over=30, max_chunks=6, by_lines=True)
IMAGING_PROFILES = frozenset({"imaging", "imaging_report"})
# the document category of a visit transcript (``curated.transcript.CATEGORY``)
TRANSCRIPT_CATEGORIES = frozenset({"transcript"})
# A transcript is read in parts of whole turns (#1473, as the exercise
# extractor, #1353): one model line per turn, each later part with the
# previous turns as Context (a drug is often named in one turn and dosed in
# the next ones).
TRANSCRIPT_DENSITY = xcall.DensitySplit(
    per_chunk=40, proactive_over=60, max_chunks=8, by_lines=True, tail_context=4
)


def fields_of(kind: str, profile: str | None = None) -> tuple[str, ...]:
    """The fields of one kind in one request (``KINDS`` plus the request's
    own, ``PROFILE_EXTRA_FIELDS``)."""
    return KINDS[kind] + PROFILE_EXTRA_FIELDS.get(profile or "", {}).get(kind, ())


# ── raw genotype data: never sent to the model (#815 infra review, P0) ──
# The rule lives in ``curated.llm_input`` (the one chokepoint every LLM path
# loads document text through); re-exported here for existing callers.


def profile_for(patient_type: str | None, category: str | None) -> str:
    """The request profile of one document: ``general`` for a general-health
    patient or a vaccination / preventive / dental document,
    ``imaging_report`` for an imaging report (#1104 v15), else oncology
    (``page_profiles`` adds the imaging request to an oncology page that
    carries an imaging block). A visit transcript is ``transcript`` for any
    patient type (#1473)."""
    if (category or "") in TRANSCRIPT_CATEGORIES:
        return TRANSCRIPT
    if (patient_type or ONCOLOGY) == GENERAL or (category or "") in GENERAL_CATEGORIES:
        return GENERAL
    if (category or "") in IMAGING_CATEGORIES:
        return IMAGING_REPORT
    return ONCOLOGY


_DATE_TOKEN = re.compile(
    r"\d{1,2}\.\s?\d{1,2}\.\s?\d{2,4}|(?<![\d/])\d{1,2}/\d{1,2}/(?:\d{4}|\d{2})(?![\d/])"
    r"|\d{1,2}\s?/\s?(?:19|20)\d{2}"
)


def has_imaging_block(text: str) -> bool:
    """A page line names an imaging modality (``imaging_exam.modality_of``,
    a word list) next to a date or as a heading ending in ":" — generic, no
    layout rule. Such a page of an oncology document also gets the imaging
    request (a visit report quoting a CT block)."""
    from oncofiles.curated import imaging_exam

    for line in (text or "").splitlines():
        line = line.strip()
        if (
            line
            and imaging_exam.modality_of(line)
            and (_DATE_TOKEN.search(line) or line.endswith(":"))
        ):
            return True
    return False


# The imaging request of an oncology page reads only the page's imaging
# blocks (#1137 v20). A crop that would still send this share of the page's
# characters or more is not worth changing what the model reads: whole page.
IMAGING_CROP_MAX_RATIO = 0.8
IMAGING_CROP_CONTEXT_MAX = 8  # Context lines of a crop (page heading + block headings)
_ABOVE_LOOK = 3  # non-empty lines looked at above a header for its date line (v18 shape)
_ABOVE_DATE_MAX = 60  # a longer line is text, not a block's date line
_ABOVE_SEPARATOR_MAX = 15  # a short line that may stand between the date line and the header
_PAGE_HEADING_MAX = 120
# a labelled line opening a section ("Terapia: ...", "Odporúčanie: ..."): a
# short label of letters before the first colon (never a time's colon)
_SECTION_LABEL = re.compile(r"^[^\W\d_][^:\n]{0,39}:(?!\d)")
IMAGING_REQUEST_MODES = ("blocks", "whole_page", "fallback")


@dataclass(frozen=True)
class ImagingCrop:
    """What the imaging request of an oncology page reads (#1137)."""

    mode: str  # blocks | whole_page | fallback
    text: str  # the page (whole_page / fallback) or its imaging blocks in page order
    context: tuple[str, ...] | None  # Context lines of a crop; None = the whole page
    blocks: int
    chars_sent: int
    page_chars: int


# v21: when a cropped imaging request is asked again with the whole page
CROP_REFETCH_REASONS = ("crop_not_assessed", "crop_empty")


def crop_fallback_reason(crop: ImagingCrop | None, pr) -> str | None:
    """Why a cropped imaging request is repeated with the whole page, or None.

    Only a real crop (``blocks``) is repeated: ``crop_not_assessed`` when its
    answer was not assessed (no JSON, truncated, any error), ``crop_empty`` when
    it was assessed, returned no candidate and sent less than
    ``IMAGING_CROP_MAX_RATIO`` of the page (the crop may have cut the items
    away). At most one repeat per request; counts only."""
    if crop is None or crop.mode != "blocks":
        return None
    if not pr.assessed:
        return "crop_not_assessed"
    if not pr.candidates and crop.chars_sent < IMAGING_CROP_MAX_RATIO * crop.page_chars:
        return "crop_empty"
    return None


def _is_block_header(line: str) -> bool:
    """The ``has_imaging_block`` line: a modality next to a date, or a
    modality heading ending in ":"."""
    from oncofiles.curated import imaging_exam

    s = line.strip()
    return bool(s and imaging_exam.modality_of(s) and (_DATE_TOKEN.search(s) or s.endswith(":")))


def _date_line_above(lines: list[str], i: int) -> int | None:
    """The short date line ABOVE a modality line (the v18 printout shape,
    ``verifier_clinical.date_above``): within ``_ABOVE_LOOK`` non-empty lines,
    only short separator-like lines between; its index, else None."""
    seen = 0
    for j in range(i - 1, -1, -1):
        above = lines[j].strip()
        if not above:
            continue
        seen += 1
        if seen > _ABOVE_LOOK:
            return None
        if len(above) <= _ABOVE_DATE_MAX and _DATE_TOKEN.search(above):
            return j
        if len(above) > _ABOVE_SEPARATOR_MAX:
            return None
    return None


def _opens_other_section(line: str) -> bool:
    """A line that opens a non-imaging section: a heading (``#``, a trailing
    ":", capitals) or a short labelled line, naming no modality. Generic."""
    from oncofiles.curated import imaging_exam

    s = line.strip()
    if not s or imaging_exam.modality_of(s):
        return False
    return xcall._is_heading(s) or bool(_SECTION_LABEL.match(s))


# Conclusion labels (vocabulary data, folded: lower case, no diacritics, no
# spaces, so "Z á v e r :" and "Závěr" are "zaver"). A radiologist's conclusion
# often stands after a blank line under such a bare label; directly after a
# block (only blank lines between) it stays in that block (#1137 v20).
CONCLUSION_LABELS = frozenset({"zaver", "zhrnutie", "conclusion", "impression"})
_CONCLUSION_LABEL_MAX = 40  # a longer label is text, not a label


def _is_conclusion_label(line: str) -> bool:
    """A line whose label (the text before its first colon, or the whole line
    without one) folds to a ``CONCLUSION_LABELS`` word; text may follow the
    colon. Spaced-out letters ("Z á v e r") fold to the word."""
    from oncofiles.curated import imaging_exam

    label = line.strip().split(":", 1)[0]
    if not label or len(label) > _CONCLUSION_LABEL_MAX:
        return False
    return imaging_exam.fold(label).replace(" ", "") in CONCLUSION_LABELS


def imaging_crop(text: str) -> ImagingCrop:
    """The imaging block(s) of an oncology page (#1137 v20), generic shapes only.

    A block starts at a header line (``has_imaging_block``: a modality next to
    a date or a modality heading ending in ":"; or a modality line under a
    short date line, the v18 printout shape, whose date line opens the block)
    and runs down to the next header or to a blank line followed by a line
    that opens another section (``_opens_other_section``), except a
    conclusion label (``CONCLUSION_LABELS``: "Záver:", "Z á v e r", ...),
    which with its lines stays in the block it follows. A "- " bullet list
    under its dated header (#1158) is part of that header's block. Every other
    line naming a modality is kept on its own (an imaging sentence outside a
    detected block is never lost). Context: the page's first line and the
    heading line right above each block, when not sent already.

    ``blocks`` when the crop saves enough, ``whole_page`` when it would still
    send ``IMAGING_CROP_MAX_RATIO`` of the page or more, ``fallback`` when no
    block is found (the page is sent whole, as before v20)."""
    from oncofiles.curated import imaging_exam

    page = text or ""
    lines = page.split("\n")
    n = len(lines)
    page_chars = len(page)

    def whole(mode: str, blocks: int = 0) -> ImagingCrop:
        return ImagingCrop(mode, page, None, blocks, page_chars, page_chars)

    headers = {i for i, line in enumerate(lines) if _is_block_header(line)}
    for i, line in enumerate(lines):
        if (
            i not in headers
            and imaging_exam.modality_of(line.strip())
            and _date_line_above(lines, i) is not None
        ):
            headers.add(i)
    if not headers:
        return whole("fallback")
    keep = [False] * n
    blocks = 0
    starts: list[int] = []
    for h in sorted(headers):
        if keep[h]:
            continue  # inside the block of a header above it
        blocks += 1
        # a header printing its own date never takes a date line above (as
        # ``verifier_clinical.date_above``: that is the heading's own case)
        above = None if _DATE_TOKEN.search(lines[h]) else _date_line_above(lines, h)
        start = above if above is not None and not keep[above] else h
        j = h + 1
        while j < n:
            if not lines[j].strip():
                k = j
                while k < n and not lines[k].strip():
                    k += 1
                if k >= n or k in headers:
                    break
                if _opens_other_section(lines[k]) and not _is_conclusion_label(lines[k]):
                    break
                j = k
                continue
            if j in headers:
                break  # the next block starts here
            j += 1
        for x in range(start, j):
            keep[x] = True
        starts.append(start)
    for i, line in enumerate(lines):
        if not keep[i] and line.strip() and imaging_exam.modality_of(line.strip()):
            keep[i] = True  # a stray imaging line outside every block
    if all(keep[i] for i, line in enumerate(lines) if line.strip()):
        return whole("whole_page", blocks)
    context: list[str] = []
    first = next((i for i, line in enumerate(lines) if line.strip()), None)
    if first is not None and not keep[first] and len(lines[first].strip()) <= _PAGE_HEADING_MAX:
        context.append(lines[first].strip())
    for start in starts:
        j = start - 1
        while j >= 0 and not lines[j].strip():
            j -= 1
        if j >= 0 and not keep[j] and xcall._is_heading(lines[j]):
            context.append(lines[j].strip())
    context = list(dict.fromkeys(context))[:IMAGING_CROP_CONTEXT_MAX]
    pieces: list[str] = []
    for i, line in enumerate(lines):
        if keep[i]:
            if pieces and not keep[i - 1] and pieces[-1] != "":
                pieces.append("")  # a gap of the page: the blocks stay apart
            pieces.append(line)
    crop = "\n".join(pieces).strip("\n")
    sent = len(crop) + sum(len(c) + 1 for c in context)
    if sent >= IMAGING_CROP_MAX_RATIO * page_chars:
        return whole("whole_page", blocks)
    return ImagingCrop("blocks", crop, tuple(context), blocks, sent, page_chars)


def page_profiles(profile: str, text: str) -> tuple[str, ...]:
    """The requests one page is read with (#1104): a general or imaging
    document keeps its one profile; an oncology page gets the oncology
    request and, when it carries an imaging block, the imaging request too.
    The two requests ask for disjoint kinds, so their items never share a
    union key twice."""
    if profile == ONCOLOGY and has_imaging_block(text):
        return (ONCOLOGY, IMAGING)
    return (profile,)


def document_kinds(profile: str) -> tuple[str, ...]:
    """The kinds an extraction with this document profile may report."""
    if profile == IMAGING_REPORT:  # the page request + the examination request (v16)
        return PROFILE_KINDS[EXAMINATION] + PROFILE_KINDS[IMAGING_REPORT]
    return ONCOLOGY_DOCUMENT_KINDS if profile == ONCOLOGY else PROFILE_KINDS[profile]


_FRONT_MATTER = re.compile(r"\A\s*---[ \t]*\n.*?\n---[ \t]*(?:\n|\Z)", re.S)


def head_of(text: str) -> str:
    """What the examination request reads of a page (#1104 v17): the page
    verbatim without a leading front-matter block, cut at the last line
    boundary within ``HEAD_MAX_CHARS`` (a header block of institution and
    patient lines may fill the first dozens of lines)."""
    body = _FRONT_MATTER.sub("", text or "", count=1).strip("\n")
    if len(body) <= HEAD_MAX_CHARS:
        return body
    cut = body.rfind("\n", 0, HEAD_MAX_CHARS)
    return body[: cut if cut > 0 else HEAD_MAX_CHARS]


def exam_page_diag(number: int, items: list[dict], *, ok: bool = False) -> dict:
    """One examination request's page in the preview diagnostics (codes and
    counts only): how many items it answered, why the first holds no
    verified examination (``exam_request_code``) and, when the verifier tried
    to date it from the report's header or report date, why that took
    nothing (``report_date_rescue``)."""
    reason = "ok" if ok else exam_request_code(items)
    out: dict = {"page": number, "answered": len(items), "reason": reason}
    if items:
        why = (items[0].get("derived") or {}).get("report_date_rescue")
        if why:
            out["report_date_rescue"] = why
    return out


def exam_request_code(items: list[dict]) -> str:
    """Why an examination request's verified items hold no examination of
    the report (#1104 v17 preview diagnostics; codes only)."""
    if not items:
        return "none_returned"
    first = items[0]
    if first["reasons"]:
        return f"unverified:{first['reasons'][0]}"
    if not (first.get("derived") or {}).get("examination"):
        return "no_identity"
    return f"context:{(first.get('derived') or {}).get('context')}"


ENUMS: dict[tuple[str, str], tuple[str, ...]] = {
    ("diagnoses", "role"): ("primary", "metastasis", "other"),
    ("cycles", "status"): ("administered", "postponed"),
    ("medications", "status"): ("administered", "prescribed", "mentioned"),
    ("procedures", "type"): ("surgery", "biopsy", "imaging", "radiotherapy", "endoscopy", "other"),
    ("planned", "what"): ("cycle", "imaging", "visit", "other"),
    ("findings", "presence"): ("present", "absent"),
    **{(kind, "context"): CONTEXTS for kind in EXAM_KINDS},
    # #1447 v26: the model reads the printed specimen / method into a code
    ("biomarkers", "specimen"): verifier_clinical.SPECIMENS,
    ("biomarkers", "method"): verifier_clinical.METHODS,
}
# an unknown enum value becomes this (None: left empty)
ENUM_FALLBACK = {("procedures", "type"): "other", ("planned", "what"): "other"}


def _required(kind: str, item: dict) -> bool:
    """The one value without which an item says nothing (else it is dropped)."""
    g = item.get
    return {
        "diagnoses": bool(g("text_as_printed")),
        "biomarkers": bool(g("marker_as_printed"))
        and bool(g("result_as_printed") or g("variant_as_printed")),
        "treatment_courses": bool(g("regimen_as_printed")),
        "cycles": bool(g("cycle_as_printed") or g("date_as_printed")),
        "medications": bool(g("drug_as_printed")),
        "procedures": bool(g("description_as_printed")),
        "examinations": bool(g("exam_as_printed")),
        "lesions": bool(g("lesion_as_printed")) and bool(g("size_as_printed")),
        # a transcript's planned item may hold only a relative time (#1473)
        "planned": bool(g("description_as_printed"))
        and bool(g("date_as_printed") or g("when_as_spoken")),
        "vaccinations": bool(g("vaccine_as_printed")),
        "allergies": bool(g("substance_as_printed")),
        "screenings": bool(g("test_as_printed")),
        "findings": bool(g("finding_as_printed")),
        "conclusions": bool(g("text_as_printed")),
    }[kind]


def _field_schema(kind: str, field: str) -> dict:
    values = ENUMS.get((kind, field))
    if values:
        return {"type": ["string", "null"], "enum": [*values, None]}
    return {"type": ["string", "null"]}


def _schema(kinds: tuple[str, ...], profile: str | None = None) -> dict:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(kinds),
        "properties": {
            kind: {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [*fields_of(kind, profile), "evidence"],
                    "properties": {
                        **{f: _field_schema(kind, f) for f in fields_of(kind, profile)},
                        "evidence": {"type": "string"},
                    },
                },
            }
            for kind in kinds
        },
    }


def _response_format(kinds: tuple[str, ...], profile: str | None = None) -> dict:
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "page_clinical_facts", "strict": True, "schema": _schema(kinds, profile),
        },
    }  # fmt: skip


SCHEMA = _schema(PROFILE_KINDS[ONCOLOGY], ONCOLOGY)
RESPONSE_FORMAT = _response_format(PROFILE_KINDS[ONCOLOGY], ONCOLOGY)
RESPONSE_FORMATS = {p: _response_format(kinds, p) for p, kinds in PROFILE_KINDS.items()}


def _item(kind: str, **values) -> dict:
    """A worked-example item of a printed document (the oncology and general
    requests add the same fields, ``PROFILE_EXTRA_FIELDS``)."""
    return {**dict.fromkeys(fields_of(kind, ONCOLOGY)), **values}


_EXAMPLE_KINDS = (*ONCOLOGY_DOCUMENT_KINDS, "examinations")


def _answer(**lists) -> dict:
    """Every item an oncology-patient example page teaches, oncology and
    imaging kinds and a report's own examination (each profile's prompt
    shows only its own, ``_for``)."""
    return {kind: lists.get(kind, []) for kind in _EXAMPLE_KINDS}


def _general_answer(**lists) -> dict:
    return {kind: lists.get(kind, []) for kind in PROFILE_KINDS[GENERAL]}


# Worked examples. Invented data only (public repo rule): no real patient,
# report, value or date — years 2027 and later.
_EX1 = "\n".join([
    "Ambulantná správa, onkológia",
    "Dg.: C18.7 Zhubný nádor sigmoidea, pT3 pN1 M1, štádium IV, dg. 03/2027",
    "Metastázy v pečeni (S7, S8).",
    "Molekulová genetika: KRAS mutácia c.35G>A (p.G12D), NRAS wild-type, MSI: MSS (PCR).",
    "Liečba: 1. línia paliatívna chemoterapia mFOLFOX6 od 2.4.2027.",
    "CT 10.6.2027: v S7 ložisko 31 mm.",
    "Dnes podaný 5. cyklus: Oxaliplatina 85 mg/m2 i.v., 5-FU 2400 mg/m2 i.v. 46 h.",
    "Ďalší cyklus plánovaný 28.6.2027, kontrolné CT 20.7.2027.",
])  # fmt: skip
_EX1_LINES = _EX1.splitlines()
_EX2 = "\n".join([
    "CT hrudníka, brucha a panvy zo dňa 12.7.2027",
    "Pečeň: v S7 hypodenzné ložisko 23 x 18 mm (pri CT 3.4.2027 27 x 20 mm), v S8 ložisko 9 mm.",
    "Záver: parciálna regresia metastáz v pečeni.",
    "Kontrola na onkológii 2.8.2027.",
])  # fmt: skip
_EX2_LINES = _EX2.splitlines()
_EX3 = "\n".join([
    "Prepúšťacia správa",
    "Dg.: C20 Adenokarcinóm rekta, ypT2 N0 (0/14) M0",
    "Neoadjuvantná rádioterapia 50,4 Gy/28 fr. 10.6.2027 - 19.7.2027, súbežne Kapecitabín "
    "825 mg/m2 p.o. 2x denne.",
    "Operácia 5.9.2027: nízka predná resekcia rekta (LAR).",
    "Histológia: adenokarcinóm G2, MMR: pMMR (IHC), HER2 negatívny.",
])  # fmt: skip
_EX3_LINES = _EX3.splitlines()
_EX4 = "\n".join([
    "Cyklus 7 FOLFIRI odložený pre neutropéniu, nový termín 18.10.2027.",
    "Rp.: Dexametazón 8 mg tbl. p.o. 1-0-0, 3 dni po chemoterapii.",
])  # fmt: skip
_EX4_LINES = _EX4.splitlines()
_EX5 = "\n".join([
    "Imunohistochémia zo dňa 4.2.2028:",
    "HER2 negatívny.",
    "CT 14.3.2028: pľúca bez ložísk.",
    "Pacientka bez ťažkostí.",
    "Hmotnosť stabilná.",
    "Nadoblička vpravo: uzol 12 mm.",
])  # fmt: skip
_EX5_LINES = _EX5.splitlines()
_EX6 = "Pacientka bez ťažkostí, kontrola o 3 mesiace."
# #1447: a result table under its method heading: each row is one result,
# quoted whole; the method comes from the heading line (method_evidence)
_EX13 = "\n".join([
    "Molekulovo-genetické vyšetrenie nádorového tkaniva",
    "Metóda: NGS panel, materiál: nádorové tkanivo (FFPE)",
    "| Gén | Variant | Proteín | VAF | Hodnotenie |",
    "|---|---|---|---|---|",
    "| KRAS | c.34G>A | p.G12S | 31 % | patogénny variant |",
    "| BRAF | - | - | - | variant nezistený |",
])  # fmt: skip
_EX13_LINES = _EX13.splitlines()
# #1104: a visit report quoting a CT block: the heading names the examination
# and its date, the findings stand lines below it (context quoted_examination)
_EX7 = "\n".join([
    "Ambulantná kontrola 3.2.2031, onkológia",
    "CT reštaging 9.1.2031:",
    "Pľúca bez ložísk.",
    "Slezina bez zmeny.",
    "Hepar: v S6 uzol 2,4 x 1,9 cm (predtým 2,8 x 2,2 cm).",
    "Záver: regresia ložiska v pečeni.",
    "Pokračovať v liečbe.",
])  # fmt: skip
_EX7_LINES = _EX7.splitlines()
# #1095: organ at the start of the sentence, segment later; "13mm/p.8mm" = the
# previous size of the same lesion; size-less findings; the conclusion
_EX8 = "\n".join([
    "Popis (porovnanie s predchádzajúcim vyšetrením):",
    "V pľúcach vpravo je v S8 uzlík 13mm/p.8mm, ostatné uzlíky bez zmeny.",
    "Hepar zväčšený, kraniokaudálne do 19cm, v S4 hypodenzné ložisko 22 x 17 mm "
    "(pri CT 9.12.2030 26 x 20 mm).",
    "Slezina bez zmeny. Ascites sa nezobrazuje. Implantačné metastázy sa nezobrazujú.",
    "Pribudla osteolytická metastáza v tele L2 stavca.",
    "ZÁVER: Progresia uzlíka v pľúcach vpravo, regresia ložiska v pečeni, nová metastáza "
    "L2 - progresia ochorenia (PD).",
])  # fmt: skip
_EX8_LINES = _EX8.splitlines()
# #1095 follow-up: organ descriptions are findings (never lesions), a non-tumour
# description is no metastasis, "np." marks an example, an absence is explicit
_EX9 = "\n".join([
    "Pečeň: viacero ložísk, niektoré sú stac. al. menšie, nové drobné lézie sa nedajú vylúčiť.",
    "Slezina - dve drobné hypodenzity, stac.",
    "Implant. mts v malej panve nepozorovať.",
    "Lymfatické uzliny nezväčšené, np. paraaortálne drobné.",
])  # fmt: skip
_EX9_LINES = _EX9.splitlines()
# #1104: a request (žiadanka) restates an earlier examination in its
# epicrisis: history, never a new result
_EX10 = "\n".join([
    "Žiadanka o vyšetrenie: CT hrudníka a brucha",
    "Epikríza: CT staging 2.12.2031 - pečeň bez ložísk, uzliny nezväčšené.",
    "Otázka: progresia?",
])  # fmt: skip
_EX10_LINES = _EX10.splitlines()
# #1104 v15: a radiology report names its examination in the header and prints
# the examination date on a line of its own; the findings below carry no heading
_EX11 = "\n".join([
    "MR pečene s k.l.",
    "Dátum vyšetrenia: 6.5.2032",
    "Popis (porovnanie s MR 2.2.2032):",
    "Pečeň: v S5 hypodenzné ložisko 18 x 14 mm (predtým 21 x 16 mm).",
    "Slezina bez zmeny. Ascites sa nezobrazuje.",
    "Záver: regresia ložiska v pečeni.",
])  # fmt: skip
_EX11_LINES = _EX11.splitlines()
# a requested CT: the request's date stands above the heading, the result's
# date on the finding line below it (production dry preview 2026-12-18)
_EX14 = "\n".join([
    "Požiadavka zo dňa 3.9.2033 09:40",
    "Ambulancia klinickej onkológie",
    "CT - CT brucha a panvy",
    "Klinické údaje: kontrola po liečbe",
    "Nález 24.9.2033 11:05",
    "CT BP, KL i.v.",
    "Pečeň bez ložísk.",
])  # fmt: skip
_EX14_LINES = _EX14.splitlines()
# #1158: a discharge report's physical examination (palpation lines) and an
# endoscopy are not imaging; a slash-dated CT header anchors its "- " bullets
_EX12 = "\n".join([
    "OBJEKTÍVNE VYŠETRENIE:",
    "Hrudník: dýchanie čisté.",
    "Abdomen: mäkké, prehmatné, slezina nehmatná.",
    "9/12/2032 kolonoskopia: sliznica hladká, bez polypov.",
    "14/10/2032 CT brucha a panvy",
    "- pečeň bez ložísk",
    "- obličky bez dilatácie",
])  # fmt: skip
_EX12_LINES = _EX12.splitlines()


def _exam(exam=None, day=None, line=None, context="this_examination") -> dict:
    """The examination fields of one imaging item (#1104)."""
    return {"exam_as_printed": exam, "exam_date_as_printed": day, "date_evidence": line,
            "context": context}  # fmt: skip


_EX1_CT = _exam("CT", "10.6.2027", _EX1_LINES[5], "quoted_examination")
_EX2_CT = _exam("CT hrudníka, brucha a panvy", "12.7.2027", _EX2_LINES[0])
_EX5_CT = _exam("CT", "14.3.2028", _EX5_LINES[2])
_EX7_CT = _exam("CT reštaging", "9.1.2031", _EX7_LINES[1], "quoted_examination")
_EX10_CT = _exam("CT staging", "2.12.2031", _EX10_LINES[1], "history")
_EX12_CT = _exam("CT brucha a panvy", "14/10/2032", _EX12_LINES[4], "quoted_examination")
_HERE = _exam()  # this page reports the examination; no dated heading printed


def _examination(exam, day, line, evidence) -> dict:
    """The examination a radiology report reports (#1104 v15)."""
    return _item("examinations", exam_as_printed=exam, exam_date_as_printed=day,
                 date_evidence=line, evidence=evidence)  # fmt: skip


EXAMPLES: list[tuple[str, dict]] = [
    (_EX1, _answer(
        diagnoses=[
            _item("diagnoses", text_as_printed="Zhubný nádor sigmoidea", code_as_printed="C18.7",
                  date_as_printed="03/2027", role="primary", site_as_printed="sigmoidea",
                  stage_as_printed="pT3 pN1 M1, štádium IV", evidence=_EX1_LINES[1]),
            _item("diagnoses", text_as_printed="Metastázy v pečeni (S7, S8)", role="metastasis",
                  site_as_printed="pečeni", evidence=_EX1_LINES[2]),
        ],
        biomarkers=[
            _item("biomarkers", marker_as_printed="KRAS", variant_as_printed="c.35G>A (p.G12D)",
                  result_as_printed="mutácia", evidence=_EX1_LINES[3]),
            _item("biomarkers", marker_as_printed="NRAS", result_as_printed="wild-type",
                  evidence=_EX1_LINES[3]),
            _item("biomarkers", marker_as_printed="MSI", result_as_printed="MSS",
                  method_as_printed="PCR", method="pcr", evidence=_EX1_LINES[3]),
        ],
        treatment_courses=[
            _item("treatment_courses", regimen_as_printed="mFOLFOX6", line_as_printed="1. línia",
                  intent_as_printed="paliatívna", start_date_as_printed="2.4.2027",
                  evidence=_EX1_LINES[4]),
        ],
        cycles=[
            _item("cycles", cycle_as_printed="5. cyklus", status="administered",
                  evidence=_EX1_LINES[6]),
        ],
        medications=[
            _item("medications", drug_as_printed="Oxaliplatina", dose_as_printed="85",
                  unit_as_printed="mg/m2", route_as_printed="i.v.", status="administered",
                  cycle_as_printed="5. cyklus", evidence=_EX1_LINES[6]),
            _item("medications", drug_as_printed="5-FU", dose_as_printed="2400",
                  unit_as_printed="mg/m2", route_as_printed="i.v.", status="administered",
                  cycle_as_printed="5. cyklus", evidence=_EX1_LINES[6]),
        ],
        procedures=[
            _item("procedures", type="imaging", description_as_printed="CT",
                  date_as_printed="10.6.2027", evidence=_EX1_LINES[5]),
        ],
        lesions=[
            _item("lesions", lesion_as_printed="S7", segment_as_printed="S7",
                  size_as_printed="31", unit_as_printed="mm",
                  date_as_printed="10.6.2027", description_as_printed="ložisko",
                  **_EX1_CT, evidence=_EX1_LINES[5]),
        ],
        planned=[
            _item("planned", what="cycle", description_as_printed="Ďalší cyklus plánovaný",
                  date_as_printed="28.6.2027", evidence=_EX1_LINES[7]),
            _item("planned", what="imaging", description_as_printed="kontrolné CT",
                  date_as_printed="20.7.2027", evidence=_EX1_LINES[7]),
        ],
    )),
    (_EX2, _answer(
        examinations=[
            _examination("CT hrudníka, brucha a panvy", "12.7.2027", _EX2_LINES[0], _EX2_LINES[0]),
        ],
        procedures=[
            _item("procedures", type="imaging",
                  description_as_printed="CT hrudníka, brucha a panvy",
                  date_as_printed="12.7.2027", evidence=_EX2_LINES[0]),
        ],
        lesions=[  # the size from the earlier CT is the previous size of the same lesion
            _item("lesions", lesion_as_printed="Pečeň S7", organ_as_printed="Pečeň",
                  segment_as_printed="S7", size_as_printed="23 x 18",
                  unit_as_printed="mm", description_as_printed="hypodenzné ložisko",
                  previous_size_as_printed="27 x 20", compared_to="CT 3.4.2027",
                  **_EX2_CT, evidence=_EX2_LINES[1]),
            _item("lesions", lesion_as_printed="Pečeň S8", organ_as_printed="Pečeň",
                  segment_as_printed="S8", size_as_printed="9",
                  unit_as_printed="mm", description_as_printed="ložisko",
                  **_EX2_CT, evidence=_EX2_LINES[1]),
        ],
        planned=[
            _item("planned", what="visit", description_as_printed="Kontrola na onkológii",
                  date_as_printed="2.8.2027", evidence=_EX2_LINES[3]),
        ],
        conclusions=[
            _item("conclusions", text_as_printed="parciálna regresia metastáz v pečeni",
                  response_as_printed="parciálna regresia", **_EX2_CT, evidence=_EX2_LINES[2]),
        ],
    )),
    (_EX3, _answer(
        diagnoses=[
            _item("diagnoses", text_as_printed="Adenokarcinóm rekta", code_as_printed="C20",
                  role="primary", site_as_printed="rekta", stage_as_printed="ypT2 N0 (0/14) M0",
                  evidence=_EX3_LINES[1]),
        ],
        biomarkers=[
            _item("biomarkers", marker_as_printed="MMR", result_as_printed="pMMR",
                  method_as_printed="IHC", method="ihc", evidence=_EX3_LINES[4]),
            _item("biomarkers", marker_as_printed="HER2", result_as_printed="negatívny",
                  evidence=_EX3_LINES[4]),
        ],
        medications=[
            _item("medications", drug_as_printed="Kapecitabín", dose_as_printed="825",
                  unit_as_printed="mg/m2", route_as_printed="p.o.", status="administered",
                  evidence=_EX3_LINES[2]),
        ],
        procedures=[
            _item("procedures", type="radiotherapy",
                  description_as_printed="Neoadjuvantná rádioterapia 50,4 Gy/28 fr.",
                  date_as_printed="10.6.2027", end_date_as_printed="19.7.2027",
                  evidence=_EX3_LINES[2]),
            _item("procedures", type="surgery",
                  description_as_printed="nízka predná resekcia rekta (LAR)",
                  date_as_printed="5.9.2027", evidence=_EX3_LINES[3]),
        ],
    )),
    (_EX4, _answer(
        treatment_courses=[
            _item("treatment_courses", regimen_as_printed="FOLFIRI", evidence=_EX4_LINES[0]),
        ],
        cycles=[
            _item("cycles", regimen_as_printed="FOLFIRI", cycle_as_printed="Cyklus 7",
                  date_as_printed="18.10.2027", status="postponed",
                  reason_as_printed="neutropéniu", evidence=_EX4_LINES[0]),
        ],
        medications=[
            _item("medications", drug_as_printed="Dexametazón", dose_as_printed="8",
                  unit_as_printed="mg", route_as_printed="p.o.", status="prescribed",
                  evidence=_EX4_LINES[1]),
        ],
    )),
    (_EX5, _answer(  # date on the line above → both lines; date 3 lines away → null
        biomarkers=[
            _item("biomarkers", marker_as_printed="HER2", result_as_printed="negatívny",
                  date_as_printed="4.2.2028", evidence="\n".join(_EX5_LINES[:2])),
        ],
        procedures=[
            _item("procedures", type="imaging", description_as_printed="CT",
                  date_as_printed="14.3.2028", evidence=_EX5_LINES[2]),
        ],
        lesions=[
            _item("lesions", lesion_as_printed="Nadoblička vpravo", organ_as_printed="Nadoblička",
                  side_as_printed="vpravo", size_as_printed="12",
                  unit_as_printed="mm", description_as_printed="uzol", **_HERE,
                  evidence=_EX5_LINES[5]),
        ],
        findings=[
            _item("findings", site_as_printed="pľúca", finding_as_printed="bez ložísk",
                  presence="absent", date_as_printed="14.3.2028", **_EX5_CT,
                  evidence=_EX5_LINES[2]),
        ],
    )),
    (_EX6, _answer()),
    (_EX7, _answer(  # a quoted CT block: heading = examination + date; label as printed, cm
        procedures=[
            _item("procedures", type="imaging", description_as_printed="CT reštaging",
                  date_as_printed="9.1.2031", evidence=_EX7_LINES[1]),
        ],
        lesions=[
            _item("lesions", lesion_as_printed="Hepar S6", organ_as_printed="Hepar",
                  segment_as_printed="S6", size_as_printed="2,4 x 1,9",
                  unit_as_printed="cm", description_as_printed="uzol",
                  previous_size_as_printed="2,8 x 2,2", **_EX7_CT, evidence=_EX7_LINES[4]),
        ],
        findings=[
            _item("findings", site_as_printed="Pľúca", finding_as_printed="bez ložísk",
                  presence="absent", **_EX7_CT, evidence=_EX7_LINES[2]),
            _item("findings", site_as_printed="Slezina", finding_as_printed="bez zmeny",
                  presence="present", **_EX7_CT, evidence=_EX7_LINES[3]),
        ],
        conclusions=[
            _item("conclusions", text_as_printed="regresia ložiska v pečeni",
                  response_as_printed="regresia", **_EX7_CT, evidence=_EX7_LINES[5]),
        ],
    )),
    (_EX8, _answer(  # organ + side + segment from one sentence; "p." = previous size
        lesions=[
            _item("lesions", lesion_as_printed="pľúcach vpravo S8", organ_as_printed="pľúcach",
                  side_as_printed="vpravo", segment_as_printed="S8", size_as_printed="13",
                  unit_as_printed="mm", description_as_printed="uzlík",
                  previous_size_as_printed="8", **_HERE, evidence=_EX8_LINES[1]),
            _item("lesions", lesion_as_printed="Hepar S4", organ_as_printed="Hepar",
                  segment_as_printed="S4", size_as_printed="22 x 17",
                  unit_as_printed="mm", description_as_printed="hypodenzné ložisko",
                  previous_size_as_printed="26 x 20", compared_to="CT 9.12.2030",
                  **_HERE, evidence=_EX8_LINES[2]),
        ],
        findings=[
            _item("findings", site_as_printed="pľúcach vpravo",
                  finding_as_printed="ostatné uzlíky bez zmeny", presence="present",
                  **_HERE, evidence=_EX8_LINES[1]),
            _item("findings", site_as_printed="Hepar",
                  finding_as_printed="zväčšený, kraniokaudálne do 19cm",
                  presence="present", **_HERE, evidence=_EX8_LINES[2]),
            _item("findings", site_as_printed="Slezina", finding_as_printed="bez zmeny",
                  presence="present",
                  **_HERE, evidence=_EX8_LINES[3]),
            _item("findings", finding_as_printed="Ascites sa nezobrazuje", presence="absent",
                  **_HERE, evidence=_EX8_LINES[3]),
            _item("findings", finding_as_printed="Implantačné metastázy sa nezobrazujú",
                  presence="absent",
                  **_HERE, evidence=_EX8_LINES[3]),
            _item("findings", site_as_printed="tele L2 stavca",
                  finding_as_printed="Pribudla osteolytická metastáza", presence="present",
                  **_HERE, evidence=_EX8_LINES[4]),
        ],
        conclusions=[
            _item("conclusions",
                  text_as_printed="Progresia uzlíka v pľúcach vpravo, regresia ložiska v "
                  "pečeni, nová metastáza L2 - progresia ochorenia (PD)",
                  response_as_printed="progresia ochorenia (PD)", **_HERE,
                  evidence=_EX8_LINES[5]),
        ],
    )),
    (_EX9, _answer(  # descriptions of an organ are findings; no metastasis unless printed
        findings=[
            _item("findings", site_as_printed="Pečeň",
                  finding_as_printed="niektoré sú stac. al. menšie", presence="present",
                  **_HERE, evidence=_EX9_LINES[0]),
            _item("findings", site_as_printed="Pečeň",
                  finding_as_printed="nové drobné lézie sa nedajú vylúčiť", presence="present",
                  **_HERE, evidence=_EX9_LINES[0]),
            _item("findings", site_as_printed="Slezina",
                  finding_as_printed="dve drobné hypodenzity, stac.", presence="present",
                  **_HERE, evidence=_EX9_LINES[1]),
            _item("findings", site_as_printed="v malej panve",
                  finding_as_printed="Implant. mts v malej panve nepozorovať",
                  presence="absent", **_HERE, evidence=_EX9_LINES[2]),
            _item("findings", site_as_printed="Lymfatické uzliny",
                  finding_as_printed="nezväčšené, np. paraaortálne drobné", presence="present",
                  **_HERE, evidence=_EX9_LINES[3]),
        ],
    )),
    (_EX10, _answer(  # a request's epicrisis restates an earlier examination: history
        findings=[
            _item("findings", site_as_printed="pečeň", finding_as_printed="bez ložísk",
                  presence="absent", **_EX10_CT, evidence=_EX10_LINES[1]),
            _item("findings", site_as_printed="uzliny", finding_as_printed="nezväčšené",
                  presence="present", **_EX10_CT, evidence=_EX10_LINES[1]),
        ],
    )),
    (_EX14, _answer(  # the examination's date is the finding line's, not the request's
        examinations=[
            _examination("CT - CT brucha a panvy", "24.9.2033", _EX14_LINES[4], _EX14_LINES[2]),
        ],
    )),
    (_EX11, _answer(  # a radiology report: its examination once, its items without exam fields
        examinations=[
            _examination("MR pečene s k.l.", "6.5.2032", _EX11_LINES[1], _EX11_LINES[0]),
        ],
        lesions=[
            _item("lesions", lesion_as_printed="Pečeň S5", organ_as_printed="Pečeň",
                  segment_as_printed="S5", size_as_printed="18 x 14", unit_as_printed="mm",
                  description_as_printed="hypodenzné ložisko", previous_size_as_printed="21 x 16",
                  **_HERE, evidence=_EX11_LINES[3]),
        ],
        findings=[
            _item("findings", site_as_printed="Slezina", finding_as_printed="bez zmeny",
                  presence="present", **_HERE, evidence=_EX11_LINES[4]),
            _item("findings", finding_as_printed="Ascites sa nezobrazuje", presence="absent",
                  **_HERE, evidence=_EX11_LINES[4]),
        ],
        conclusions=[
            _item("conclusions", text_as_printed="regresia ložiska v pečeni",
                  response_as_printed="regresia", **_HERE, evidence=_EX11_LINES[5]),
        ],
    )),
    (_EX12, _answer(  # physical examination and endoscopy: no imaging item (#1158)
        procedures=[
            _item("procedures", type="endoscopy", description_as_printed="kolonoskopia",
                  date_as_printed="9/12/2032", evidence=_EX12_LINES[3]),
            _item("procedures", type="imaging", description_as_printed="CT brucha a panvy",
                  date_as_printed="14/10/2032", evidence=_EX12_LINES[4]),
        ],
        findings=[
            _item("findings", site_as_printed="pečeň", finding_as_printed="bez ložísk",
                  presence="absent", **_EX12_CT, evidence=_EX12_LINES[5]),
            _item("findings", site_as_printed="obličky", finding_as_printed="bez dilatácie",
                  presence="absent", **_EX12_CT, evidence=_EX12_LINES[6]),
        ],
    )),
    (_EX13, _answer(
        biomarkers=[
            _item("biomarkers", marker_as_printed="KRAS", variant_as_printed="c.34G>A",
                  result_as_printed="patogénny variant", method_as_printed="NGS", method="ngs",
                  specimen_as_printed="nádorové tkanivo (FFPE)", specimen="tumour_tissue",
                  method_evidence=_EX13_LINES[1],
                  evidence=_EX13_LINES[4]),
            _item("biomarkers", marker_as_printed="BRAF", result_as_printed="variant nezistený",
                  method_as_printed="NGS", method="ngs",
                  specimen_as_printed="nádorové tkanivo (FFPE)", specimen="tumour_tissue",
                  method_evidence=_EX13_LINES[1], evidence=_EX13_LINES[5]),
        ],
    )),
]  # fmt: skip

# Worked examples of the general profile (#815). Invented data only, years
# 2027 and later; every item must verify as machine (tested).
_GEX1 = "\n".join([
    "Preventívna prehliadka 14.3.2028",
    "Dg.: I10 Esenciálna (primárna) hypertenzia, E78.0 Čistá hypercholesterolémia",
    "Alergia: penicilín (urtikária)",
    "Lieky: Amlodipín 5 mg p.o. 1-0-0",
    "Kolonoskopia 20.2.2028: bez patologického nálezu.",
    "Očkovanie proti tetanu (Boostrix) 14.3.2028.",
    "Ďalšia preventívna prehliadka 15.3.2030.",
])  # fmt: skip
_GEX1_LINES = _GEX1.splitlines()
_GEX2 = "\n".join([
    "Záznam o očkovaní",
    "Hexacima, 1. dávka, 12.4.2027",
    "Hexacima, 2. dávka, 14.6.2027",
    "Očkovanie proti chrípke (Vaxigrip Tetra) 5.10.2027",
    "Nasledujúce očkovanie (3. dávka) 10.12.2027.",
])  # fmt: skip
_GEX2_LINES = _GEX2.splitlines()
_GEX3 = "\n".join([
    "Výsledky genetického vyšetrenia (genotypizácia)",
    "CYP2C19 *1/*2 - intermediárny metabolizátor",
    "HFE c.845G>A (p.C282Y) heterozygot - prenášač",
    "Faktor V Leiden: negatívny",
])  # fmt: skip
_GEX3_LINES = _GEX3.splitlines()
_GEX4 = "\n".join([
    "Interné vyšetrenie",
    "Dg.: E11.9 Diabetes mellitus 2. typu bez komplikácií",
    "Alergia na peľ (rinitída) od 03/2028.",
    "USG štítnej žľazy 9.6.2028: bez ložiskových zmien.",
    "Rp.: Metformín 1000 mg p.o. 1-0-1",
    "Genetika: APOE e3/e4.",
])  # fmt: skip
_GEX4_LINES = _GEX4.splitlines()
_GEX5 = "\n".join([
    "Stomatologická preventívna prehliadka 2.2.2029: zubný kaz 36.",
    "Extrakcia zuba 47 dňa 16.2.2029.",
])  # fmt: skip
_GEX5_LINES = _GEX5.splitlines()

GENERAL_EXAMPLES: list[tuple[str, dict]] = [
    (_GEX1, _general_answer(
        diagnoses=[
            _item("diagnoses", text_as_printed="Esenciálna (primárna) hypertenzia",
                  code_as_printed="I10", role="other", evidence=_GEX1_LINES[1]),
            _item("diagnoses", text_as_printed="Čistá hypercholesterolémia",
                  code_as_printed="E78.0", role="other", evidence=_GEX1_LINES[1]),
        ],
        allergies=[
            _item("allergies", text_as_printed="Alergia: penicilín",
                  substance_as_printed="penicilín", reaction_as_printed="urtikária",
                  evidence=_GEX1_LINES[2]),
        ],
        medications=[
            _item("medications", drug_as_printed="Amlodipín", dose_as_printed="5",
                  unit_as_printed="mg", route_as_printed="p.o.", status="mentioned",
                  evidence=_GEX1_LINES[3]),
        ],
        vaccinations=[
            _item("vaccinations", vaccine_as_printed="Boostrix", date_as_printed="14.3.2028",
                  evidence=_GEX1_LINES[5]),
        ],
        screenings=[
            _item("screenings", test_as_printed="Preventívna prehliadka",
                  date_as_printed="14.3.2028", evidence=_GEX1_LINES[0]),
            _item("screenings", test_as_printed="Kolonoskopia",
                  result_as_printed="bez patologického nálezu", date_as_printed="20.2.2028",
                  evidence=_GEX1_LINES[4]),
        ],
        planned=[
            _item("planned", what="visit", description_as_printed="Ďalšia preventívna prehliadka",
                  date_as_printed="15.3.2030", evidence=_GEX1_LINES[6]),
        ],
    )),
    (_GEX2, _general_answer(
        vaccinations=[
            _item("vaccinations", vaccine_as_printed="Hexacima", dose_as_printed="1. dávka",
                  date_as_printed="12.4.2027", evidence=_GEX2_LINES[1]),
            _item("vaccinations", vaccine_as_printed="Hexacima", dose_as_printed="2. dávka",
                  date_as_printed="14.6.2027", evidence=_GEX2_LINES[2]),
            _item("vaccinations", vaccine_as_printed="Vaxigrip Tetra",
                  date_as_printed="5.10.2027", evidence=_GEX2_LINES[3]),
        ],
        planned=[
            _item("planned", what="other", description_as_printed="Nasledujúce očkovanie",
                  date_as_printed="10.12.2027", evidence=_GEX2_LINES[4]),
        ],
    )),
    (_GEX3, _general_answer(  # no date on the page: the document date is used
        biomarkers=[
            _item("biomarkers", marker_as_printed="CYP2C19", variant_as_printed="*1/*2",
                  result_as_printed="intermediárny metabolizátor", evidence=_GEX3_LINES[1]),
            _item("biomarkers", marker_as_printed="HFE", variant_as_printed="c.845G>A (p.C282Y)",
                  result_as_printed="heterozygot - prenášač", evidence=_GEX3_LINES[2]),
            _item("biomarkers", marker_as_printed="Faktor V Leiden",
                  result_as_printed="negatívny", evidence=_GEX3_LINES[3]),
        ],
    )),
    (_GEX4, _general_answer(
        diagnoses=[
            _item("diagnoses", text_as_printed="Diabetes mellitus 2. typu bez komplikácií",
                  code_as_printed="E11.9", role="other", evidence=_GEX4_LINES[1]),
        ],
        allergies=[
            _item("allergies", text_as_printed="Alergia na peľ", substance_as_printed="peľ",
                  reaction_as_printed="rinitída", date_as_printed="03/2028",
                  evidence=_GEX4_LINES[2]),
        ],
        biomarkers=[
            _item("biomarkers", marker_as_printed="APOE", result_as_printed="e3/e4",
                  evidence=_GEX4_LINES[5]),
        ],
        medications=[
            _item("medications", drug_as_printed="Metformín", dose_as_printed="1000",
                  unit_as_printed="mg", route_as_printed="p.o.", status="prescribed",
                  evidence=_GEX4_LINES[4]),
        ],
        procedures=[
            _item("procedures", type="imaging", description_as_printed="USG štítnej žľazy",
                  date_as_printed="9.6.2028", evidence=_GEX4_LINES[3]),
        ],
    )),
    (_GEX5, _general_answer(
        procedures=[
            _item("procedures", type="surgery", description_as_printed="Extrakcia zuba 47",
                  date_as_printed="16.2.2029", evidence=_GEX5_LINES[1]),
        ],
        screenings=[
            _item("screenings", test_as_printed="Stomatologická preventívna prehliadka",
                  result_as_printed="zubný kaz 36", date_as_printed="2.2.2029",
                  evidence=_GEX5_LINES[0]),
        ],
    )),
    (_EX6, _general_answer()),
]  # fmt: skip

_INSTRUCTIONS = """You copy clinical facts from ONE page of a medical document: diagnoses, \
biomarker and genetic test results, treatment courses (regimens), chemotherapy cycles, \
medication doses, procedures (surgery, biopsy, imaging, radiotherapy, endoscopy) and planned \
dates. Lesion sizes and imaging findings are read separately: skip them. The page is OCR text, \
mostly Slovak or Czech, sometimes English.

Answer with ONLY a JSON object with these seven lists, each possibly empty: "diagnoses", \
"biomarkers", "treatment_courses", "cycles", "medications", "procedures", "planned". Every item \
has "evidence": the shortest passage of the page that holds ALL of the item's values, its dates \
included (one line, or at most three consecutive lines when a date is printed on a line above \
or below the value), copied character for character. Every other field, dates too, is copied \
exactly as printed (never reformatted), or null when it is not printed.

- diagnoses: "text_as_printed" (the diagnosis words), "code_as_printed" (ICD-10 / MKCH code, \
only if printed), "date_as_printed" (date of diagnosis, only if printed), "role" ("primary" for \
the main tumour, "metastasis" for a secondary site, else "other"), "site_as_printed", \
"stage_as_printed" (TNM or stage exactly as printed).
- biomarkers (tissue or genetic tests): "marker_as_printed" (gene or marker such as KRAS, NRAS, \
BRAF, MSI, MMR, HER2, PD-L1), "variant_as_printed" (e.g. HGVS), "result_as_printed" (mutácia, \
wild-type, negatívny, MSS, pMMR, ...), "method_as_printed" (PCR, NGS, IHC, ...), \
"specimen_as_printed" (nádorové tkanivo, kostná dreň, krv, ...), "specimen" (its code: \
tumour_tissue, bone_marrow, peripheral_blood or other), "method" (the code of \
"method_as_printed": ngs, pcr, fish, cytogenetics, ihc or other), "method_evidence" (the \
printed line naming the method or specimen when outside the evidence, e.g. a table heading; \
else null), "date_as_printed".
- treatment_courses: "regimen_as_printed" (each regimen once), "line_as_printed", \
"intent_as_printed", "start_date_as_printed", "end_date_as_printed".
- cycles: "regimen_as_printed", "cycle_as_printed" (e.g. "5. cyklus", "C3"), \
"date_as_printed" (the day it was given, or for a postponed cycle its new date), "status" \
("administered" or "postponed"), "reason_as_printed" (why it was postponed).
- medications: "drug_as_printed", "dose_as_printed" (the number only), "unit_as_printed" \
(mg, mg/m2, mg/kg, ...), "route_as_printed" (i.v., p.o., ...), "start_date_as_printed", \
"end_date_as_printed", "status" ("administered", "prescribed" or "mentioned"), \
"cycle_as_printed".
- procedures: "type" ("surgery", "biopsy", "imaging", "radiotherapy", "endoscopy" or \
"other"), "description_as_printed", "date_as_printed", "end_date_as_printed".
- planned: "what" ("cycle", "imaging", "visit" or "other"), "description_as_printed", \
"date_as_printed" (the planned date; an item without a printed date is left out).

Rules:
1. Copy, never compute or infer. Never add a code, date, dose, line, stage or result that is \
not printed; never expand an abbreviation; never convert units.
2. A date is given only when it is inside the item's evidence. A date printed outside the \
item's evidence (more than two lines from the value) stays null (example 5: HER2 takes the date \
printed on the line above it).
3. Skip laboratory values and blood tumour markers (they are read elsewhere), lesion sizes and \
imaging findings (read separately), birth dates, names, identifiers, addresses and phone numbers.
4. A postponed cycle with its new date goes to "cycles" only, not to "planned".
5. A regimen named on the page is listed once in "treatment_courses", also when only one of \
its cycles is mentioned.
6. A result table (example 6): a biomarker's evidence is its WHOLE row as printed, every cell \
with its "|"; "variant_as_printed" is ONE printed form (cDNA, else protein), never several. An \
evidence is one passage: never join two with " ... ".
7. Copy result and diagnosis words exactly as printed, inflection included, never a base form. \
"result_as_printed" holds only words inside the item's evidence; a tier or classification \
printed on another line stays out.
8. A page without such facts gives seven empty lists.
"""

# The imaging request (#1104 v14): lesions, findings, conclusions and the
# examination each belongs to, nothing else (the oncology request reads the rest)
_IMAGING_INSTRUCTIONS = """You copy imaging results from ONE page of a medical document \
(a radiology report, or a visit report or request quoting one): measured lesions, findings \
without a size and the radiologist's conclusion. The page is OCR text, mostly Slovak or Czech.

Answer with ONLY a JSON object with three lists, each possibly empty: "lesions", "findings", \
"conclusions". Every item has "evidence": the shortest passage of the page holding ALL of its \
values (one line, or at most three consecutive lines when its date is on a line next to it), \
copied character for character. Every other field is copied exactly as printed; a field that \
is not printed is null or left out.

- lesions: "lesion_as_printed" (organ, side and segment as printed, never translated), \
"size_as_printed" (the number, or "23 x 18", as printed), "unit_as_printed" ("mm" or "cm"; null \
if not printed), "date_as_printed" (the size's date, only inside the evidence), \
"description_as_printed", "previous_size_as_printed" (the same lesion's size at an earlier \
examination), "compared_to" (that earlier examination as printed, e.g. "CT 3.4.2027"), \
"organ_as_printed", "side_as_printed", "segment_as_printed" (each word as printed in the \
lesion's sentence).
- findings (without a size): "site_as_printed" (organ, side, segment or \
vertebra as printed; null if none), "finding_as_printed" (what is seen, e.g. "bez zmeny", \
"sa nezobrazuje", "pribudol", ascites, an organ size given as text), "presence" ("absent" \
when the finding says something is not seen, e.g. "sa nezobrazuje", "nepozorovať", "bez \
ložísk"; else "present"), "date_as_printed".
- conclusions (the radiologist's conclusion, "Záver" / "ZÁVER" / "Z á v e r"): \
"text_as_printed" (the \
conclusion text, copied verbatim), "response_as_printed" (a response category such as \
"progresia", "regresia", "stabilné ochorenie", "PD", only if printed), "date_as_printed".
- Not imaging, never an item: a physical examination of the body (palpation lines such as \
"Abdomen: mäkké") and an endoscopy ("kolonoskopia"). Only an examination with an imaging \
modality (CT, MR, PET, USG, RTG) gives items.
- Every item also names its examination: "exam_as_printed" (as printed in its block heading or \
its own sentence, e.g. "CT reštaging"), "exam_date_as_printed" (that examination's date, a day \
or a month), "date_evidence" (the one line printing that date, often the block heading) and \
"context" ("this_examination" when this page reports it, "quoted_examination" when the page \
repeats findings reported elsewhere, "history" when an anamnesis or a request restates it).

Rules:
1. Copy, never compute or infer; never convert units or translate.
2. "lesion_as_printed" holds organ, side and segment, each word from the lesion's sentence \
(example 4: "pľúcach vpravo S8").
3. A second size of the same lesion from an earlier examination ("13mm/p.8mm", "(pri CT ... 27 \
x 20 mm)") is that lesion's "previous_size_as_printed", never a lesion of its own.
4. One finding item per site, as printed. Never list an organ the page does not describe, and \
never restate a normal organ unless the page prints it as a finding. An organ description \
without one measured lesion ("nové drobné lézie sa nedajú vylúčiť") is a finding, never a \
lesion; never write metastasis or tumour words that are not printed.
5. The conclusion ("Záver") goes to "conclusions" once.
6. An item under an examination's block heading ("CT reštaging 9.1.2031:") copies that \
examination, its date and the heading line, also several lines below it (example 3). Never use \
the visit's or the document's date as an examination date.
7. A request (žiadanka) or an anamnesis restating an examination: context "history", never a \
new result (example 5).
8. A long page arrives in parts. A part may begin with "Context:" lines (earlier \
lines of the page). An item under a heading that stands only in Context copies that heading's \
examination, its date and the heading line as "date_evidence"; never return an item from a \
Context line nor copy one into an item's evidence.
9. A page without such results gives three empty lists.
"""

# The radiology-report page request (#1104 v15, v16): the imaging kinds of the
# request above (their field lines are shared, so both stay in step). The
# examination the report itself reports is the separate examination request
# (v16), so its items may leave their exam fields out: they are linked to it.
_IMAGING_KIND_LINES = _IMAGING_INSTRUCTIONS[
    _IMAGING_INSTRUCTIONS.index("- lesions:") : _IMAGING_INSTRUCTIONS.index("- Every item also")
]
_IMAGING_REPORT_INSTRUCTIONS = (
    """You copy imaging results from ONE page of a radiology report (the result of an imaging \
examination): measured lesions, findings without a size and the radiologist's conclusion. The \
page is OCR text, mostly Slovak or Czech.

Answer with ONLY a JSON object with three lists, each possibly empty: "lesions", "findings", \
"conclusions". Every item has "evidence": the shortest passage of the page holding ALL of its \
values (one line, or at most three consecutive lines when its date is on a line next to it), \
copied character for character. Every other field is copied exactly as printed; a field that is \
not printed is null or left out.

"""
    + _IMAGING_KIND_LINES
    + """- An item of the examination this report reports has "context" "this_examination" and \
may leave "exam_as_printed", "exam_date_as_printed" and "date_evidence" out. An item of another \
examination the report quotes (an earlier one) names it in those fields, "context" \
"quoted_examination".

Rules:
1. Copy, never compute or infer; never convert units or translate.
2. "lesion_as_printed" holds organ, side and segment, each word from the lesion's sentence \
(example 3: "pľúcach vpravo S8").
3. A second size of the same lesion from an earlier examination ("13mm/p.8mm", "(pri CT ... 27 \
x 20 mm)") is that lesion's "previous_size_as_printed", never a lesion of its own.
4. One finding item per site, as printed. Never list an organ the page does not describe, and \
never restate a normal organ unless the page prints it as a finding. An organ description \
without one measured lesion is a finding, never a lesion; never write metastasis or tumour \
words that are not printed.
5. The conclusion ("Záver") goes to "conclusions" once.
6. A long page arrives in parts. A part may begin with "Context:" lines (earlier \
lines of the page). An item under a heading that stands only in Context copies that heading's \
examination, its date and the heading line as "date_evidence"; never return an item from a \
Context line nor copy one into an item's evidence.
7. A page without such results gives three empty lists.
"""
)

# The examination request (#1104 v16, v17): the examination a radiology report
# reports, read once per document from its first page (whole, never split), so
# it never depends on how a long page is split.
_EXAMINATION_INSTRUCTIONS = """You copy, from ONE page of a radiology report or a result \
printout, the imaging examination it reports: its heading names the examination (often below a \
modality label line such as "RDG: CT"), maybe after a header, visit text or other result \
blocks. The text is OCR text, mostly Slovak or Czech.

Answer with ONLY a JSON object with one list, "examinations", possibly empty. An item: \
"exam_as_printed" (the examination's name as printed, e.g. "CT hrudníka a brucha"), \
"exam_date_as_printed" (its date as printed, a day or a month, from the examination-date line, \
the title or the result line; null when the page prints none: return the item anyway), \
"date_evidence" (the one line printing that date) and \
"evidence" (the line printing the name), each copied character for character.

Rules:
1. Copy, never compute or infer.
2. The examination date is the date printed for the examination itself, never the date the \
report was written or signed, a comparison date or a birth date; not printed → null.
3. Only the examination this report reports; an earlier examination it compares with is not \
one. A report of two examinations lists both.
4. A request or referral date (a line such as "Požiadavka zo dňa ...") is never the \
examination date. When the heading prints no date, the date of the result that follows (a line \
such as "Nález <date> <time>", also several lines below the heading) is (example 3).
5. A text naming no examination gives an empty list.
"""


_GENERAL_INSTRUCTIONS = """You copy clinical facts from ONE page of a medical document of a \
general-health patient: diagnoses (also chronic ones), allergies, genetic test results, \
medication doses, procedures, vaccinations, screening and preventive examinations, and planned \
dates. The page is OCR text, mostly Slovak or Czech, sometimes English.

Answer with ONLY a JSON object with these eight lists, each possibly empty: "diagnoses", \
"allergies", "biomarkers", "medications", "procedures", "vaccinations", "screenings", "planned". \
Every item has "evidence": the shortest passage of the page that holds ALL of the item's \
values, its dates included (one line, or at most three consecutive lines when a date is printed \
on a line above or below the value), copied character for character. Every other field, dates \
too, is copied exactly as printed (never reformatted), or null when it is not printed.

- diagnoses: "text_as_printed" (the diagnosis words), "code_as_printed" (ICD-10 / MKCH code, \
only if printed), "date_as_printed" (date of diagnosis, only if printed), "role" ("other"; \
"primary" or "metastasis" only for a tumour), "site_as_printed", "stage_as_printed" (only for a \
tumour).
- allergies: "text_as_printed" (the allergy words), "substance_as_printed" (what the patient is \
allergic to), "reaction_as_printed", "date_as_printed".
- biomarkers (any genetic or marker test: carrier status, pharmacogenomic genotype, risk \
variant, tumour marker): "marker_as_printed" (gene or marker such as CYP2C19, HFE, CFTR, APOE, \
Faktor V Leiden), "variant_as_printed" (e.g. HGVS or star alleles), "result_as_printed" \
(heterozygot, negatívny, intermediárny metabolizátor, ...), "method_as_printed", \
"specimen_as_printed" (nádorové tkanivo, kostná dreň, krv, ...), "specimen" (its code: \
tumour_tissue, bone_marrow, peripheral_blood or other), "method" (the code of \
"method_as_printed": ngs, pcr, fish, cytogenetics, ihc or other), "method_evidence" (the \
printed line naming the method or specimen when outside the evidence, e.g. a table heading; \
else null), "date_as_printed".
- medications: "drug_as_printed", "dose_as_printed" (the number only), "unit_as_printed" \
(mg, mg/kg, ...), "route_as_printed" (i.v., p.o., ...), "start_date_as_printed", \
"end_date_as_printed", "status" ("administered", "prescribed" or "mentioned"), \
"cycle_as_printed".
- procedures: "type" ("surgery", "biopsy", "imaging", "radiotherapy", "endoscopy" or \
"other"), "description_as_printed", "date_as_printed", "end_date_as_printed".
- vaccinations: "vaccine_as_printed" (the vaccine name), "dose_as_printed" (e.g. "2. dávka"), \
"date_as_printed" (the day it was given).
- screenings (preventive check-ups and screening examinations): "test_as_printed", \
"result_as_printed", "date_as_printed".
- planned: "what" ("cycle", "imaging", "visit" or "other"), "description_as_printed", \
"date_as_printed" (the planned date; an item without a printed date is left out).

Rules:
1. Copy, never compute or infer. Never add a code, date, dose, result or genotype that is not \
printed; never expand an abbreviation; never convert units.
2. A date is given only when it is inside the item's evidence. A date printed outside the \
item's evidence (more than two lines from the value) stays null.
3. Skip laboratory values, birth dates, names, identifiers, addresses and phone numbers.
4. A vaccination goes to "vaccinations" only and a screening or preventive examination to \
"screenings" only, never also to "procedures". A future date goes to "planned" only.
5. A result table: the evidence of a biomarker is its WHOLE row as printed, every cell with its \
"|"; "variant_as_printed" is ONE printed form, never several joined. An evidence is one \
passage: never join two with " ... ".
6. Copy result and diagnosis words exactly as printed, inflection included, never a base form. \
"result_as_printed" holds only words inside the item's evidence; a tier or classification \
printed on another line stays out.
7. A page without such facts gives eight empty lists.
"""


# ── visit transcripts (#1473): invented Slovak dialogue, years 2027+ ─────
# One line per speaker turn, as the model reads a transcript
# (``verifier_exercise.model_text``); invented drug and regimen names only.
_TEX1 = "\n".join([
    "[00:02:05] Speaker 1: Takže pokračujeme v liečbe KALTREM, je to prvá línia.",
    "[00:02:12] Speaker 2: A dnes dostanem ďalšiu dávku?",
    "[00:02:15] Speaker 1: Áno, dnes bude šiesty cyklus, Kalvoridín 85 miligramov na meter "
    "štvorcový do žily.",
    "[00:02:26] Speaker 2: Dobre.",
    "[00:02:28] Speaker 1: Ďalší cyklus o dva týždne a kontrolné CT bude 14.9.2027.",
])  # fmt: skip
_TEX2 = "\n".join([
    "[00:05:40] Speaker 2: Pán doktor, čo presne ukázala tá biopsia?",
    "[00:05:44] Speaker 1: Je to adenokarcinóm hrubého čreva a už sú tam metastázy v pečeni.",
    "[00:05:52] Speaker 2: A tie gény?",
    "[00:05:55] Speaker 1: Genetika vyšla tak, že máte mutáciu KRAS G12D.",
    "[00:06:03] Speaker 1: Operácia, tá resekcia pečene, bola 2.8.2027 a hojí sa dobre.",
    "[00:06:10] Speaker 2: A na tú bolesť?",
    "[00:06:12] Speaker 1: Napíšem vám Tremaxol 500 miligramov, keď bolí.",
])  # fmt: skip
# a named patient; the cycle and its reason are said in two turns (evidence of
# two verbatim pieces joined by " ... ")
_TEX3 = "\n".join([
    "[00:10:02] Jana: Minule ste hovorili o tom HER2, už je to známe?",
    "[00:10:07] Speaker 2: Áno, HER2 vyšiel negatívny.",
    "[00:10:11] Jana: A tá chemoterapia zajtra?",
    "[00:10:14] Speaker 2: Tú budeme musieť odložiť, štvrtý cyklus DORVEX teraz nedáme.",
    "[00:10:20] Jana: Prečo?",
    "[00:10:22] Speaker 2: Máte nízke neutrofily, preto ho posunieme.",
    "[00:10:28] Speaker 2: Kolonoskopiu sme robili 20.9.2027 a tam bolo všetko v poriadku.",
])  # fmt: skip
_TEX4 = "\n".join([
    "[00:01:30] Speaker 1: Kvôli tým metastázam v pľúcach od budúceho týždňa začneme "
    "Dorvalan, to je druhá línia.",
    "[00:01:38] Speaker 2: A ako často to bude?",
    "[00:01:40] Speaker 1: Každé tri týždne, prvá dávka bude 3.11.2027.",
])  # fmt: skip
_TEX5 = "\n".join([
    "[00:00:03] Speaker 1: Dobrý deň, posaďte sa.",
    "[00:00:06] Speaker 2: Dnes je vonku zima, cesta trvala hodinu.",
    "[00:00:12] Speaker 1: Tak sa pozrime, ako sa máte.",
])  # fmt: skip


def _titem(kind: str, **values) -> dict:
    """A transcript example item: only the fields said (the prompt says the
    others may be left out)."""
    return {k: v for k, v in {**dict.fromkeys(fields_of(kind, TRANSCRIPT)), **values}.items()
            if v is not None}  # fmt: skip


def _tanswer(**lists) -> dict:
    return {kind: lists.get(kind, []) for kind in PROFILE_KINDS[TRANSCRIPT]}


TRANSCRIPT_EXAMPLES: list[tuple[str, dict]] = [
    (_TEX1, _tanswer(
        treatment_courses=[
            _titem("treatment_courses", regimen_as_printed="KALTREM",
                   line_as_printed="prvá línia",
                   evidence="pokračujeme v liečbe KALTREM, je to prvá línia"),
        ],
        cycles=[
            _titem("cycles", cycle_as_printed="šiesty cyklus", status="administered",
                   evidence="dnes bude šiesty cyklus, Kalvoridín 85 miligramov"),
        ],
        medications=[
            _titem("medications", drug_as_printed="Kalvoridín", dose_as_printed="85",
                   unit_as_printed="miligramov na meter štvorcový", route_as_printed="do žily",
                   status="administered", cycle_as_printed="šiesty cyklus",
                   evidence="dnes bude šiesty cyklus, Kalvoridín 85 miligramov na meter "
                   "štvorcový do žily"),
        ],
        planned=[
            _titem("planned", what="cycle", description_as_printed="Ďalší cyklus",
                   when_as_spoken="o dva týždne", evidence="Ďalší cyklus o dva týždne"),
            _titem("planned", what="imaging", description_as_printed="kontrolné CT",
                   date_as_printed="14.9.2027", evidence="kontrolné CT bude 14.9.2027"),
        ],
    )),
    (_TEX2, _tanswer(
        diagnoses=[
            _titem("diagnoses", text_as_printed="adenokarcinóm hrubého čreva", role="primary",
                   evidence="Je to adenokarcinóm hrubého čreva"),
            _titem("diagnoses", text_as_printed="metastázy v pečeni", role="metastasis",
                   evidence="už sú tam metastázy v pečeni"),
        ],
        biomarkers=[
            _titem("biomarkers", marker_as_printed="KRAS", variant_as_printed="G12D",
                   result_as_printed="mutáciu", evidence="máte mutáciu KRAS G12D"),
        ],
        procedures=[
            _titem("procedures", type="surgery", description_as_printed="resekcia pečene",
                   date_as_printed="2.8.2027",
                   evidence="Operácia, tá resekcia pečene, bola 2.8.2027"),
        ],
        medications=[
            _titem("medications", drug_as_printed="Tremaxol", dose_as_printed="500",
                   unit_as_printed="miligramov", status="prescribed",
                   evidence="Napíšem vám Tremaxol 500 miligramov, keď bolí."),
        ],
    )),
    (_TEX3, _tanswer(
        biomarkers=[
            _titem("biomarkers", marker_as_printed="HER2", result_as_printed="negatívny",
                   evidence="HER2 vyšiel negatívny"),
        ],
        cycles=[
            _titem("cycles", regimen_as_printed="DORVEX", cycle_as_printed="štvrtý cyklus",
                   status="postponed", reason_as_printed="nízke neutrofily",
                   evidence="Tú budeme musieť odložiť, štvrtý cyklus DORVEX teraz nedáme. ... "
                   "Máte nízke neutrofily, preto ho posunieme."),
        ],
        procedures=[
            _titem("procedures", type="endoscopy", description_as_printed="Kolonoskopiu",
                   date_as_printed="20.9.2027", evidence="Kolonoskopiu sme robili 20.9.2027"),
        ],
    )),
    (_TEX4, _tanswer(
        diagnoses=[
            _titem("diagnoses", text_as_printed="metastázam v pľúcach", role="metastasis",
                   evidence="Kvôli tým metastázam v pľúcach"),
        ],
        treatment_courses=[
            _titem("treatment_courses", regimen_as_printed="Dorvalan",
                   line_as_printed="druhá línia",
                   evidence="od budúceho týždňa začneme Dorvalan, to je druhá línia"),
        ],
        planned=[
            _titem("planned", what="cycle", description_as_printed="prvá dávka",
                   date_as_printed="3.11.2027", evidence="prvá dávka bude 3.11.2027"),
        ],
    )),
    (_TEX5, _tanswer()),
]  # fmt: skip

_TRANSCRIPT_INSTRUCTIONS = """You copy clinical facts from ONE part of the transcript of a \
recorded doctor's visit (speech to text, mostly Slovak or Czech, sometimes English): diagnoses, \
biomarker and genetic test results, treatment courses (regimens), chemotherapy cycles, \
medication doses, procedures and planned dates. Every line is one speaker turn: "[hh:mm:ss] \
Speaker N: words" or "[hh:mm:ss] Name: words". Speakers are not labelled by role, and speech to \
text mishears words: copy what was SAID, never what you think was meant.

Answer with ONLY the JSON object with these seven lists, each possibly empty: "diagnoses", \
"biomarkers", "treatment_courses", "cycles", "medications", "procedures", "planned". A field \
ending in "_as_printed" holds the words exactly as said; a field not said may be left out.
- diagnoses: "text_as_printed", "code_as_printed", "date_as_printed", "role" ("primary", \
"metastasis" or "other"), "site_as_printed", "stage_as_printed".
- biomarkers: "marker_as_printed" (gene or marker), "variant_as_printed", "result_as_printed", \
"method_as_printed", "date_as_printed".
- treatment_courses: "regimen_as_printed", "line_as_printed", "intent_as_printed", \
"start_date_as_printed", "end_date_as_printed".
- cycles: "regimen_as_printed", "cycle_as_printed", "date_as_printed", "status" \
("administered" or "postponed"), "reason_as_printed", "when_as_spoken".
- medications: "drug_as_printed", "dose_as_printed" (the number only), "unit_as_printed", \
"route_as_printed", "start_date_as_printed", "end_date_as_printed", "status" ("administered", \
"prescribed" or "mentioned"), "cycle_as_printed".
- procedures: "type" ("surgery", "biopsy", "imaging", "radiotherapy", "endoscopy" or "other"), \
"description_as_printed", "date_as_printed", "end_date_as_printed".
- planned: "what" ("cycle", "imaging", "visit" or "other"), "description_as_printed", \
"date_as_printed", "when_as_spoken".
Every item has "evidence": the spoken words holding ALL of the item's values, copied exactly \
(no time, no speaker label): ONE verbatim passage, or up to 4 verbatim pieces of nearby turns, \
in the order said, joined by " ... ", each piece at least 12 characters. Never shorten, reword \
or summarise a piece.

Rules:
1. Copy, never compute or infer: never add a code, dose, result, regimen or date nobody said; \
never expand an abbreviation; never convert units or words to numbers.
2. A date goes into a "date" field only when a full date is said inside the item's evidence. \
A relative time ("o dva týždne", "next Monday", "od budúceho týždňa") is never turned into a \
date: copy it into "when_as_spoken" (cycles, planned), else leave it out.
3. Never guess a regimen: a cycle names the regimen only when it is said with it.
4. Skip laboratory values, birth dates, names, addresses, phone numbers and chatter.
5. Context lines only help: never take an item or evidence from them.
6. A part without such facts gives seven empty lists.
"""


def _for(profile: str, pages: tuple[str, ...], *, omit_null: bool = False):
    """The worked examples of one profile: these pages of ``EXAMPLES`` in
    this order, each answer cut to the profile's own kinds; ``omit_null``
    leaves out the fields an item does not print (the imaging request says
    they may be left out: half of each item is nulls)."""
    by_page = dict(EXAMPLES)

    def item(it: dict) -> dict:
        return {k: v for k, v in it.items() if v is not None} if omit_null else it

    return [
        (p, {k: [item(it) for it in by_page[p][k]] for k in PROFILE_KINDS[profile]}) for p in pages
    ]


# Which example pages each request shows (v14, #1104): the imaging pages never
# reach the oncology prompt and the other way round, so both stay small.
ONCOLOGY_EXAMPLES = _for(ONCOLOGY, (_EX1, _EX2, _EX3, _EX4, _EX5, _EX13, _EX6))
IMAGING_EXAMPLES = _for(IMAGING, (_EX2, _EX5, _EX7, _EX8, _EX10, _EX12, _EX6), omit_null=True)
IMAGING_REPORT_EXAMPLES = _for(IMAGING_REPORT, (_EX11, _EX2, _EX8, _EX6), omit_null=True)
EXAMINATION_EXAMPLES = _for(EXAMINATION, (_EX11, _EX2, _EX14, _EX6), omit_null=True)


def _build_prompt(instructions: str = _INSTRUCTIONS, examples=None) -> str:
    parts = [instructions]
    for n, (page, answer) in enumerate(ONCOLOGY_EXAMPLES if examples is None else examples, 1):
        parts.append(
            f"\nExample {n}. Page:\n{page}\nAnswer:\n{json.dumps(answer, ensure_ascii=False)}\n"
        )
    return "".join(parts)


SYSTEM_PROMPT = _build_prompt()  # oncology: the v14 request (locked by a test)
GENERAL_SYSTEM_PROMPT = _build_prompt(_GENERAL_INSTRUCTIONS, GENERAL_EXAMPLES)
IMAGING_SYSTEM_PROMPT = _build_prompt(_IMAGING_INSTRUCTIONS, IMAGING_EXAMPLES)
IMAGING_REPORT_SYSTEM_PROMPT = _build_prompt(_IMAGING_REPORT_INSTRUCTIONS, IMAGING_REPORT_EXAMPLES)
EXAMINATION_SYSTEM_PROMPT = _build_prompt(_EXAMINATION_INSTRUCTIONS, EXAMINATION_EXAMPLES)
TRANSCRIPT_SYSTEM_PROMPT = _build_prompt(_TRANSCRIPT_INSTRUCTIONS, TRANSCRIPT_EXAMPLES)
SYSTEM_PROMPTS = {
    ONCOLOGY: SYSTEM_PROMPT, GENERAL: GENERAL_SYSTEM_PROMPT, IMAGING: IMAGING_SYSTEM_PROMPT,
    IMAGING_REPORT: IMAGING_REPORT_SYSTEM_PROMPT, EXAMINATION: EXAMINATION_SYSTEM_PROMPT,
    TRANSCRIPT: TRANSCRIPT_SYSTEM_PROMPT,
}  # fmt: skip
EXAMPLES_BY_PROFILE = {
    ONCOLOGY: ONCOLOGY_EXAMPLES, GENERAL: GENERAL_EXAMPLES, IMAGING: IMAGING_EXAMPLES,
    IMAGING_REPORT: IMAGING_REPORT_EXAMPLES, EXAMINATION: EXAMINATION_EXAMPLES,
    TRANSCRIPT: TRANSCRIPT_EXAMPLES,
}  # fmt: skip
# Prompt-size guard (#1104 v14, tested): a system prompt stays under this many
# characters. At about 3.2 characters per token that is ~3.8k tokens, which with
# LLM_EXTRACT_ANSWER_BUDGET (4k) and a 10k-token page leaves room in a 32k context.
# v19 (#1158): 13.5k with the not-imaging example; ~4.2k tokens still leaves
# the answer budget and a 10k-token page well inside 32k (tested)
# #1447 v26: 14.5k with the result rule and the specimen / method codes; ~4.5k
# tokens still leaves the answer budget and a 10k-token page well inside 32k (tested)
MAX_SYSTEM_PROMPT_CHARS = 14_500
CHARS_PER_TOKEN = 3.2
CONTEXT_TOKENS = 32_768
PAGE_TOKEN_ALLOWANCE = 10_000


def parse_answer(text: str, kinds: tuple[str, ...] = PROFILE_KINDS[ONCOLOGY]) -> dict:
    """The kind lists of a model answer (``kinds``: the request profile's).
    Tolerates reasoning blocks, ```json fences and text around the JSON.
    Raises ``LocalLLMError`` when none."""
    text = llm.strip_think(text or "")
    blobs = [m.group(1) for m in re.finditer(r"```(?:json)?\s*(.*?)```", text, re.S)]
    blobs.append(text)
    decoder = json.JSONDecoder()
    for blob in blobs:
        for i, ch in enumerate(blob):
            if ch != "{":
                continue
            try:
                obj, _ = decoder.raw_decode(blob[i:])
            except ValueError:
                continue
            if isinstance(obj, dict) and any(isinstance(obj.get(k), list) for k in kinds):
                return {k: obj.get(k) if isinstance(obj.get(k), list) else [] for k in kinds}
    raise AnswerError("no_json", "local LLM answer has no clinical facts JSON")


def _valid_answer(obj, kinds: tuple[str, ...]) -> bool:
    return (
        isinstance(obj, dict)
        and set(obj) == set(kinds)
        and all(isinstance(obj[k], list) for k in kinds)
    )


def parse_reasoning_channel(text: str, kinds: tuple[str, ...] = PROFILE_KINDS[ONCOLOGY]) -> dict:
    """The kind lists from ``reasoning_content`` — accepted ONLY when the
    channel holds exactly one complete top-level JSON value carrying exactly
    the schema's kind lists. A draft plus a final answer, a partial object or
    a different shape is ambiguous: ``AnswerError("reasoning_ambiguous")``,
    the page is not assessed (same rule as the lab extractor, #714)."""
    body = llm.strip_think(text or "")
    decoder = json.JSONDecoder()
    values, i = [], 0
    while i < len(body):
        if body[i] not in "{[":
            i += 1
            continue
        try:
            obj, i = decoder.raw_decode(body, i)
        except ValueError:
            raise AnswerError("reasoning_ambiguous", "reasoning channel: partial JSON") from None
        values.append(obj)
    if len(values) != 1:
        msg = f"reasoning channel: {len(values)} JSON values, need exactly one"
        raise AnswerError("reasoning_ambiguous", msg)
    if not _valid_answer(values[0], kinds):
        raise AnswerError("reasoning_ambiguous", "reasoning channel: JSON fails the schema")
    return {k: values[0][k] for k in kinds}


def normalize_item(kind: str, raw, profile: str | None = None) -> tuple[dict | None, str | None]:
    """(candidate, None) or (None, drop reason). Never invents a field.
    ``profile`` adds the request's own fields (``fields_of``)."""
    if not isinstance(raw, dict):
        return None, "not_an_object"
    evidence = _text(raw.get("evidence"))
    if not evidence:
        return None, "no_evidence"
    item: dict = {"kind": kind}
    for f in fields_of(kind, profile):
        value = _text(raw.get(f))
        if (kind, f) in ENUMS and value is not None:
            value = value.lower()
            if value not in ENUMS[(kind, f)]:
                value = ENUM_FALLBACK.get((kind, f))
        item[f] = value
    for (k, f), fallback in ENUM_FALLBACK.items():  # procedure type / planned what: never empty
        if k == kind and item.get(f) is None:
            item[f] = fallback
    item["evidence"] = evidence
    if not _required(kind, item):
        return None, "missing_required"
    return item, None


def _structured_output() -> bool:
    from oncofiles import config

    return config.LLM_CLINICAL_STRUCTURED_OUTPUT


def extract_page(
    text: str,
    *,
    page_number: int,
    chat: Callable[..., str] | None = None,
    cfg: xcall.CallSettings | None = None,
    profile: str = ONCOLOGY,
    context: tuple[str, ...] | None = None,
) -> PageResult:
    """Blocking. Candidate items of one page (not yet verified).
    ``cfg`` (from ``llm_extract_call.settings``) defaults to the env settings;
    ``profile`` picks the request (oncology, general or imaging, #1104);
    ``context`` (#1137) marks ``text`` as a crop of the page with these
    Context lines (``imaging_crop``)."""
    if not cloud_guard.local_only_job():
        raise cloud_guard.CloudForbiddenError("llm_extract_clinical must run inside local_only()")
    res = PageResult(page_number=page_number)
    if not (text or "").strip():
        return res
    kinds = PROFILE_KINDS[profile]
    density = IMAGING_DENSITY if profile in IMAGING_PROFILES else None
    if profile == TRANSCRIPT:  # one line per turn, split by whole turns (#1473)
        from oncofiles.curated import verifier_exercise as vx

        text = vx.model_text(vx.parse_turns(text))
        density = TRANSCRIPT_DENSITY
        if not text.strip():
            return res
    parts = xcall.call_page(
        res, text=text, system=SYSTEM_PROMPTS[profile],
        response_format=RESPONSE_FORMATS[profile] if _structured_output() else None,
        parse_content=partial(parse_answer, kinds=kinds),
        parse_reasoning=partial(parse_reasoning_channel, kinds=kinds),
        cfg=cfg or xcall.settings(), chat=chat, label="clinical extract",
        density=density, context=context,
    )  # fmt: skip
    if parts is None:
        return res
    findings = 0
    # v16: the findings cap is per part of a split page, up to a page bound
    cap = min(MAX_FINDINGS_PER_PAGE * max(1, len(parts)), MAX_FINDINGS_PER_SPLIT_PAGE)
    for part in parts:  # 1 part, or several after a split (#773, #826)
        for kind, raws in part.parsed.items():
            for raw in raws:
                cand, why = normalize_item(kind, raw, profile)
                if cand is not None and kind == "findings":
                    findings += 1
                    if findings > cap:  # counted, never silent (#1104)
                        cand, why = None, "over_page_cap"
                if cand is None:
                    res.dropped[f"{kind}:{why}"] += 1
                else:
                    cand["page_number"] = page_number
                    cand["answer_source"] = part.answer_source
                    res.candidates.append(cand)
    xcall.finish_candidates(res)
    return res


# Masked per-item diagnostics of the clinical DRY preview (the clinical twin
# of the lab's ``unverified_items_masked``): why an item stayed unverified,
# field by field, without a single value or patient word. IN-MEMORY preview
# report only: never in ``dry_report.DOC_KEYS``, never in a write job's
# report, never logged. Every text goes through ``llm_extract.mask``.


def clinical_known_words(vocab=None) -> frozenset[str]:
    """``llm_extract.known_words`` (JSON keys + the lab vocabulary) plus the
    gene / marker side of the vocabulary (codes and aliases): public symbols,
    never patient data."""
    from oncofiles.curated import llm_extract

    words = set(llm_extract.known_words(vocab))
    for row in getattr(vocab, "biomarker_by_code", {}).values():
        for t in [row.get("code") or "", *(row.get("aliases") or [])]:
            words.update(llm_extract._fold(w).lower() for w in llm_extract._WORD.findall(str(t)))
    return frozenset(words)


def unverified_items_masked(
    items: list[dict], pages: list[tuple[int, str]], known: frozenset[str]
) -> tuple[list[dict], int, dict[str, int]]:
    """(entries, omitted, omitted by reason) for ONE document's verified items:
    every item that is not ``machine`` with its page, kind, reason codes, per
    returned ``verifier_clinical.TOKEN_FIELDS`` field (non-empty only) the
    field name, its masked value and ``in_evidence`` (the verifier's own rule,
    ``verifier_clinical.field_in_evidence``), plus ``evidence_masked``,
    ``evidence_located`` (``verifier.evidence_match`` on the chart-stripped
    page), ``evidence_lines`` / ``evidence_spans_lines`` / ``in_table_row``
    (``llm_extract.evidence_shape``) and, for a biomarker naming one, its
    ``method_evidence_masked`` / ``method_evidence_located``. At most
    ``llm_extract.UNVERIFIED_DIAG_MAX`` entries, interleaved per reason
    (``llm_extract._round_robin``); the rest counted in total and per reason
    (``none`` = no reason). Pure."""
    from oncofiles.curated import llm_extract, verifier_clinical
    from oncofiles.curated import verifier as lab_verifier

    text_of = dict(strip_charts_pages(pages))
    entries: list[dict] = []
    for it in items:
        if it.get("verification") == "machine":
            continue
        kind = it.get("kind")
        raw_evidence = it.get("evidence") or ""
        evidence = lab_verifier.table_ws(raw_evidence)
        fields = it.get("fields") or {}
        shown = []
        for name in verifier_clinical.TOKEN_FIELDS.get(kind, ()):
            value = verifier_clinical.ws(fields.get(name))
            if not value:
                continue
            shown.append({
                "field": name,
                "masked": llm_extract.masked_evidence(value, known),
                "in_evidence": verifier_clinical.field_in_evidence(kind, name, value, evidence),
            })  # fmt: skip
        page = it.get("page_number")
        page_text = text_of.get(page) or ""
        shape = llm_extract.evidence_shape(raw_evidence, page_text, known)
        entry = {
            "page": page,
            "kind": kind,
            "reasons": list(it.get("reasons") or []),
            "fields": shown,
            "evidence_masked": llm_extract.masked_evidence(raw_evidence, known),
            "evidence_located": bool(lab_verifier.evidence_match(raw_evidence, page_text)),
            # where the quote sits (the lab's shape, #1447 diagnostics)
            "evidence_lines": shape["evidence_lines"],
            "evidence_spans_lines": shape["evidence_spans_lines"],
            "in_table_row": shape["in_table_row"],
        }  # fmt: skip
        line = verifier_clinical.ws(fields.get("method_evidence"))
        if line:  # a biomarker's method / specimen line (#1447)
            entry["method_evidence_masked"] = llm_extract.masked_evidence(line, known)
            entry["method_evidence_located"] = bool(lab_verifier.evidence_match(line, page_text))
        entries.append(entry)
    ordered = llm_extract._round_robin(entries)
    cap = llm_extract.UNVERIFIED_DIAG_MAX
    out, dropped = ordered[:cap], ordered[cap:]
    by_reason: Counter = Counter()
    for it in dropped:
        by_reason.update(it["reasons"] or ["none"])
    return out, len(dropped), dict(sorted(by_reason.items()))


def summarize(
    items: list[dict], kinds: tuple[str, ...] = PROFILE_KINDS[ONCOLOGY]
) -> tuple[dict, dict]:
    """Counts per kind (machine / unverified) and unverified reasons — no values."""
    counts: dict[str, Counter] = {k: Counter() for k in kinds}
    reasons: Counter = Counter()
    for it in items:
        counts[it["kind"]][it["verification"]] += 1
        reasons.update(it["reasons"])
    return (
        {k: {"machine": c["machine"], "unverified": c["unverified"]} for k, c in counts.items()},
        dict(sorted(reasons.items())),
    )


def imaging_summary(items: list[dict]) -> dict:
    """Counts of the imaging items of one document (#1104, scorecard): lesions,
    lesions with a same-report previous size, how lesions are dated, items per
    context, and the examinations they name as short digests (codes, never a
    date or value)."""
    lesions = [it for it in items if it["kind"] == "lesions"]
    exam_items = [it for it in items if it["kind"] in EXAM_KINDS]
    keys = {
        (it.get("derived") or {}).get("examination", {}).get("key")
        for it in items
        if (it.get("derived") or {}).get("examination")
    }
    dated = Counter((it.get("derived") or {}).get("date_source") or "none" for it in lesions)
    contexts = Counter((it.get("derived") or {}).get("context") or "none" for it in exam_items)
    return {
        "lesions": len(lesions),
        "lesions_with_prior": sum(
            1 for it in lesions if it["fields"].get("previous_size_as_printed")
        ),
        "lesions_dated_by": dict(sorted(dated.items())),
        "contexts": dict(sorted(contexts.items())),
        "linked_to_report_examination": sum(
            1
            for it in exam_items
            if (it.get("derived") or {}).get("examination_source") == "report"
        ),
        "examinations": sorted(hashlib.sha256(k.encode()).hexdigest()[:12] for k in keys if k),
    }


def heading_rescue_summary(items: list[dict]) -> dict:
    """How the page-heading rescue of the verifier went for the imaging items
    of one document (#1104 v17 preview diagnostics; counts and codes only):
    ``tried`` / ``picked`` and a histogram of the codes, including the
    ``blocked:<reason>`` of a failing reference that was not retried."""
    codes = Counter(
        (it.get("derived") or {}).get("heading_rescue")
        for it in items
        if it["kind"] in EXAM_KINDS and (it.get("derived") or {}).get("heading_rescue")
    )
    tried = sum(n for c, n in codes.items() if not c.startswith("blocked"))
    return {
        "tried": tried,
        "picked": codes.get("picked", 0)
        + codes.get("date_from_line_above", 0)
        + codes.get("bullet_header", 0),
        "reasons": dict(sorted(codes.items())),
    }


def _verify_spoken(
    candidates: list[dict], page_text: str, number: int, verify_spoken, dropped: Counter
) -> list[dict]:
    """The verified items of one transcript page (#1473): an item whose
    evidence is not said verbatim is dropped and counted
    (``<kind>:<reason>``), and an item two parts of a split page both
    returned (the previous turns are each part's Context) is kept once
    (``<kind>:duplicate``)."""
    from oncofiles.curated import verifier_exercise as vx

    index = vx.PageIndex(page_text)
    out: list[dict] = []
    seen: set[str] = set()
    for cand in candidates:
        item, why = verify_spoken(cand, index, number)
        if item is None:
            dropped[f"{cand['kind']}:{why}"] += 1
            continue
        key = json.dumps([item["kind"], item["evidence"], item["fields"]], sort_keys=True,
                         ensure_ascii=False, default=str)  # fmt: skip
        if key in seen:
            dropped[f"{item['kind']}:duplicate"] += 1
            continue
        seen.add(key)
        out.append(item)
    return out


def extract_document(
    pages: list[tuple[int, str]],
    *,
    vocab,
    report_date: str | None = None,
    birth_dates=(),
    source_reason: str | None = None,
    chat: Callable[..., str] | None = None,
    stop: Callable[[], bool] | None = None,
    cfg: xcall.CallSettings | None = None,
    profile: str = ONCOLOGY,
    source_reason_pages=None,
    document_category: str | None = None,
) -> dict:
    """Blocking. Extract + verify every page, one model call at a time.
    Returns verified items and counts; nothing is stored. ``profile`` is
    ``oncology`` (default), ``general`` (#815) or ``imaging`` (#1104), chosen
    by ``profile_for``. Each page is read with ``page_profiles``: an oncology
    page carrying an imaging block gets the imaging request as a second call
    (``page_diagnostics`` key ``"<page>:imaging"``; ``calls_by_profile``); a
    page with any request not assessed is not assessed as a whole.
    ``document_category`` goes to the verifier: only a fitting category lends
    an undated result the document date (#1095). A lesion item that merely
    repeats another lesion's previous size on the same evidence is dropped
    (``lesions:previous_size_as_lesion``), never stored as a lesion."""
    from oncofiles.curated import verifier_clinical
    from oncofiles.curated.verifier import reason_for_page

    if profile not in PROFILE_KINDS or profile == EXAMINATION:
        raise ValueError(f"unknown clinical extraction profile: {profile!r}")
    if profile in (ONCOLOGY, IMAGING) and (document_category or "") in IMAGING_CATEGORIES:
        profile = IMAGING_REPORT  # an imaging report, also when the caller did not pick it
    if (document_category or "") in TRANSCRIPT_CATEGORIES:
        profile = TRANSCRIPT  # a visit transcript, whatever the caller picked (#1473)
    cfg = cfg or xcall.settings()
    results: list[PageResult] = []
    page_diag: dict[str, dict] = {}

    pages = strip_charts_pages(pages)  # #609: chart blocks are never data
    text_of = dict(pages)
    items: list[dict] = []
    dropped: Counter = Counter()
    errors = truncated = 0
    seconds = 0.0
    not_assessed: list[int] = []
    finish: dict[str, str | None] = {}
    error_kinds: Counter = Counter()
    sources: Counter = Counter()
    calls: Counter = Counter()
    use_crop = (
        cfg.imaging_crop
        if cfg is not None and cfg.imaging_crop is not None
        else IMAGING_CROP_DEFAULT
    )  # #1137 v21: off by default (v19 request)
    crop_modes: Counter = Counter()  # #1137: how each imaging request of a page was sent

    def verify(cand, number):
        return verifier_clinical.verify_item(
            cand, page_text=text_of[number], vocab=vocab, report_date=report_date,
            birth_dates=birth_dates,
            source_reason=reason_for_page(source_reason, source_reason_pages, number),
            document_category=document_category,
        )  # fmt: skip

    def verify_spoken(cand, index, number):  # a visit transcript (#1473): no document date
        return verifier_clinical.verify_spoken_item(
            cand, index=index, vocab=vocab, birth_dates=birth_dates,
            source_reason=reason_for_page(source_reason, source_reason_pages, number),
            document_category=document_category,
        )  # fmt: skip

    # v16/v17: an imaging report's examination is its own request on a whole
    # page (never split): the first page with content, then the next one when
    # the first yields no verified examination of the report
    exam_request: dict = {"sent": 0, "answered": 0, "verified": 0,
                          "reason": "not_an_imaging_document"}  # fmt: skip
    if profile == IMAGING_REPORT:
        exam_request["reason"] = "no_page"
        first_items: list[dict] | None = None
        for number, text in [(n, t) for n, t in pages if (t or "").strip()][:EXAM_PAGES_TRIED]:
            if stop and stop():
                break
            pr = extract_page(
                head_of(text), page_number=number, chat=chat, cfg=cfg, profile=EXAMINATION
            )
            results.append(pr)
            calls[EXAMINATION] += 1
            exam_request["sent"] += 1
            key = f"{number}:{EXAMINATION}"
            page_diag[key] = {**pr.diagnostics(), "profile": EXAMINATION}
            seconds += pr.seconds
            dropped.update(pr.dropped)
            finish[key] = pr.finish_reason
            truncated += pr.truncated
            if not pr.assessed:  # a request of the page not assessed: the page is not
                if pr.error is not None:
                    errors += 1
                    error_kinds[pr.error_kind or "other"] += 1
                not_assessed.append(number)
                exam_request["reason"] = f"not_assessed:{pr.error_kind or 'other'}"
                break
            if pr.answer_source:
                sources[pr.answer_source] += 1
            found = [verify(c, number) for c in pr.candidates]
            exam_request["answered"] += len(found)
            good = [
                it for it in found
                if not it["reasons"] and it["derived"].get("examination")
                and it["derived"].get("context") == verifier_clinical.THIS
            ]  # fmt: skip
            page_entry = exam_page_diag(number, found, ok=bool(good))
            exam_request.setdefault("pages", []).append(page_entry)
            if good:
                items.extend(found)
                above = any(
                    it["derived"].get("heading_rescue") == "date_from_line_above" for it in good
                )
                exam_request.update(verified=len(good), page=number,
                                    reason="date_from_line_above" if above else "ok")  # fmt: skip
                first_items = None
                break
            exam_request["reason"] = exam_request_code(found)
            if first_items is None:
                first_items = found
        if first_items:  # no page gave a verified one: keep what the first page gave
            items.extend(first_items)
    for number, text in pages:
        if stop and stop():
            if number not in not_assessed:
                not_assessed.append(number)
            continue
        if number in not_assessed:
            continue  # its examination request was not assessed
        candidates: list[dict] = []
        assessed = True
        for n, page_profile in enumerate(page_profiles(profile, text)):
            if n and not assessed:
                break  # the page is not assessed already: no second call
            crop = None
            if use_crop and page_profile == IMAGING and profile in (ONCOLOGY, GENERAL):
                crop = imaging_crop(text)  # #1137: only the page's imaging blocks
                crop_modes[crop.mode] += 1
            pr = extract_page(
                crop.text if crop else text, page_number=number, chat=chat, cfg=cfg,
                profile=page_profile, context=crop.context if crop else None,
            )  # fmt: skip
            results.append(pr)
            calls[page_profile] += 1
            # v21: a cropped request that was not assessed, or that found nothing
            # while it sent clearly less than the page, is asked ONCE more with
            # the whole page (the v19 request); that answer replaces the crop's
            fallback_reason = crop_fallback_reason(crop, pr)
            crop_seconds = 0.0
            if fallback_reason:
                crop_seconds = pr.seconds
                crop_modes[f"refetch:{fallback_reason}"] += 1
                pr = extract_page(
                    text, page_number=number, chat=chat, cfg=cfg, profile=page_profile,
                )  # fmt: skip
                results.append(pr)
                calls[page_profile] += 1
            # the first request of a page keeps the page's key; a second one
            # (the imaging request of an oncology page) is "<page>:imaging"
            key = str(number) if n == 0 else f"{number}:{page_profile}"
            page_diag[key] = {**pr.diagnostics(), "profile": page_profile}
            if crop is not None:  # counts only, never text
                page_diag[key].update(
                    imaging_request_mode=crop.mode, imaging_blocks=crop.blocks,
                    imaging_chars_sent=crop.chars_sent, page_chars=crop.page_chars,
                    fallback_reason=fallback_reason,
                )  # fmt: skip
                if fallback_reason:
                    page_diag[key]["crop_seconds"] = round(crop_seconds, 2)
            seconds += pr.seconds + crop_seconds
            dropped.update(pr.dropped)
            finish[key] = pr.finish_reason
            truncated += pr.truncated
            if not pr.assessed:
                if pr.error is not None:
                    errors += 1
                    error_kinds[pr.error_kind or "other"] += 1
                assessed = False
                continue
            if pr.answer_source:
                sources[pr.answer_source] += 1
            candidates += pr.candidates
        if not assessed:  # one request not assessed: the whole page is not assessed
            not_assessed.append(number)
            continue
        if profile == TRANSCRIPT:
            page_items = _verify_spoken(candidates, text_of[number], number, verify_spoken, dropped)
        else:
            page_items = [verify(cand, number) for cand in candidates]
        page_items, gone = verifier_clinical.drop_previous_size_lesions(page_items)
        if gone:
            dropped["lesions:previous_size_as_lesion"] += gone
        items.extend(page_items)
    # #1104 v15: a radiology report's items without an examination of their own
    # belong to the ONE examination the report reports (its header)
    verifier_clinical.adopt_report_examination(items, document_category)
    # #1158: an imaging item whose examination is no imaging one (a physical
    # examination line, an endoscopy) is dropped and counted, never stored
    items, not_imaging = verifier_clinical.drop_not_imaging(items, document_category)
    for kind, n in not_imaging.items():
        dropped[f"{kind}:{verifier_clinical.NOT_IMAGING_REASON}"] += n
    counts, reasons = summarize(items, document_kinds(profile))
    dob_known = bool(birth_dates)
    imaging = {**imaging_summary(items), "exam_request": exam_request,
               "heading_rescue": heading_rescue_summary(items),
               "not_imaging_examination": sum(not_imaging.values()),
               "request_modes": dict(sorted(crop_modes.items())),
               "imaging_block_fallback": crop_modes.get("fallback", 0)}  # fmt: skip
    return {
        "items": items, "method": METHOD, "profile": profile, "pages": len(pages),
        "pages_used": len(pages) - len(not_assessed), "pages_not_assessed": not_assessed,
        "pages_truncated": truncated, "page_errors": errors, "finish_reasons": finish,
        "error_kinds": dict(sorted(error_kinds.items())),
        "answer_sources": dict(sorted(sources.items())),
        "page_diagnostics": page_diag, "warnings": xcall.warnings(results),
        **xcall.date_null_totals(results),
        "dob_known": dob_known, "birth_date_guard": "active" if dob_known else "inactive_no_dob",
        "counts": counts, "unverified_reasons": reasons, "dropped": dict(sorted(dropped.items())),
        "imaging": imaging, "calls_by_profile": dict(sorted(calls.items())),
        "seconds": round(seconds, 1),
    }  # fmt: skip

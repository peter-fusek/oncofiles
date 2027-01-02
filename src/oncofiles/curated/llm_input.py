"""The one door through which a document's text reaches the local model.

Every LLM path that reads a stored document for the model loads it through
``load_for_llm`` (lab shadow / lab write / clinical preview + write / the
extraction scorecard, via ``tools.curated._doc_work``). The re-OCR and the
verify-only re-read select their candidates through ``reocr_exclusion`` (same
rule, same reason), and the inbox classification of a curated run checks
``inbox_exclusion`` before its model call. ``tests/test_llm_input_exclusion.py``
locks this with an AST sweep: a new caller of the local model that reads page
text without going through here fails CI.

The rule (#815 infra review, P0): raw genotype data never reaches the model.
An excluded document gets NO model call, no rows, no Drive write, and shows
up in its job report as ``result: skipped``, ``reason: raw_genotype_excluded``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from oncofiles.curated.ocr_markers import strip_charts_pages

# ── raw genotype data: never sent to the model (#815 infra review, P0) ──
# A raw export (CSV / TSV / plain text / VCF) of genetics data holds thousands
# of genotype calls; it is excluded in code BEFORE any model call, for every
# LLM job (lab and clinical preview / write, scorecard, re-OCR, re-read, inbox
# classification), both profiles. Conservative: when
# unsure, exclude. An explicit opt-out for any document is the flag
# ``exclude_extract: true`` in ``structured_metadata`` or in its curated part
# (``structured_metadata.curated``, mirrored from the sidecar front matter).
EXCLUDED_RAW_GENOTYPE = "raw_genotype_excluded"
# One document may not hold the one shared local model for hours: every page
# costs one to several calls. Longer documents stay readable and searchable;
# only their values are not read by the model.
MAX_MODEL_PAGES = 120
TOO_MANY_PAGES = "too_many_pages"
RAW_MIME_TYPES = frozenset({
    "text/csv", "text/tab-separated-values", "text/plain", "text/x-vcf", "text/vcf",
    "application/csv",
})  # fmt: skip
RAW_EXTENSIONS = (".csv", ".tsv", ".txt", ".vcf", ".vcf.gz")
_ALWAYS_RAW = (".vcf", ".vcf.gz")  # variant call files: raw genotype data by definition
_GENOTYPE_MARKERS = re.compile(
    r"\brs\d{3,}\b|genotyp|genom|23andme|ancestry|myheritage|\bvcf\b|raw[ _-]?data|\bsnps?\b"
    r"|\bdna\b|chromosome|chromozóm",
    re.I,
)
_RSID = re.compile(r"\brs\d{3,}\b", re.I)
GENETICS_CATEGORIES = frozenset({"genetics"})


def has_rsid(text: str | None) -> bool:
    """``text`` names an rsID (``rs`` + three or more digits): genotype data.
    The one rsID shape for every caller (the chat tidy of #1559 refuses such
    an item before anything is kept)."""
    return bool(text) and _RSID.search(text) is not None


def _truthy(v) -> bool:
    return v is True or (isinstance(v, str) and v.strip().lower() in ("true", "yes", "1"))


def exclude_extract_set(meta) -> bool:
    """``exclude_extract: true`` in a document's metadata or its curated part
    (the settable opt-out; the rule parsers honour it too, #1554)."""
    if not isinstance(meta, dict):
        return False
    cur = meta.get("curated") or {}
    return _truthy(meta.get("exclude_extract")) or (
        isinstance(cur, dict) and _truthy(cur.get("exclude_extract"))
    )


def extraction_exclusion(doc: dict, pages=()) -> str | None:
    """``raw_genotype_excluded`` when a document must never reach the model,
    else None. ``doc`` is a candidate row (filename, mime_type, category,
    structured_metadata); ``pages`` optionally its (number, text) pages.

    Excluded when (a) it is a raw data export (mime type or extension of a
    CSV / TSV / plain text / VCF file) that is a VCF, in a genetics category,
    or carries genotype markers in its filename, metadata / front matter or
    page text (rsIDs); or (b) it carries ``exclude_extract: true``. Metadata
    that is not a mapping counts as unsure → excluded for a raw export."""
    meta = doc.get("structured_metadata")
    if exclude_extract_set(meta):
        return EXCLUDED_RAW_GENOTYPE
    name = str(doc.get("filename") or "").lower()
    mime = str(doc.get("mime_type") or "").lower().split(";")[0].strip()
    if not (mime in RAW_MIME_TYPES or name.endswith(RAW_EXTENSIONS)):
        return None
    if name.endswith(_ALWAYS_RAW) or "vcf" in mime:
        return EXCLUDED_RAW_GENOTYPE
    if str(doc.get("category") or "").lower() in GENETICS_CATEGORIES:
        return EXCLUDED_RAW_GENOTYPE
    if meta is not None and not isinstance(meta, dict):
        return EXCLUDED_RAW_GENOTYPE  # unreadable metadata: unsure
    blob = json.dumps(meta or {}, ensure_ascii=False, default=str)
    if _GENOTYPE_MARKERS.search(name) or _GENOTYPE_MARKERS.search(blob):
        return EXCLUDED_RAW_GENOTYPE
    text = "\n".join(t for _, t in pages or () if t)
    if len(_RSID.findall(text)) >= 3:
        return EXCLUDED_RAW_GENOTYPE
    return None


# A rehabilitation / exercise video (curated/video.py): its sidecar holds a
# few frame descriptions written by the local model, never printed values, so
# it never feeds the lab / clinical extractors nor a re-OCR.
EXCLUDED_VIDEO = "video_recording"
_VIDEO_EXTS = (".mov", ".mp4", ".m4v")


def video_exclusion(doc: dict) -> str | None:
    """``video_recording`` for a video document (category ``video``, a
    ``video/*`` mime type or a video extension), else None."""
    name = str(doc.get("filename") or "").lower()
    mime = str(doc.get("mime_type") or "").lower()
    category = str(doc.get("category") or "").lower()
    if category == "video" or mime.startswith("video/") or name.endswith(_VIDEO_EXTS):
        return EXCLUDED_VIDEO
    return None


def is_raw_export(doc: dict) -> bool:
    """A raw data export by mime type or extension (CSV / TSV / text / VCF):
    the only kind of document whose page text can still make it excluded."""
    name = str(doc.get("filename") or "").lower()
    mime = str(doc.get("mime_type") or "").lower().split(";")[0].strip()
    return mime in RAW_MIME_TYPES or name.endswith(RAW_EXTENSIONS)


@dataclass(frozen=True)
class Excluded:
    """``load_for_llm``'s answer for a document that must never reach the model."""

    reason: str


def skipped_entry(doc: dict, reason: str) -> dict:
    """The job-report entry of an excluded document (ids and codes only)."""
    return {"document_id": doc.get("id", doc.get("document_id")), "category": doc.get("category"),
            "result": "skipped", "reason": reason, "error": reason}  # fmt: skip


async def _pages(db, pid: str, doc: dict) -> list[tuple[int, str]]:
    return [(int(p["page_number"]), p.get("extracted_text") or "")
            for p in await db.get_ocr_pages(doc["id"], patient_id=pid)]  # fmt: skip


async def load_for_llm(db, pid: str, doc: dict) -> list[tuple[int, str]] | Excluded:
    """A document's stored page text for an LLM call, or ``Excluded``.

    The document row is checked first (flag, raw export by type / name /
    category / metadata), so an excluded row's pages are never even read;
    then the page text (rsIDs in a raw export), then the number of pages with
    text (``MAX_MODEL_PAGES``). The ONLY reader of
    ``document_pages`` for a model call (locked by test).

    ``[chart: …]`` blocks (#609) are replaced by ``[chart]`` here: chart axis
    ticks are never data, so neither the extractors nor the verifiers (which
    check evidence against this same page text) ever see them."""
    if reason := extraction_exclusion(doc) or video_exclusion(doc):
        return Excluded(reason)
    pages = await _pages(db, pid, doc)
    if reason := extraction_exclusion(doc, pages):
        return Excluded(reason)
    if sum(1 for _, text in pages if text.strip()) > MAX_MODEL_PAGES:
        return Excluded(TOO_MANY_PAGES)
    return strip_charts_pages(pages)


async def reocr_exclusion(db, pid: str, doc: dict) -> str | None:
    """The same rule for a re-OCR / verify-only re-read candidate (a
    ``curated_reocr_candidates`` row): the row, and for a raw export also its
    stored page text. Those jobs send the ORIGINAL file to a vision pass, so
    they are filtered here, before any Drive download."""
    if reason := extraction_exclusion(doc) or video_exclusion(doc):
        return reason
    if not is_raw_export(doc):
        return None  # page text only ever excludes a raw export
    return extraction_exclusion(doc, await _pages(db, pid, doc))


# #931: names that only a raw genotype export carries (vendor exports, VCF,
# "raw data", rsIDs). Deliberately narrower than ``_GENOTYPE_MARKERS``: words
# such as "DNA", "genom" or "genotyp" also name a scanned clinical genetics
# report, which must stay readable.
_RAW_EXPORT_NAME = re.compile(
    r"\brs\d{3,}\b|23andme|ancestry|myheritage|\bvcf\b|raw[ _-]?data", re.I
)


def pre_extraction_exclusion(name: str, mime: str, layer_text: str = "") -> str | None:
    """The rule for a file the ingest OCR is about to read with the local
    model (#931): runs inside ``extract.extract`` BEFORE any vision call,
    on the name, the mime type and, for a PDF, its text layer read locally
    (PyMuPDF, no model). Excluded: anything ``extraction_exclusion`` excludes
    by name / mime alone, a raw-export name (``_RAW_EXPORT_NAME``), or a text
    layer holding 3+ rsIDs (a genotype export saved as a PDF)."""
    if reason := extraction_exclusion({"filename": name, "mime_type": mime}):
        return reason
    if _RAW_EXPORT_NAME.search(name or ""):
        return EXCLUDED_RAW_GENOTYPE
    if len(_RSID.findall(layer_text or "")) >= 3:
        return EXCLUDED_RAW_GENOTYPE
    return None


def inbox_exclusion(name: str, mime: str, text: str) -> str | None:
    """The rule for a new inbox file before its classification call (a curated
    run; no document row yet: name, mime type and the extracted text)."""
    return extraction_exclusion({"filename": name, "mime_type": mime}, [(1, text or "")])

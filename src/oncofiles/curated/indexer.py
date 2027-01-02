"""Read model of a curated Drive folder for the MCP read tools (#603).

The curated pipeline (#562) files documents in Drive and writes a sidecar
next to each one; it never touched the ``documents`` table, so every chat
tool (search, view, labs, timeline) saw an empty patient. This module builds
one record per filed source document from the tree and its sidecars.

Rules:
* **Drive reads only.** Listing plus sidecar downloads — never a write.
* **No cloud.** Records are stored with ``file_id = "gdrive:<id>"``: they are
  never uploaded to the Files API, the original is read from Drive, and the
  text comes from the sidecar (local-model OCR). ``refuse_cloud`` keeps every
  cloud-AI enrichment path away from them.
* Utility folders (inbox, logs, duplicates) are not indexed.
* Incremental: a sidecar whose ``modified`` time is unchanged since the last
  index is not downloaded again.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date

from oncofiles.curated.contract import ContractError, nfc, parse_contract
from oncofiles.curated.drive_ops import DownloadTooLargeError, Item
from oncofiles.curated.fact_review_journal import content_sha, read_journal, read_lesion_journal
from oncofiles.curated.naming import PRECISION_KEY, PRECISION_MONTH, date_precision
from oncofiles.curated.review_codes import OTHER, codes_of
from oncofiles.curated.runner import _is_sidecar, read_readme, read_sidecar, review_override, walk
from oncofiles.models import DocumentCategory

CURATED_FILE_PREFIX = "gdrive:"
INDEX_ENGINE = "curated-sidecar"
# Bump when the index derives new data from the same sidecars (entities, facts,
# titles…): rows indexed by an older version are re-processed once (#603).
# v17: re-extraction never re-adds a date-corrected fact at its old date (#741)
# v18: lab rule parsers no longer see genetic_variant/biomarker aliases (gene vocabulary)
# v19: [chart: …] blocks never reach the lab rule parsers; #609 OCR keys in metadata
# v20: general-health lab vocabulary (migration 091, #814): new codes ESR, CHOL,
#      TRIG, BILI_DIRECT, LUC, PDW_PCT, USED_SMALL_EPI and aliases for existing ones
# v21: HCT printed as a ratio ("pomer") converts to the canonical L/L (migration 092)
# v22: the Bory layout reads "^" / arrows as the out-of-range mark, so a flagged
#      value keeps its unit and printed reference range (#899)
# v23: a lab-table row without a unit keeps the range printed right after the
#      value; a Bory result item wrapped onto the next line is read whole (#907)
# v24: curated.review_reasons (codes only) and curated.review_override (bool) are
#      kept for the dashboard (#919); no parser change, but every row must be
#      re-read once to carry them
# v25: a month-precision date (#919: YYYYMM00 name, doc_date "YYYY-MM" or
#      doc_date_precision: month) is stored as document_date NULL plus
#      doc_date_precision "month" and doc_month "YYYY-MM" in the metadata
# v26: a month-only "YYYY-MM-…" filename (a monthly note such as a conversation
#      log) is dated by month like a YYYYMM00 name; a full "YYYY-MM-DD" is not
# v27: the calculated TSAT / TIBC labels have their own codes TSAT_CALC /
#      TIBC_CALC (migration 105, #672), so one draw no longer gives two points
# v28: the sidecar's fact review journal (#1052, front-matter key fact_review)
#      is applied after the fact extraction: a re-index restores a person's
#      verifications and corrections; sidecar_sha leaves the journal line out
# v29: per-page handwriting (#1094, front-matter key handwritten_pages)
# v30: the DocumentType Transcript (a recorded visit, curated/transcript.py) is
#      category transcript, and every fact read from it is unverified with the
#      source reason spoken_transcript
# v31: the lab rule parsers read a date printed with a Roman-numeral month
#      ("Odber: 21.XI.2031", "labs 3. IV. 2032: …") as its numeric month (#1168)
# v32: the sidecar's lesion link decisions (#1108, front-matter key
#      lesion_link_review) are kept in structured_metadata.curated and
#      restored into lesion_link_reviews; sidecar_sha leaves that line out too
# v33: fact_codes gains PSA, PSA_FREE, PSA_FREE_RATIO and TESTO with their
#      aliases (migration 126, #1248): the lab rule parsers may code these
#      labels now
# v34: the DocumentType Video (rehabilitation / exercise videos,
#      curated/video.py) is category video, and no fact is ever read from it
# v35: a row's filename description leaves out an Unknown HospitalName and a
#      collision suffix (#1256 N4)
# v36: an NOÚ OKB table row reads a power-of-ten unit ("10^9/l", "10*12/l",
#      "10E 9/l"): WBC / PLT / RBC rows now keep their unit, printed range and
#      flag instead of leaving the range in the row's rest
# v37: the unit key reads every power-of-ten spelling ("x10^9/l", "10*9/l",
#      "10E 9/l", "10⁹/l", "10¹²/l") as the canonical "10^N/l" (#1362), so such
#      WBC / PLT / RBC (and other 10^N/L) facts gain their canonical value
# v38: a sidecar's ``exclude_extract`` is kept and stops the rule parsers too;
#      with CURATED_TYPED_TEXT_UNVERIFIED on, facts of a typed text source are
#      unverified ``typed_text`` (#1554)
# v39: a text source indexed as its own text reads only the descriptive keys
#      of TEXT_SOURCE_FRONT_KEYS from its front matter; engine, review state
#      and journals come from a sidecar file only
# v40: fact_codes gains TSH, FT4, FT3, ANTI_TPO, ANTI_TG, HBA1C, HBA1C_PCT, LDL
#      and HDL, GLU and CHOL gain aliases, CHOL and TRIG plausible ranges
#      (migration 153, #1645 U-031): the lab rule parsers may code these
#      labels now
# v41: DocumentType ``Admin`` has its own category ``admin`` (#1674) instead of
#      ``other``; no fact changes
# v42: a line of result pairs ("7,3 .. 6,1") no longer ends the dated lab block
#      it stands in, so the results after it keep the block's printed range
INDEX_VERSION = 42
TEXT_SOURCE_EXTS = {"md", "txt", "csv", "json"}
# The only front-matter keys read from a text source's OWN text: its date,
# the opt-out from extraction, and a request for a person's attention
# (``review_needed: true`` with its reason codes can only hold a row back,
# never clear it). Everything else in a sidecar's front matter is pipeline
# state (engine, review override, journals, classifier fields) and is read
# from a sidecar file only; a text source's own lines are its author's.
TEXT_SOURCE_FRONT_KEYS = (
    "doc_date", PRECISION_KEY, "exclude_extract", "review_needed", "review_reasons",
)  # fmt: skip
MAX_TEXT_SOURCE_BYTES = 512 * 1024
# A text source is written by a person or an app, so page markers in it are its
# own text, not our reading: with more of them than this it is ONE page.
MAX_TEXT_SOURCE_PAGES = 40
_PAGE_RE = re.compile(r"^<!-- page (\d+) -->\s*$", re.M)
_DATE_PREFIX_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})[-_]")
_FRONT_RE = re.compile(r"^---\n(.*?)\n---\n?", re.S)

# Contract DocumentType → DB category. Names match the enum except these.
_CATEGORY_ALIASES = {"treatment": DocumentCategory.CHEMO_SHEET}


# ── cloud guard ──────────────────────────────────────────────────────────

_curated_ids: set[int] = set()
# Fail closed: if the registry could not be loaded at startup, every cloud-AI
# call on a document is refused until it is (a missing id must never mean
# "not curated").
_guard_ready = True


class CuratedCloudError(RuntimeError):
    """A curated document must never be sent to a cloud model."""


def register_curated_ids(ids) -> None:
    _curated_ids.update(int(i) for i in ids)


def forget_curated_ids(ids) -> None:
    _curated_ids.difference_update(int(i) for i in ids)


def mark_guard_failed() -> None:
    global _guard_ready
    _guard_ready = False


def mark_guard_ready() -> None:
    global _guard_ready
    _guard_ready = True


def is_curated_id(document_id: int | None) -> bool:
    return document_id is not None and int(document_id) in _curated_ids


def refuse_cloud(document_id: int | None, what: str) -> None:
    """Raise before any cloud-AI call on a curated document."""
    if document_id is not None and not _guard_ready:
        raise CuratedCloudError(
            f"{what}: the curated-document guard is not loaded — cloud AI is "
            "refused for every document until it is (#603)"
        )
    if is_curated_id(document_id):
        raise CuratedCloudError(
            f"{what}: document {document_id} comes from a curated folder — "
            "its content is processed only by the local model (#562/#603)"
        )


def is_curated_file_id(file_id: str | None) -> bool:
    return bool(file_id) and file_id.startswith(CURATED_FILE_PREFIX)


# ── sidecar parsing ──────────────────────────────────────────────────────


_QUOTED_RE = re.compile(r'^"((?:[^"\\]|\\.)*)"|^\'([^\']*)\'')


def _value(raw: str):
    raw = raw.strip()
    q = _QUOTED_RE.match(raw)
    if q:  # a quoted scalar, possibly followed by "  # comment"
        if q.group(2) is not None:
            return q.group(2)
        try:
            return json.loads(q.group(0))
        except ValueError:
            return q.group(1)
    raw = re.sub(r"\s+#.*$", "", raw)
    if raw in ("", "null", "~"):
        return None
    try:
        return json.loads(raw)
    except ValueError:
        pass
    if raw.startswith("[") and raw.endswith("]"):
        return [v.strip().strip("'\"") for v in raw[1:-1].split(",") if v.strip()]
    if raw.lower() in ("true", "false"):
        return raw.lower() == "true"
    return raw.strip("'\"")


def parse_sidecar(text: str) -> tuple[dict, list[str]]:
    """Front matter (flat ``key: value`` lines) and the body split into pages."""
    front: dict = {}
    body = text
    m = _FRONT_RE.match(text)
    if m:
        body = text[m.end() :]
        for line in m.group(1).splitlines():
            if ":" not in line or line.startswith((" ", "\t", "-")):
                continue
            key, _, raw = line.partition(":")
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key.strip()):
                front[key.strip()] = _value(raw)
    return front, split_pages(body)


def split_pages(body: str) -> list[str]:
    marks = list(_PAGE_RE.finditer(body))
    if not marks:
        text = body.strip()
        return [text] if text else []
    pages = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(body)
        pages.append(body[m.end() : end].strip())
    return pages


def text_source_pages(body: str) -> list[str]:
    """The pages of a text source (``split_pages``); a text that declares more
    than ``MAX_TEXT_SOURCE_PAGES`` is one page, markers dropped."""
    pages = split_pages(body)
    if len(pages) <= MAX_TEXT_SOURCE_PAGES:
        return pages
    text = _PAGE_RE.sub("", body).strip()
    return [text] if text else []


def _iso_date(value) -> date | None:
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip()[:10])
        except ValueError:
            return None
    return None


def _filename_date(name: str) -> date | None:
    m = _DATE_PREFIX_RE.match(name)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


# A caregiver's month-only name such as "2027-03-conversation-log.md": the
# month and then a separator that does NOT start a day ("2027-03-14_…" is a day).
_DASHED_MONTH_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])[-_ ](?!\d{1,2}(?:[-_ .]|$))")


def _filename_month(name: str) -> str | None:
    """``YYYY-MM`` of a ``YYYYMM00-…`` name (month precision, #919), or of a
    month-only ``YYYY-MM-…`` name such as a monthly note (v26)."""
    token = name[:8]
    if len(name) > 8 and name[8] in "-_" and date_precision(token) == PRECISION_MONTH:
        return f"{token[:4]}-{token[4:6]}"
    m = _DASHED_MONTH_RE.match(name)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    return None


_MONTH_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])(?:-00)?$")


def _front_month(front: dict) -> str | None:
    """``YYYY-MM`` when the front matter dates the document by month (#919):
    ``doc_date: "YYYY-MM"`` (or ``YYYY-MM-00``), with or without
    ``doc_date_precision: month``."""
    value = front.get("doc_date")
    m = _MONTH_RE.match(value.strip()) if isinstance(value, str) else None
    return f"{m.group(1)}-{m.group(2)}" if m else None


def _filename_fields(name: str) -> list[str]:
    stem = name.rsplit(".", 1)[0] if "." in name else name
    return stem.split("-")


def category_for(doc_type: str) -> DocumentCategory:
    key = doc_type.strip().lower()
    if key in _CATEGORY_ALIASES:
        return _CATEGORY_ALIASES[key]
    try:
        return DocumentCategory(key)
    except ValueError:
        return DocumentCategory.OTHER


# ── records ──────────────────────────────────────────────────────────────


@dataclass
class IndexRecord:
    gdrive_id: str
    filename: str
    folder: str
    category: DocumentCategory
    mime_type: str
    size_bytes: int
    modified: str
    sidecar_id: str = ""
    sidecar_modified: str = ""
    # sha256 of the sidecar bytes this index read (#678), without the #1052
    # journal line (``fact_review_journal.content_sha``)
    sidecar_sha: str = ""
    source_md5: str = ""  # Drive md5 of the source file (#678)
    unchanged: bool = False  # sidecar not re-read; keep the stored text
    original_filename: str = ""
    document_date: date | None = None
    institution: str | None = None
    description: str | None = None
    summary: str | None = None
    tags: list[str] = field(default_factory=list)
    metadata: dict = field(default_factory=dict)
    pages: list[str] = field(default_factory=list)
    # #919: review state for the dashboard, codes and a boolean only (never the
    # reason sentences, which can quote document content, nor the override text)
    review_reasons: list[str] = field(default_factory=list)
    review_override: bool = False
    # #919: "YYYY-MM" of a month-precision date (document_date stays None)
    doc_month: str | None = None
    # v26: True while ``doc_month`` comes from the filename only (no front matter)
    month_from_filename: bool = False
    # #1052: the sidecar's fact review journal (validated entries)
    fact_review: list[dict] = field(default_factory=list)
    # #1052: a fact_review line exists but is not readable (a hand edit):
    # counted in the index stats as journal_unreadable, never ignored silently
    fact_review_unreadable: bool = False
    # #1108: the sidecar's lesion link decisions (validated entries) and
    # whether a lesion_link_review line exists but is unreadable
    lesion_link_review: list[dict] = field(default_factory=list)
    lesion_link_review_unreadable: bool = False

    @property
    def file_id(self) -> str:
        return CURATED_FILE_PREFIX + self.gdrive_id


@dataclass
class IndexScan:
    records: list[IndexRecord]
    contract_version: str
    skipped_folders: list[str]
    # the patient's birth date(s) from the README contract, ISO (never a fact date)
    birth_dates: frozenset[str] = frozenset()
    # sidecars over the size limit: never read, their documents held for review
    oversize_sidecars: int = 0


def _iso_births(contract) -> frozenset[str]:
    return frozenset(f"{b[:4]}-{b[4:6]}-{b[6:8]}" for b in contract.birth_dates if len(b) == 8)


def readme_birth_dates(drive, root_id: str) -> frozenset[str]:
    """Read only the README contract of a curated root: the patient's birth
    date(s), ISO. Drive is only read. Raises ContractError without a README."""
    return _iso_births(read_contract(drive, root_id))


def read_contract(drive, root_id: str):
    """The parsed README contract of a curated root (Drive is only read).
    Raises ContractError without a README."""
    root = drive.list_children(root_id)
    readme = next((i for i in root if not i.is_folder and nfc(i.name) == "README.md"), None)
    if readme is None:
        raise ContractError("no README.md in the curated root")
    return parse_contract(read_readme(drive, readme))


# metadata key of a row whose sidecar was over the size limit and never read
SIDECAR_TOO_LARGE_KEY = "sidecar_too_large"


def _sidecar_bytes(drive, side: Item) -> bytes | None:
    """A sidecar's bytes, or None when it is over the size limit (never read)."""
    try:
        return read_sidecar(drive, side)
    except DownloadTooLargeError:
        return None


def _hold_oversize(rec: IndexRecord) -> None:
    """A document whose sidecar is over the size limit: indexed from its file
    name only (no page text, no facts) and held for a person. The stored
    sidecar ``modified`` keeps later indexes from looking at it again until
    the file changes."""
    rec.metadata = {"review_needed": True, SIDECAR_TOO_LARGE_KEY: True}
    rec.review_reasons = [OTHER]


def _text_source(drive, item: Item) -> str:
    """A text source's own text; empty when the file turns out larger than its
    listed size said (the limit holds while reading too)."""
    try:
        data = drive.download_capped(
            item.id, max_bytes=MAX_TEXT_SOURCE_BYTES, listed_size=item.size
        )
    except DownloadTooLargeError:
        return ""
    return data.decode("utf-8", errors="replace")


def _record(folder: str, category: DocumentCategory, item: Item) -> IndexRecord:
    fields = _filename_fields(item.name)
    return IndexRecord(
        gdrive_id=item.id,
        filename=nfc(item.name),
        folder=folder,
        category=category,
        mime_type=item.mime or "application/octet-stream",
        size_bytes=item.size,
        modified=item.modified,
        source_md5=item.md5,
        original_filename=nfc(item.name),
        document_date=_filename_date(item.name),
        doc_month=_filename_month(nfc(item.name)),
        month_from_filename=_filename_month(nfc(item.name)) is not None,
        institution=fields[2] if len(fields) >= 6 and fields[2] != "Unknown" else None,
        description=_filename_description(fields),
    )


_COLLISION_SUFFIX_RE = re.compile(r"^\d{2}$")


def _filename_description(fields: list[str]) -> str | None:
    """The description a filed name gives a row without a sidecar summary
    (#1256 N4): the HospitalName and Subject fields (index five on) without
    an ``Unknown`` field and without a trailing collision suffix (``-02``, a
    Subject always starts with a letter); None when nothing is left."""
    tail = fields[5:]
    if len(tail) > 1 and _COLLISION_SUFFIX_RE.match(tail[-1]):
        tail = tail[:-1]
    kept = [f for f in tail if f and f != "Unknown"]
    return "-".join(kept) or None


def _apply_sidecar(rec: IndexRecord, front: dict, pages: list[str], text: str = "") -> None:
    rec.pages = pages
    day = _iso_date(front.get("doc_date"))
    month = _front_month(front)
    if day is not None and front.get(PRECISION_KEY) != PRECISION_MONTH:
        rec.document_date, rec.doc_month = day, None  # a printed day wins
        rec.month_from_filename = False
    elif month is not None:
        rec.document_date, rec.doc_month = None, month
        rec.month_from_filename = False
    elif front.get(PRECISION_KEY) == PRECISION_MONTH and day is not None:
        rec.document_date, rec.doc_month = None, day.isoformat()[:7]
        rec.month_from_filename = False
    if not rec.institution and front.get("institution") not in (None, "Unknown"):
        rec.institution = str(front["institution"])
    summary = front.get("summary")
    rec.summary = summary if isinstance(summary, str) and summary.strip() else None
    if rec.summary:
        rec.description = rec.summary[:300]
    if front.get("original_filename"):
        rec.original_filename = str(front["original_filename"])
    diagnoses = front.get("diagnoses") if isinstance(front.get("diagnoses"), list) else []
    rec.tags = [str(d) for d in diagnoses] + [rec.category.value]
    keep = (
        "doctor", "hospital_unit", "diagnoses", "language", "pages", "handwritten",
        "extraction", "ocr_engine", "review_needed", "doc_date_source", "reviewed_by",
        "flags", "near_duplicate_of",
        # #609 (optional; absent on sidecars read before it)
        "ocr_version", "rotation", "rotation_source", "has_chart", "rotated_region",
        # per-page handwriting (optional; a sidecar without it is handwritten as a whole)
        "handwritten_pages",
        # #926 (optional): verified date evidence, dropped classifier fields, summary origin
        "date_evidence", "metadata_unverified", "summary_source",
        # a list export filed by its printed export stamp (optional; absent = clinical)
        "doc_date_kind",
        # #1353 (videos, optional): the recording's wall-clock start and the
        # state of its local speech-to-text (metadata only, never a fact)
        "recorded_at", "recorded_at_source", "audio_transcript",
        # #1554: the settable opt-out; no rule parser and no model reads the
        # document (llm_input.exclude_extract_set)
        "exclude_extract",
    )  # fmt: skip
    rec.metadata = {k: front[k] for k in keep if k in front and front[k] not in (None, "")}
    rec.review_reasons = codes_of(front.get("review_reasons"))
    # an ACTIVE #900 override: non-empty and not parked by a failed hard check
    rec.review_override = bool(text) and review_override(text) is not None
    rec.fact_review, rec.fact_review_unreadable = read_journal(text) if text else ([], False)
    rec.lesion_link_review, rec.lesion_link_review_unreadable = (
        read_lesion_journal(text) if text else ([], False)
    )


def scan(
    drive, root_id: str, *, known: dict[str, str] | None = None,
    known_md5: dict[str, str] | None = None,
) -> IndexScan:  # fmt: skip
    """Walk the curated tree (reads only) and build one record per filed source.

    ``known`` maps source Drive id → sidecar ``modified`` stored at the last
    index; those sidecars are not downloaded again — unless ``known_md5`` shows
    the source file itself changed since (#678): then the record is re-read, so
    a re-read result keyed to the old source is void and its promotions revert.
    """
    known = known or {}
    known_md5 = known_md5 or {}

    def same_source(item) -> bool:
        old = known_md5.get(item.id)
        return not old or not item.md5 or old == item.md5

    tree = walk(drive, root_id)
    readme = next((i for i in tree.root_files if nfc(i.name) == "README.md"), None)
    if readme is None:
        raise ContractError("no README.md in the curated root")
    contract = parse_contract(read_readme(drive, readme))
    records: list[IndexRecord] = []
    skipped: list[str] = []
    oversize = 0
    for folder, doc_type in contract.folders.items():
        if doc_type is None:  # inbox, logs, duplicates
            skipped.append(folder)
            continue
        if folder not in tree.folders:
            continue
        category = category_for(doc_type)
        items = list(tree.files.get(folder, []))
        for sub in tree.subfolders.get(folder, []):  # e.g. a book chapter of scans
            children = drive.list_children(sub.id)
            tree.budget.listed(len(children))  # the walk's limits cover these too
            items += [c for c in children if not c.is_folder]
        names = {nfc(i.name) for i in items}
        by_name = {nfc(i.name): i for i in items}
        for item in items:
            name = nfc(item.name)
            if name.startswith(".") or _is_sidecar(name, names):
                continue
            rec = _record(folder, category, item)
            side = by_name.get(name + ".md") or by_name.get(name + ".gdoc.md")
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if side is not None:
                rec.sidecar_id, rec.sidecar_modified = side.id, side.modified
                if known.get(item.id) == side.modified and same_source(item):
                    rec.unchanged = True
                elif (raw := _sidecar_bytes(drive, side)) is None:
                    _hold_oversize(rec)
                    oversize += 1
                else:
                    rec.sidecar_sha = content_sha(raw)
                    side_text = raw.decode("utf-8", errors="replace")
                    front, pages = parse_sidecar(side_text)
                    _apply_sidecar(rec, front, pages, side_text)
            elif ext in TEXT_SOURCE_EXTS and item.size <= MAX_TEXT_SOURCE_BYTES:
                # A text source (notes, timelines) is its own text; no sidecar.
                rec.sidecar_modified = item.modified
                if known.get(item.id) == item.modified:
                    rec.unchanged = True
                else:
                    text = _text_source(drive, item)
                    front, _ = parse_sidecar(text)
                    pages = text_source_pages(_FRONT_RE.sub("", text, count=1))
                    own = {k: front[k] for k in TEXT_SOURCE_FRONT_KEYS if k in front}
                    # no sidecar text: no journal and no override is read
                    _apply_sidecar(rec, own, pages)
                    rec.metadata["text_source"] = True
            if rec.doc_month:
                # #919: month precision: no fake day in document_date (facts,
                # timeline and lab dating read it as a day), the month as metadata
                rec.document_date = None
                rec.metadata[PRECISION_KEY] = PRECISION_MONTH
                rec.metadata["doc_month"] = rec.doc_month
                if rec.month_from_filename:
                    # v26: the month is the filename's, never a printed date;
                    # the index only reads it, nothing is ever renamed for it
                    rec.metadata.setdefault("doc_date_source", "filename")
            records.append(rec)
    return IndexScan(records, contract.version, skipped, _iso_births(contract), oversize)

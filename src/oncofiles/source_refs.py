"""One channel-independent source reference (#1051, epic #1052).

Every verifiable item an answer cites (a fact, a timeline row, a document)
is described by ONE dict, built here and nowhere else, and every channel
renders it: the MCP tools (``source`` / ``sources`` keys), the dashboard
chat chips and inline references, the reopened chat history and the Signal
source lines.

``build(...)`` is pure (no I/O). Its keys, always present (None when unknown):

* ``document_id``: the cited document (None only for a timeline row whose
  document is unknown);
* ``fact_id``: the stable fact id (``clinical_records.fhir_id``, #726) when
  the source is a fact; computed ids come from ``fact_identity`` through the
  DB helpers, never invented here;
* ``page``, ``evidence``: as stored;
* ``title``: a short title from the documents row, or None. Never a file name
  and never a title holding a name token of the patient (``safe_title``);
* ``label``: ``{"sk", "en"}`` chip label (the category label, else the safe
  title, else "Dokument" / "Document"; ``doc_label``);
* ``category``;
* ``date``, ``date_kind`` (document | sample | planned | event),
  ``date_precision`` (day | month | range);
* ``verification``, ``verification_label`` (``fact_labels``); a visit
  transcript (category ``transcript``, speech to text) is never a printed
  record, so whatever is cited from it is ``unverified`` unless a person
  verified or corrected it (``spoken_verification``);
* ``drive_url``: the user's own Drive copy, only for a Drive-backed row
  (``gdrive_id`` or a ``gdrive:`` file id); None for a ``holding:`` row and
  for anything else;
* ``dashboard_url``: the dashboard deep link ``/dashboard#doc=<id>[&page=<n>]``
  (``dashboard_url``). The fragment never reaches a server log; the page
  opens under the normal sign-in and the #867 ACL (the same 404 for a
  foreign and an unknown id). Ids only: no patient data, no token, no slug
  (a slug may carry a name), no tracking parameter.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any

DASHBOARD_URL = "https://oncofiles.com/dashboard"
DEMO_URL = "https://oncofiles.com/demo"
GDRIVE_FILE_URL = "https://drive.google.com/file/d/{}/view"
SOURCE_KEYS = (
    "document_id", "fact_id", "page", "evidence", "title", "label", "category", "date",
    "date_kind", "date_precision", "verification", "verification_label", "drive_url",
    "dashboard_url",
)  # fmt: skip
DATE_KINDS = ("document", "sample", "planned", "event")
DATE_PRECISIONS = ("day", "month", "range")
TITLE_MAX = 60
EVIDENCE_MAX = 400

_DRIVE_ID = re.compile(r"^[A-Za-z0-9_-]{10,200}$")
_FILE_EXT = re.compile(r"\.[A-Za-z0-9]{2,4}$")
_MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_GENERIC_CATEGORIES = frozenset({"", "other", "unknown"})
_FALLBACK_LABEL = {"sk": "Dokument", "en": "Document"}
# Speech to text (curated ``Transcript``, ``curated/transcript.py``)
SPOKEN_CATEGORIES = frozenset({"transcript"})
_HUMAN_VERIFICATIONS = frozenset({"verified", "corrected"})


def spoken_verification(category, verification: str | None) -> str | None:
    """``unverified`` for anything cited from a visit transcript unless a
    person verified or corrected it; any other category keeps ``verification``."""
    if str(category or "") in SPOKEN_CATEGORIES and verification not in _HUMAN_VERIFICATIONS:
        return "unverified"
    return verification


# ── links ──


def _positive_int(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


# #1588: the play cell (the anonymous demo MCP) serves one invented patient, whose
# documents open on the public demo page, never behind the sign-in. Its lifespan
# turns this on for the whole process; production never does.
_demo_links = False


def set_demo_links(on: bool) -> None:
    """Process-wide: every ``dashboard_url`` points at the public demo page.
    Only ``play_server.play_lifespan`` calls it."""
    global _demo_links
    _demo_links = bool(on)


def dashboard_url(document_id, page=None, *, demo: bool = False) -> str | None:
    """The deep link of one document (``#doc=<id>``, plus ``&page=<n>``)."""
    did = _positive_int(document_id)
    if did is None:
        return None
    url = f"{DEMO_URL if demo or _demo_links else DASHBOARD_URL}#doc={did}"
    pg = _positive_int(page)
    return f"{url}&page={pg}" if pg else url


def drive_url(gdrive_id: str | None = None, file_id: str | None = None) -> str | None:
    """The Drive view link of a Drive-backed row, else None. A ``holding:``
    row (a trial's encrypted copy, #950) has none, whatever else it holds."""
    fid = str(file_id or "")
    if fid.startswith("holding:"):
        return None
    candidate = gdrive_id or (fid[len("gdrive:") :] if fid.startswith("gdrive:") else None)
    if not candidate or not _DRIVE_ID.match(str(candidate)):
        return None
    return GDRIVE_FILE_URL.format(candidate)


# ── titles (the #1050 chip label, one implementation) ──


def name_tokens(*names: str) -> set[str]:
    """Folded name tokens of these names (the chat router's own rule)."""
    from oncofiles.chat import router

    return router.name_tokens(*names)


def safe_title(title, patient_tokens: Iterable[str] = ()) -> str | None:
    """A short document title for a chip or a source line, or None: never one
    holding a name token of this patient (a filename-like title often carries
    it), never a file name (an extension) and never a long one."""
    if not isinstance(title, str):
        return None
    title = " ".join(title.split())
    if not title or len(title) > TITLE_MAX or _FILE_EXT.search(title):
        return None
    tokens = set(patient_tokens or ())
    if tokens:
        from oncofiles.chat import router

        if any(router._matches(w, tokens) for w in router.name_tokens(title)):
            return None
    return title


# #1645 U-036: the ONE per-document label of each category (singular), shared
# by every user-facing label: the dashboard list, chat chips, the visit brief,
# exercise sources, the /s page and MCP source_ref.label. The vocab labels
# (plural) are group headings only.
DOCUMENT_LABELS: dict[str, tuple[str, str]] = {
    "labs": ("Laboratórne výsledky", "Lab results"),
    "report": ("Lekárska správa", "Medical report"),
    "imaging": ("Zobrazovacie vyšetrenie", "Imaging"),
    "pathology": ("Patológia", "Pathology"),
    "genetics": ("Genetické vyšetrenie", "Genetic test"),
    "hereditary_genetics": ("Dedičná genetika", "Hereditary genetics"),
    "surgery": ("Operácia", "Surgery"),
    "surgical_report": ("Operačný protokol", "Surgical report"),
    "consultation": ("Konzultácia", "Consultation"),
    "prescription": ("Recept", "Prescription"),
    "referral": ("Odporúčanie", "Referral"),
    "discharge": ("Prepúšťacia správa", "Discharge summary"),
    "discharge_summary": ("Prepúšťacia správa", "Discharge summary"),
    "chemo_sheet": ("Chemoterapia", "Chemotherapy"),
    "reference": ("Referenčný materiál", "Reference"),
    "advocate": ("Poznámky", "Notes"),
    "vaccination": ("Očkovanie", "Vaccination"),
    "dental": ("Zubný záznam", "Dental record"),
    "preventive": ("Preventívna prehliadka", "Preventive check-up"),
    "transcript": ("Prepis návštevy", "Visit transcript"),
    "video": ("Video (cvičenia, rehabilitácia)", "Video (exercises, rehabilitation)"),
    "admin": ("Administratívny doklad", "Administrative document"),
    "other": ("Iné", "Other"),
}


def document_label(category: str | None) -> dict | None:
    """``{"sk", "en"}`` per-document label of a category, or None."""
    pair = DOCUMENT_LABELS.get(str(category or ""))
    return {"sk": pair[0], "en": pair[1]} if pair else None


def doc_label(row: dict | None, patient_tokens: Iterable[str] = ()) -> tuple[str, str]:
    """(SK, EN) label of a cited document: the category's per-document label
    (``DOCUMENT_LABELS``), else a short title from its metadata (no patient
    name, no file name), else "Dokument" / "Document". Never the raw filename."""
    if not row:
        return _FALLBACK_LABEL["sk"], _FALLBACK_LABEL["en"]
    category = str(row.get("category") or "")
    if category not in _GENERIC_CATEGORIES and category in DOCUMENT_LABELS:
        return DOCUMENT_LABELS[category]
    title = safe_title(row.get("title"), patient_tokens)
    if title:
        return title, title
    if category == "other":
        return DOCUMENT_LABELS["other"]
    return _FALLBACK_LABEL["sk"], _FALLBACK_LABEL["en"]


# ── dates ──


def _meta(value) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value:
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def document_date(row: dict | None) -> tuple[str | None, str | None]:
    """(date, precision) of a documents row: its day, else the #919 month
    (``YYYY-MM``, precision ``month``) of a curated row dated by month only."""
    if not row:
        return None, None
    day = row.get("document_date")
    if day:
        return str(day)[:10], "day"
    from oncofiles import document_stage

    month = document_stage.document_month(
        row.get("file_id"), row.get("structured_metadata"), row.get("filename")
    )
    if isinstance(month, str) and _MONTH.match(month):
        return month, "month"
    return None, None


def _precision(date: str | None, precision: str | None) -> str | None:
    if date is None:
        return None
    if precision in DATE_PRECISIONS:
        return precision
    return "month" if _MONTH.match(str(date)) else "day"


# ── the builder ──


def build(
    document: dict | None = None,
    *,
    document_id: int | None = None,
    fact_id: str | None = None,
    page: int | None = None,
    evidence: str | None = None,
    date: str | None = None,
    date_kind: str | None = None,
    date_precision: str | None = None,
    verification: str | None = None,
    verification_label: dict | None = None,
    extracted_by: str | None = None,
    reviewed_by: str | None = None,
    patient_tokens: Iterable[str] = (),
    demo: bool = False,
) -> dict:
    """One SourceRef (see the module docstring). ``document`` is the documents
    row (id, title, filename, category, document_date, gdrive_id, file_id,
    structured_metadata; any may be missing). ``date`` without ``date_kind``
    is a sample date; no ``date`` takes the document date (kind ``document``).
    ``reviewed_by`` is the fact row's ``updated_by``: the channel of a
    verified / corrected state (#1388, ``fact_labels.review_channel``)."""
    from oncofiles.fact_labels import verification_label as _vlabel

    doc = document or {}
    did = _positive_int(document_id) or _positive_int(doc.get("id"))
    pg = _positive_int(page)
    if date:
        when = str(date)[:25]
        kind = date_kind if date_kind in DATE_KINDS else "sample"
        precision = _precision(when, date_precision)
    else:
        when, precision = document_date(doc) if doc else (None, None)
        kind = "document" if when else None
    sk, en = doc_label(doc, patient_tokens) if doc else (None, None)
    spoken = spoken_verification(doc.get("category"), verification) if doc else verification
    if spoken != verification:  # a visit transcript: never a printed record
        verification, verification_label = spoken, None
    vlabel = verification_label if isinstance(verification_label, dict) else None
    if vlabel is None and verification:
        vlabel = _vlabel(verification, extracted_by, reviewed_by)
    ev = str(evidence)[:EVIDENCE_MAX] if isinstance(evidence, str) and evidence else None
    return {
        "document_id": did,
        "fact_id": str(fact_id) if fact_id else None,
        "page": pg,
        "evidence": ev,
        "title": safe_title(doc.get("title"), patient_tokens) if doc else None,
        "label": {"sk": sk, "en": en} if sk else None,
        "category": doc.get("category") or None,
        "date": when,
        "date_kind": kind,
        "date_precision": precision,
        "verification": verification or None,
        "verification_label": vlabel,
        "drive_url": drive_url(doc.get("gdrive_id"), doc.get("file_id")) if doc else None,
        "dashboard_url": dashboard_url(did, pg, demo=demo),
    }


def link(ref: dict | None) -> str | None:
    """The one link a text channel shows for a source: the dashboard deep
    link, else the Drive link."""
    if not isinstance(ref, dict):
        return None
    return ref.get("dashboard_url") or ref.get("drive_url")


def clean(ref: Any) -> dict | None:
    """A SourceRef reduced to its known keys (for a channel that got one from
    elsewhere); None for anything that is not a dict."""
    if not isinstance(ref, dict):
        return None
    return {k: ref.get(k) for k in SOURCE_KEYS}


# ── I/O helpers (the builder above stays pure) ──


async def patient_tokens(db, patient_id: str) -> set[str]:
    """Folded name tokens of THIS patient (display name, context name, chart
    name): a document title holding one is never used as a source title."""
    from oncofiles import patient_context

    try:
        patient = await db.get_patient(patient_id)
    except Exception:  # noqa: BLE001 - names only narrow the titles shown
        patient = None
    try:
        await patient_context.ensure_loaded(db, patient_id)
        ctx = patient_context.get_context(patient_id)
    except Exception:  # noqa: BLE001
        ctx = {}
    display = getattr(patient, "display_name", "") if patient else ""
    return name_tokens(
        display or "", str(ctx.get("name") or ""), str(ctx.get("medical_record_name") or "")
    )


async def document_rows(db, patient_id: str, document_ids: Iterable) -> dict[int, dict]:
    """``{id: documents row}`` of THIS patient's live documents (one query);
    a foreign or unknown id is simply missing."""
    ids = sorted({d for d in document_ids if _positive_int(d)})
    if not ids:
        return {}
    rows = await db.source_document_rows(patient_id=patient_id, document_ids=ids)
    return {r["id"]: r for r in rows}

"""Document management tools."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
from collections import Counter

from fastmcp import Context

from oncofiles.config import DOC_QUERY_LIMIT
from oncofiles.filename_parser import parse_filename
from oncofiles.files_api import drive_only_file_id, name_len
from oncofiles.gdrive_folders import (
    ensure_folder_structure,
    ensure_year_month_folder,
    resolve_category_folder,
)
from oncofiles.models import Document, DocumentCategory, SearchQuery
from oncofiles.search_match import has_word, whole_word, word_starts
from oncofiles.tools._helpers import (
    _clamp_limit,
    _cloud_ai_disabled_response,
    _doc_to_dict,
    _gdrive_url,
    _get_db,
    _get_files,
    _get_gdrive,
    _get_patient_id,
    _parse_date,
    _resolve_patient_id,
)

logger = logging.getLogger(__name__)

MAX_UPLOAD_SIZE = 100 * 1024 * 1024  # 100 MB


async def _get_doc_owned(db, doc_id: int, pid: str | None = None) -> Document | None:
    """Fetch a document by integer ID with patient ownership check.

    Returns None if the document doesn't exist or belongs to a different patient.
    This prevents cross-patient data leaks via enumerable integer IDs.

    ``pid`` may be passed explicitly by callers that already resolved it via
    ``_resolve_patient_id`` (Option A, #429). When omitted, falls back to the
    middleware-resolved ContextVar — preserves stdio + single-patient bearer
    flows.
    """
    if pid is None:
        pid = _get_patient_id()
    # get_document is patient-scoped at the SQL layer (#499/#516). The
    # explicit ownership check is redundant but kept as defence-in-depth
    # (it short-circuits before the SELECT and gives the same None result).
    if not await db.check_document_ownership(doc_id, pid):
        return None
    return await db.get_document(doc_id, patient_id=pid)


async def upload_document(
    ctx: Context,
    content: str,
    filename: str,
    mime_type: str = "application/pdf",
    patient_slug: str | None = None,
) -> str:
    """Upload a medical document to persistent storage.

    A filename in the standard convention is parsed into its fields:
    YYYYMMDD_PatientName_Institution_Category_DescriptionEN.ext
    (e.g. 20260227_PatientName_NOU_Labs_BloodResultsBeforeCycle2.pdf)

    Legacy formats (space+dash, underscore-separated) are also accepted and
    auto-parsed. Separators: underscores only. Description: English, CamelCase.

    Args:
        content: Base64-encoded file content.
        filename: Document filename in standard or legacy format.
        mime_type: MIME type of the document.
        patient_slug: Optional — explicit patient slug (#429).
    """
    import base64
    import binascii

    # #618/#777: with cloud AI off the Files API is never called. The document
    # is stored Drive-only (file_id "gdrive:<id>") in the patient's own Drive
    # folder when one is connected; otherwise refused before any write.
    disabled = _cloud_ai_disabled_response()

    if len(content) > MAX_UPLOAD_SIZE * 4 // 3 + 4:
        return json.dumps({"error": "file_too_large"})

    try:
        file_bytes = base64.b64decode(content)
    except binascii.Error:
        return json.dumps({"error": "invalid_base64"})

    if len(file_bytes) > MAX_UPLOAD_SIZE:
        return json.dumps({"error": "file_too_large"})

    # #508: sanitize at the upload boundary so DB rows, GDrive uploads, and the
    # parser all see the safe value. Never trust caller-supplied path-like
    # filenames downstream (../, leading dots, control chars, embedded /).
    # #1618: the dashboard upload's checks (dashboard_upload.check_file, which
    # sanitizes too): allowed extension, content matching it, raw genotype
    # exports refused; the mime type comes from the extension, never from
    # the caller.
    from oncofiles.dashboard_upload import check_file

    checked = check_file(filename, file_bytes)
    if isinstance(checked, str):
        return json.dumps({"error": checked})
    safe_filename, mime_type = checked
    if safe_filename != filename:
        await ctx.info("Sanitized upload filename")
    filename = safe_filename

    db = _get_db(ctx)
    files = _get_files(ctx)
    patient_id = await _resolve_patient_id(patient_slug, ctx)

    # FUP: check document limit per patient
    from oncofiles.config import MAX_DOCUMENTS_PER_PATIENT

    doc_count = await db.count_documents(patient_id=patient_id)
    if doc_count >= MAX_DOCUMENTS_PER_PATIENT:
        return json.dumps(
            {
                "error": "document_limit",
                "current_count": doc_count,
                "limit": MAX_DOCUMENTS_PER_PATIENT,
            }
        )

    drive = None  # (gdrive client, uploaded metadata) on the Drive-only path
    if disabled is not None:
        drive = await _upload_drive_only(
            ctx.info, db, file_bytes, filename, mime_type, patient_id=patient_id, disabled=disabled
        )
        if isinstance(drive, str):
            return drive  # refused or failed: nothing stored
        file_id = drive_only_file_id(drive[1]["id"])
        stored_mime, stored_size = mime_type, len(file_bytes)
    else:
        # Upload to Files API
        await ctx.info(f"Uploading {filename} ({len(file_bytes)} bytes)...")
        try:
            metadata = files.upload(io.BytesIO(file_bytes), filename, mime_type)
        except Exception:
            logger.exception("Files API upload failed for %s", name_len(filename))
            return json.dumps({"error": "upload_failed"})
        file_id = metadata.id
        stored_mime, stored_size = metadata.mime_type, metadata.size_bytes

    # Parse filename for structured metadata
    parsed = parse_filename(filename, patient_id=patient_id)

    # Check for existing active document with the same filename (re-upload / new version)
    existing = await db.get_active_document_by_filename(filename, patient_id=patient_id)
    version = 1
    previous_version_id = None
    if existing:
        version = existing.version + 1
        previous_version_id = existing.id
        await db.delete_document(existing.id)
        await ctx.info(
            f"Superseded version {existing.version} (doc #{existing.id}) → new version {version}"
        )

    doc = await _insert_upload_row(
        db,
        file_id=file_id,
        filename=filename,
        stored_mime=stored_mime,
        stored_size=stored_size,
        patient_id=patient_id,
        drive=drive,
        parsed=parsed,
        version=version,
        previous_version_id=previous_version_id,
    )

    gdrive_id = drive[1]["id"] if drive is not None else None
    # Auto-sync to GDrive if available (Files API path only)
    if drive is None and (gdrive := await _get_gdrive(ctx)):
        try:
            folder_id = ctx.request_context.lifespan_context.get("gdrive_folder_id")
            if folder_id:
                folder_map = await asyncio.to_thread(ensure_folder_structure, gdrive, folder_id)
                cat_folder = resolve_category_folder(folder_map, doc.category.value, folder_id)
                target_folder = cat_folder
                if doc.document_date:
                    date_str = doc.document_date.isoformat()
                    target_folder = await asyncio.to_thread(
                        ensure_year_month_folder, gdrive, cat_folder, date_str
                    )
                uploaded = await asyncio.to_thread(
                    gdrive.upload,
                    filename=doc.filename,
                    content_bytes=file_bytes,
                    mime_type=doc.mime_type,
                    folder_id=target_folder,
                    app_properties={"oncofiles_id": str(doc.id)},
                )
                gdrive_id = uploaded["id"]
                modified_time = uploaded.get("modifiedTime", "")
                await db.update_gdrive_id(doc.id, gdrive_id, modified_time)
        except Exception:
            logger.warning(
                "upload_document: GDrive auto-sync failed for doc %d %s — continuing",
                doc.id,
                name_len(doc.filename),
                exc_info=True,
            )

    result = {
        "id": doc.id,
        "file_id": doc.file_id,
        "filename": doc.filename,
        "document_date": doc.document_date.isoformat() if doc.document_date else None,
        "institution": doc.institution,
        "category": doc.category.value,
        "version": doc.version,
        "gdrive_url": _gdrive_url(gdrive_id),
    }
    if drive is not None:
        result["storage"] = "drive_only"
    if doc.previous_version_id:
        result["previous_version_id"] = doc.previous_version_id
    return json.dumps(result)


async def _upload_drive_only(
    info,
    db,
    file_bytes: bytes,
    filename: str,
    mime_type: str,
    *,
    patient_id: str,
    disabled: str,
    failure_kind: list[str] | None = None,
):
    """Put the bytes of ``upload_document`` into Drive while cloud AI is off (#777).

    Drive is then the only copy: the caller registers the row Drive-only
    (``gdrive:<id>``), exactly like a Drive sync import. It uses the resolved
    patient's own Drive client and folder, never the caller's. Returns
    ``(gdrive, uploaded)``, or a JSON error string when nothing was stored: no
    Drive connected, or the upload failed (a curated folder is write-blocked).
    ``info``: an async progress callback (the MCP ``ctx.info``) or None.
    ``failure_kind``: when given, a failed upload appends the exception class
    name to it (the dashboard's per-file code); the JSON never carries it
    (#1415: a tool answer holds a closed code only).
    """
    from oncofiles.server import _create_patient_clients

    clients = await _create_patient_clients(db, patient_id)
    if not clients or clients[0] is None or not clients[3]:
        err = json.loads(disabled)
        err["detail"] = (
            "Documents are stored only in Google Drive while cloud AI is off; "
            "connect Google Drive for this patient to upload."
        )
        return json.dumps(err)
    gdrive, folder_id = clients[0], clients[3]

    parsed = parse_filename(filename, patient_id=patient_id)
    if info is not None:
        await info(f"Uploading {filename} ({len(file_bytes)} bytes) to Google Drive...")
    try:
        folder_map = await asyncio.to_thread(ensure_folder_structure, gdrive, folder_id)
        target_folder = resolve_category_folder(folder_map, parsed.category.value, folder_id)
        if parsed.document_date:
            target_folder = await asyncio.to_thread(
                ensure_year_month_folder, gdrive, target_folder, parsed.document_date.isoformat()
            )
        uploaded = await asyncio.to_thread(
            gdrive.upload,
            filename=filename,
            content_bytes=file_bytes,
            mime_type=mime_type,
            folder_id=target_folder,
        )
    except Exception as exc:
        logger.warning(
            "upload_document: Drive-only upload failed for %s — %s",
            name_len(filename),
            type(exc).__name__,
        )
        if failure_kind is not None:
            failure_kind.append(type(exc).__name__)
        return json.dumps({"error": "drive_failed"})
    return gdrive, uploaded


async def _insert_upload_row(
    db,
    *,
    file_id: str,
    filename: str,
    stored_mime: str,
    stored_size: int,
    patient_id: str,
    drive,
    parsed,
    version: int = 1,
    previous_version_id: int | None = None,
) -> Document:
    """Insert the row of a new upload; for a Drive-only upload (#777) also mark
    it ``drive_sync``, register it in the cloud refusal and tag the Drive file."""
    doc = Document(
        file_id=file_id,
        filename=filename,
        original_filename=filename,
        document_date=parsed.document_date,
        institution=parsed.institution,
        category=parsed.category,
        description=parsed.description,
        mime_type=stored_mime,
        size_bytes=stored_size,
        version=version,
        previous_version_id=previous_version_id,
    )
    if drive is not None:
        from oncofiles.sync import _parse_gdrive_time

        doc.gdrive_id = drive[1]["id"]
        doc.gdrive_modified_time = _parse_gdrive_time(drive[1].get("modifiedTime", ""))
        doc.sync_state = "synced"

    doc = await db.insert_document(doc, patient_id=patient_id)

    if drive is not None:
        from oncofiles.files_api import DRIVE_SYNC_SOURCE
        from oncofiles.sync import _register_drive_only

        gdrive, gdrive_id = drive[0], drive[1]["id"]
        await db.update_structured_metadata(doc.id, json.dumps({"source": DRIVE_SYNC_SOURCE}))
        _register_drive_only(doc.id)
        try:
            await asyncio.to_thread(
                gdrive.set_app_properties, gdrive_id, {"oncofiles_id": str(doc.id)}
            )
        except Exception:
            logger.warning("upload_document: failed to set appProperties on %s", gdrive_id)
    return doc


async def store_drive_only_upload(
    db, file_bytes: bytes, filename: str, mime_type: str, *, patient_id: str
) -> dict:
    """The dashboard upload (#921) for a NON-curated patient: the #777 Drive-only path.

    The bytes go into the patient's own Drive folder (category / month folder,
    as ``upload_document`` files them) and the row is Drive-only, whatever the
    cloud setting: the browser path never sends document bytes to a cloud
    API. ``filename`` is already sanitised and free among the patient's active
    documents (the caller picks a suffix), so nothing is superseded here.
    Returns ``{"status": "uploaded", "name", "document_id"}`` or
    ``{"status": "failed", "code"}``; logs carry sizes and a name length only.
    """
    refused = json.dumps({"error": "drive_upload_refused"})
    kinds: list[str] = []
    drive = await _upload_drive_only(
        None,
        db,
        file_bytes,
        filename,
        mime_type,
        patient_id=patient_id,
        disabled=refused,
        failure_kind=kinds,
    )
    if isinstance(drive, str):
        err = json.loads(drive)
        code = "no_drive" if "detail" in err else (kinds[0] if kinds else "drive_upload_failed")
        return {"status": "failed", "code": code}
    parsed = parse_filename(filename, patient_id=patient_id)
    doc = await _insert_upload_row(
        db,
        file_id=drive_only_file_id(drive[1]["id"]),
        filename=filename,
        stored_mime=mime_type,
        stored_size=len(file_bytes),
        patient_id=patient_id,
        drive=drive,
        parsed=parsed,
    )
    return {"status": "uploaded", "name": doc.filename, "document_id": doc.id}


async def list_documents(
    ctx: Context,
    limit: int = 50,
    offset: int = 0,
    patient_slug: str | None = None,
) -> str:
    """List all stored medical documents with metadata.

    Returns documents ordered by date (newest first).

    Args:
        limit: Maximum results to return.
        offset: Skip this many results (for pagination).
        patient_slug: Optional — explicit patient slug (e.g. 'jana-testova'). Required
            in stateless HTTP contexts (Claude.ai connector, ChatGPT) where
            select_patient() state does not persist across tool calls (#429).

    Returns ``documents`` plus paging fields: ``total`` is the number of
    documents RETURNED in this answer (kept for compatibility, not the
    patient's total); ``total_matches`` is how many documents the patient has
    in all; ``has_more`` says whether more exist after this page and
    ``next_offset`` is the ``offset`` for the next page (null when none).
    """
    db = _get_db(ctx)
    pid = await _resolve_patient_id(patient_slug, ctx)
    docs = await db.list_documents(limit=limit, offset=offset, patient_id=pid)
    total_matches = await db.count_documents(patient_id=pid)
    return json.dumps(
        {
            "documents": [_doc_to_dict(d) for d in docs],
            "total": len(docs),
            **page_info(offset, limit, total_matches),
        }
    )


def page_info(offset: int, limit: int, total_matches: int) -> dict:
    """Paging fields of a list answer (#1256 N1): ``total_matches`` (every
    match before limit / offset), ``has_more`` and ``next_offset`` (the offset
    of the next page, None when this page reaches the end)."""
    end = max(0, offset) + max(0, limit)
    has_more = limit > 0 and end < total_matches
    return {
        "total_matches": total_matches,
        "has_more": has_more,
        "next_offset": end if has_more else None,
    }


async def search_documents(
    ctx: Context,
    text: str | None = None,
    institution: str | None = None,
    category: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 50,
    offset: int = 0,
    patient_slug: str | None = None,
    match_event_dates: bool = False,
) -> str:
    """Search medical documents by text, institution, category, or date range.

    Multi-term queries (e.g. "CEA labs") use AND semantics — all terms must
    match somewhere. Results are ranked by relevance when text is provided:
    filename/description matches rank highest, then AI summaries, then tags.

    Args:
        text: Search query (searches filename, institution, description,
              AI summary, tags, and structured metadata). Multiple words
              are AND-ed together.
        institution: Filter by institution code (e.g. NOUonko, OUSA).
        category: Filter by category (labs, report, imaging,
                  pathology, genetics, surgery, surgical_report, prescription,
                  referral, discharge, discharge_summary, chemo_sheet,
                  vaccination, dental, preventive, transcript, video, admin, other).
        date_from: Filter from this date (YYYY-MM-DD).
        date_to: Filter to this date (YYYY-MM-DD).
        limit: Maximum results to return (max 200).
        offset: Skip this many results (for pagination).
        patient_slug: Optional patient slug; defaults to the connection's
            patient.
        match_event_dates: Optional, default false (the date filters match the
            document date only, as before). When true and a date filter is
            given, documents whose facts were sampled or whose visits took
            place in the window are also returned although their document
            date is outside it (e.g. a lab sampled on the 18th in a report
            dated the 19th); every row then has ``matched_on``
            (``document_date`` | ``event_date``) and an event match its
            ``event_dates``. Not combined with ``text``; ``institution`` and
            ``category`` still apply.

    Every row has ``gdrive_url`` ("View original"), ``dashboard_url`` ("Open
    in Oncofiles") and ``source_ref`` (the channel-independent source reference).

    Paging fields: ``total`` is the number of rows RETURNED in this answer
    (kept for compatibility, not the number of matches); ``total_matches`` is
    the number of documents the search matches before ``limit`` / ``offset``;
    ``has_more`` says whether more matches follow and ``next_offset`` is the
    ``offset`` of the next page (null when none). With ``match_event_dates``
    the paging fields count the document-date matches only: rows added by an
    event date are not in ``total_matches`` (``paging_note`` says so).
    """
    from oncofiles.memory import query_slot

    db = _get_db(ctx)
    try:
        category_value = DocumentCategory(category) if category else None
    except ValueError:
        return json.dumps({"error": "invalid_category"})
    try:
        parsed_from, parsed_to = _parse_date(date_from), _parse_date(date_to)
    except ValueError:
        return json.dumps({"error": "invalid_date"})
    try:
        query = SearchQuery(
            text=text,
            institution=institution,
            category=category_value,
            date_from=parsed_from,
            date_to=parsed_to,
            limit=_clamp_limit(limit),
            offset=max(0, offset),
        )
    except ValueError:  # a pydantic ValidationError of the query model
        return json.dumps({"error": "invalid_input"})
    # #1415: the ACL refusal is raised; the envelope keeps its prefix.
    pid = await _resolve_patient_id(patient_slug, ctx)
    async with query_slot("search_documents"):
        docs = await db.search_documents(query, patient_id=pid)
    from oncofiles.memory import update_peak_rss

    update_peak_rss()
    rows = [_doc_to_dict(d) for d in docs]
    if text and rows:
        await _add_page_matches(db, pid, docs, rows, text.split())
    if match_event_dates and (date_from or date_to) and not text and offset == 0:
        rows = await _with_event_dates(db, pid, query, rows)
    await _add_sources(db, pid, rows)
    async with query_slot("search_documents"):
        total_matches = await db.count_search_documents(query, patient_id=pid)
    result = {
        "documents": rows,
        "total": len(rows),
        **page_info(query.offset, query.limit, total_matches),
    }
    if any(r.get("matched_on") == "event_date" for r in rows):
        result["paging_note"] = (
            "total_matches, has_more and next_offset count documents matched "
            "on their document date only; rows matched on an event date are extra"
        )
    return json.dumps(result)


# #1061: a hit on page text says which page matched and shows a short snippet
# around the match (never the page), so a chat answer can cite that page.
SNIPPET_MAX_CHARS = 240
SNIPPET_BEFORE_CHARS = 60
SNIPPET_MAX_HITS_PER_TERM = 50  # occurrences of one term tried as a window start
SNIPPET_MAX_TERMS = 10  # distinct search terms a snippet looks for (in query order)
SNIPPET_MAX_HITS = 500  # occurrences of all terms on one page, the earliest kept
_SNIPPET_RSID = re.compile(r"\brs\d{3,}\b", re.I)


def snippet_terms(terms: list[str]) -> list[str]:
    """The first ``SNIPPET_MAX_TERMS`` distinct non-empty terms, case-folded,
    in query order: the bound on every page scan of a search."""
    out: list[str] = []
    for t in terms:
        n = (t or "").casefold()
        if n and n not in out:
            out.append(n)
            if len(out) >= SNIPPET_MAX_TERMS:
                break
    return out


def _word_needles(terms: list[str]) -> set[str]:
    """The case-folded terms the search matched as whole words (#1674)."""
    return {t.casefold() for t in terms if whole_word(t)}


def _on_page(text: str, low: str, needle: str, words: set[str]) -> bool:
    return bool(has_word(text, needle)) if needle in words else needle in low


def snippet_hits(
    low: str, needles: list[str], *, text: str = "", words: set[str] | None = None
) -> list[tuple[int, str]]:
    """(start, term) of every occurrence, sorted, at most
    ``SNIPPET_MAX_HITS_PER_TERM`` per term and ``SNIPPET_MAX_HITS`` in all.
    A term of ``words`` counts only as a whole word of ``text`` (its case)."""
    hits: list[tuple[int, str]] = []
    for n in needles:
        if words and n in words:
            hits.extend((i, n) for i in word_starts(text, n, SNIPPET_MAX_HITS_PER_TERM))
            continue
        for i, m in enumerate(re.finditer(re.escape(n), low)):
            if i >= SNIPPET_MAX_HITS_PER_TERM:
                break
            hits.append((m.start(), n))
    hits.sort()
    return hits[:SNIPPET_MAX_HITS]


def page_snippet(text: str, terms: list[str]) -> tuple[int, str] | None:
    """(number of ``terms`` on the page, at most ``SNIPPET_MAX_CHARS`` of the
    page text around the match), or None when no term is on it. The window
    is the one holding the most distinct terms, the earliest on a tie (#1071:
    "krvn skupi" on a page that says "Krvný obraz" at the top and "Krvná
    skupina" further down shows the blood-group line, not the blood count).
    Bounded: ``snippet_terms`` / ``snippet_hits`` caps, then one two-pointer
    pass over the sorted hits (linear in the hits)."""
    flat = " ".join((text or "").split())
    low = flat.casefold()
    words = _word_needles(terms)
    needles = [n for n in snippet_terms(terms) if _on_page(flat, low, n, words)]
    if not needles:
        return None
    hits = snippet_hits(low, needles, text=flat, words=words)
    # a hit counts when it starts at most ``reach`` after the window start, so
    # the whole term lies inside the snippet (the last char may become "…")
    reach = SNIPPET_MAX_CHARS - SNIPPET_BEFORE_CHARS - 1 - max(len(n) for n in needles)
    counts: Counter[str] = Counter()
    best_pos, best_n, right = hits[0][0], 0, 0
    for left, (pos, _n) in enumerate(hits):
        while right < len(hits) and hits[right][0] <= pos + reach:
            counts[hits[right][1]] += 1
            right += 1
        if len(counts) > best_n:
            best_pos, best_n = pos, len(counts)
        gone = hits[left][1]
        counts[gone] -= 1
        if not counts[gone]:
            del counts[gone]
    start = max(0, best_pos - SNIPPET_BEFORE_CHARS)
    end = min(len(flat), start + SNIPPET_MAX_CHARS)
    snippet = flat[start:end]
    if start > 0:
        snippet = "…" + snippet[1:]
    if end < len(flat):
        snippet = snippet[:-1] + "…"
    return len(needles), snippet


def _terms_in(snippet: str, terms: list[str]) -> int:
    low, words = snippet.casefold(), _word_needles(terms)
    return sum(1 for n in snippet_terms(terms) if _on_page(snippet, low, n, words))


def _snippet_excluded(doc: Document, snippet: str) -> bool:
    """Raw genotype documents (``llm_input.extraction_exclusion``) and any
    snippet holding an rsID never get a snippet."""
    from oncofiles.curated.llm_input import extraction_exclusion

    try:
        meta = json.loads(doc.structured_metadata) if doc.structured_metadata else None
    except ValueError:
        meta = "unreadable"
    probe = {
        "filename": doc.filename,
        "mime_type": doc.mime_type,
        "category": doc.category.value,
        "structured_metadata": meta,
    }
    return extraction_exclusion(probe) is not None or bool(_SNIPPET_RSID.search(snippet))


async def _add_page_matches(
    db, pid: str, docs: list[Document], rows: list[dict], terms: list[str]
) -> None:
    """``matched_page`` + ``match_snippet`` (new keys, #1061) on every row
    whose page text holds a query term: the page whose snippet holds the most
    terms, then the page with the most terms (the first such page on a tie;
    #1071: a page printing them together beats one where they are far
    apart). Patient-scoped read; rows without a page match stay exactly as
    before."""
    by_id = {d.id: d for d in docs}
    terms = list(dict.fromkeys(t for t in terms if t))[:SNIPPET_MAX_TERMS]  # scan bound
    pages = await db.matching_pages(patient_id=pid, document_ids=list(by_id), terms=terms)
    for row in rows:
        best: tuple[tuple[int, int], int, str] | None = None
        for number, text in pages.get(row.get("id"), []):
            hit = page_snippet(text, terms)
            if not hit:
                continue
            rank = (_terms_in(hit[1], terms), hit[0])
            if best is None or rank > best[0]:
                best = (rank, number, hit[1])
        doc = by_id.get(row.get("id"))
        if best is None or doc is None or _snippet_excluded(doc, best[2]):
            continue
        row["matched_page"] = best[1]
        row["match_snippet"] = best[2]


async def _add_sources(db, pid: str, rows: list[dict]) -> None:
    """``source_ref`` (a SourceRef, #1051, a new key) on every search row: title without the
    patient's name, the document date (month precision #919), drive and
    dashboard links (none of another patient: rows are this patient's). A row
    with a page match (#1061) points at that page, the snippet as evidence."""
    from oncofiles import source_refs

    docs = await source_refs.document_rows(db, pid, [r.get("id") for r in rows])
    tokens = await source_refs.patient_tokens(db, pid) if docs else set()
    for row in rows:
        row["source_ref"] = source_refs.build(
            docs.get(row.get("id")),
            document_id=row.get("id"),
            page=row.get("matched_page"),
            evidence=row.get("match_snippet"),
            patient_tokens=tokens,
        )


async def _with_event_dates(db, pid: str, query: SearchQuery, rows: list[dict]) -> list[dict]:
    """``rows`` (document-date matches) plus the documents whose facts or
    visits fall in the query's date window (``match_event_dates``)."""
    lo = query.date_from.isoformat() if query.date_from else "0001-01-01"
    hi = query.date_to.isoformat() if query.date_to else "9999-12-31"
    events = await db.document_event_dates(patient_id=pid, date_from=lo, date_to=hi)
    for row in rows:
        row["matched_on"] = "document_date"
        if row.get("id") in events:
            row["event_dates"] = events[row["id"]]
    seen = {row.get("id") for row in rows}
    extra = await db.get_documents_by_ids(set(events) - seen, patient_id=pid)
    added = []
    for doc_id, doc in sorted(extra.items()):
        if doc.deleted_at is not None:
            continue
        if query.institution and doc.institution != query.institution:
            continue
        if query.category and doc.category != query.category:
            continue
        row = _doc_to_dict(doc)
        row["matched_on"] = "event_date"
        row["event_dates"] = events[doc_id]
        added.append(row)
    return (rows + added)[: max(query.limit, len(rows))]


async def get_document(ctx: Context, file_id: str, patient_slug: str | None = None) -> str:
    """Get a document's metadata and file_id for Claude to analyze.

    Returns the file_id that can be used to reference the document in conversation.

    Args:
        file_id: The Anthropic Files API file_id.
        patient_slug: Optional — explicit patient slug. Required in stateless
            HTTP contexts (Claude.ai connector, ChatGPT). See #429.
    """
    db = _get_db(ctx)
    pid = await _resolve_patient_id(patient_slug, ctx)
    doc = await db.get_document_by_file_id(file_id, patient_id=pid)
    if not doc:
        return json.dumps({"error": "not_found"})
    return json.dumps(
        {
            "id": doc.id,
            "file_id": doc.file_id,
            "filename": doc.filename,
            "document_date": doc.document_date.isoformat() if doc.document_date else None,
            "institution": doc.institution,
            "category": doc.category.value,
            "description": doc.description,
            "mime_type": doc.mime_type,
            "size_bytes": doc.size_bytes,
            "gdrive_url": _gdrive_url(doc.gdrive_id),
            "content_block": doc.content_block,
        }
    )


async def get_document_by_id(ctx: Context, doc_id: int, patient_slug: str | None = None) -> str:
    """Get a document's metadata by its integer database ID.

    Takes the numeric document ID found in search results or lab values.

    Args:
        doc_id: The integer database ID of the document.
        patient_slug: Optional — explicit patient slug (#429).
    """
    db = _get_db(ctx)
    pid = await _resolve_patient_id(patient_slug, ctx)
    doc = await _get_doc_owned(db, doc_id, pid=pid)
    if not doc:
        return json.dumps({"error": "not_found"})
    return json.dumps(
        {
            "id": doc.id,
            "file_id": doc.file_id,
            "filename": doc.filename,
            "document_date": doc.document_date.isoformat() if doc.document_date else None,
            "institution": doc.institution,
            "category": doc.category.value,
            "description": doc.description,
            "mime_type": doc.mime_type,
            "size_bytes": doc.size_bytes,
            "gdrive_url": _gdrive_url(doc.gdrive_id),
            "content_block": doc.content_block,
        }
    )


async def delete_document(ctx: Context, file_id: str, patient_slug: str | None = None) -> str:
    """Soft-delete a document (moves it to trash; it stays there until restored).

    The document is hidden from all listings and searches but can be restored
    at any time using restore_document — trash is never purged automatically.
    The Files API copy is also deleted; the Google Drive original is untouched.

    Args:
        file_id: The Anthropic Files API file_id to delete.
        patient_slug: Optional — explicit patient slug (#429).
    """
    db = _get_db(ctx)
    files = _get_files(ctx)
    pid = await _resolve_patient_id(patient_slug, ctx)

    # Delete from Files API
    try:
        files.delete(file_id)
    except Exception as e:
        await ctx.warning(f"Files API deletion failed (may already be deleted): {e}")

    # Soft-delete in local database
    deleted = await db.delete_document_by_file_id(file_id, patient_id=pid)
    return json.dumps(
        {
            "deleted": deleted,
            "file_id": file_id,
            "message": "Moved to trash. Restore any time via restore_document."
            if deleted
            else "Document not found or already deleted.",
        }
    )


async def restore_document(ctx: Context, doc_id: int, patient_slug: str | None = None) -> str:
    """Restore a soft-deleted document from trash.

    Args:
        doc_id: The local document ID to restore.
        patient_slug: Optional — explicit patient slug (#429).
    """
    db = _get_db(ctx)
    # Ownership check: verify doc belongs to current patient (even if deleted)
    pid = await _resolve_patient_id(patient_slug, ctx)
    if not await db.check_document_ownership(doc_id, pid):
        return json.dumps(
            {"restored": False, "doc_id": doc_id, "message": "Document not found in trash."}
        )
    doc = await db.get_document(doc_id, patient_id=pid)
    restored = await db.restore_document(doc_id)
    if restored:
        return json.dumps(
            {
                "restored": True,
                "doc_id": doc_id,
                "filename": doc.filename,
                "message": "Document restored from trash.",
            }
        )
    return json.dumps(
        {
            "restored": False,
            "doc_id": doc_id,
            "message": "Document not found in trash.",
        }
    )


async def list_trash(ctx: Context, limit: int = 50, patient_slug: str | None = None) -> str:
    """List soft-deleted documents in trash.

    Trashed documents stay here until restored with restore_document; nothing
    purges them automatically.

    Args:
        limit: Maximum results to return (default 50, max 200).
        patient_slug: Optional — explicit patient slug (#429).
    """
    db = _get_db(ctx)
    limit = min(max(limit, 1), 200)
    pid = await _resolve_patient_id(patient_slug, ctx)
    docs = await db.list_trash(limit=limit, patient_id=pid)
    return json.dumps(
        {
            "trash": [
                {
                    "id": d.id,
                    "file_id": d.file_id,
                    "filename": d.filename,
                    "category": d.category.value,
                    "deleted_at": d.deleted_at.isoformat() if d.deleted_at else None,
                }
                for d in docs
            ],
            "total": len(docs),
        }
    )


async def find_duplicates(ctx: Context, patient_slug: str | None = None) -> str:
    """Detect potential duplicate documents based on original filename and file size.

    Returns groups of documents that share the same original_filename + size_bytes.
    Each group contains 2+ documents. Useful for cleanup after repeated imports.

    Args:
        patient_slug: Optional — explicit patient slug (#429).
    """
    db = _get_db(ctx)
    pid = await _resolve_patient_id(patient_slug, ctx)
    groups = await db.find_duplicates(patient_id=pid)
    result = []
    for group in groups:
        result.append(
            {
                "original_filename": group[0].original_filename,
                "size_bytes": group[0].size_bytes,
                "count": len(group),
                "documents": [
                    {
                        "id": d.id,
                        "file_id": d.file_id,
                        "filename": d.filename,
                        "document_date": d.document_date.isoformat() if d.document_date else None,
                        "gdrive_url": _gdrive_url(d.gdrive_id),
                        "created_at": d.created_at.isoformat() if d.created_at else None,
                    }
                    for d in group
                ],
            }
        )
    return json.dumps({"duplicate_groups": result, "total_groups": len(result)})


async def get_document_versions(ctx: Context, doc_id: int, patient_slug: str | None = None) -> str:
    """Get the version history chain for a document.

    Returns all versions (current and previous) ordered newest first.
    Works with any document ID in the chain — will find the full history.

    Args:
        doc_id: The integer database ID of any document in the version chain.
        patient_slug: Optional — explicit patient slug (#429).
    """
    db = _get_db(ctx)
    pid = await _resolve_patient_id(patient_slug, ctx)
    doc = await _get_doc_owned(db, doc_id, pid=pid)
    if not doc:
        return json.dumps({"error": "not_found"})

    chain = await db.get_document_version_chain(doc_id, patient_id=pid)
    return json.dumps(
        {
            "versions": [
                {
                    "id": d.id,
                    "file_id": d.file_id,
                    "filename": d.filename,
                    "version": d.version,
                    "previous_version_id": d.previous_version_id,
                    "document_date": d.document_date.isoformat() if d.document_date else None,
                    "size_bytes": d.size_bytes,
                    "gdrive_url": _gdrive_url(d.gdrive_id),
                    "created_at": d.created_at.isoformat() if d.created_at else None,
                    "deleted_at": d.deleted_at.isoformat() if d.deleted_at else None,
                }
                for d in chain
            ],
            "total_versions": len(chain),
        }
    )


RELATED_DOCUMENTS_NONE_NOTE = (
    "No related documents found. same_visit links are computed only for a document with a "
    "date and a known institution; other links (related, follow_up) are not created "
    "automatically at the moment. Use timeline or encounter_detail to find documents of "
    "the same day or visit."
)

# Basis of a link computed at read time (#930), as opposed to a stored one.
SAME_VISIT_BASIS = "same_date_and_institution"
SAME_VISIT_LIMIT = 50


def _same_visit_institution(institution: str | None) -> str | None:
    """The institution usable for the same-visit rule, or None (empty / Unknown)."""
    value = (institution or "").strip()
    if not value or value.lower() == "unknown":
        return None
    return value


async def get_related_documents(ctx: Context, doc_id: int, patient_slug: str | None = None) -> str:
    """Get documents related to the given document.

    Two sources (#930), never a model call and never an invented link:
    - `same_visit`, computed at read time: other documents of the same patient
      with the same document date and the same institution (trimmed,
      case-insensitive; a missing or `Unknown` institution or a missing date
      gives no such link). These carry `basis: "same_date_and_institution"`
      and `source: "computed"`, with confidence 1.0 for the rule itself
      (it says nothing about the content).
    - stored cross-references (`source: "stored"`), which no local path
      writes today. A stored link to the same document wins over the
      computed one.
    An empty result comes with an explicit `note`.

    Args:
        doc_id: The integer database ID of the document.
        patient_slug: Optional — explicit patient slug (#429).
    """
    db = _get_db(ctx)
    pid = await _resolve_patient_id(patient_slug, ctx)
    doc = await _get_doc_owned(db, doc_id, pid=pid)
    if not doc:
        return json.dumps({"error": "not_found"})

    # Both helpers are patient-scoped (#516/#517) — even if a stray cross-
    # reference row points to another patient's doc, the join-and-filter
    # query drops it, and the batch fetch ignores foreign IDs entirely.
    refs = await db.get_cross_references(doc_id, patient_id=pid)

    related_ids = set()
    for ref in refs:
        is_source = ref["source_document_id"] == doc_id
        related_ids.add(ref["target_document_id"] if is_source else ref["source_document_id"])
    related_docs = await db.get_documents_by_ids(related_ids, patient_id=pid)

    items = []
    for ref in refs:
        is_source = ref["source_document_id"] == doc_id
        related_id = ref["target_document_id"] if is_source else ref["source_document_id"]
        related = related_docs.get(related_id)
        if not related or related.deleted_at:
            continue
        items.append(
            {
                "id": related.id,
                "file_id": related.file_id,
                "filename": related.filename,
                "document_date": related.document_date.isoformat()
                if related.document_date
                else None,
                "category": related.category.value,
                "institution": related.institution,
                "gdrive_url": _gdrive_url(related.gdrive_id),
                "relationship": ref["relationship"],
                "confidence": ref["confidence"],
                "source": "stored",
            }
        )

    # Deterministic same-visit links, computed locally at read time (#930).
    institution = _same_visit_institution(doc.institution)
    if doc.document_date and institution:
        seen = {item["id"] for item in items}
        same_visit = await db.find_same_visit_documents(
            doc_id,
            patient_id=pid,
            document_date=doc.document_date.isoformat(),
            institution=institution,
            limit=SAME_VISIT_LIMIT,
        )
        for other in same_visit:
            if other.id in seen:
                continue
            items.append(
                {
                    "id": other.id,
                    "file_id": other.file_id,
                    "filename": other.filename,
                    "document_date": other.document_date.isoformat()
                    if other.document_date
                    else None,
                    "category": other.category.value,
                    "institution": other.institution,
                    "gdrive_url": _gdrive_url(other.gdrive_id),
                    "relationship": "same_visit",
                    "confidence": 1.0,
                    "source": "computed",
                    "basis": SAME_VISIT_BASIS,
                }
            )

    result = {"document_id": doc_id, "related": items, "total": len(items)}
    if not items:
        result["note"] = RELATED_DOCUMENTS_NONE_NOTE
    return json.dumps(result)


async def get_document_group(ctx: Context, group_id: str, patient_slug: str | None = None) -> str:
    """Get all documents in a logical group (split siblings or consolidated parts).

    Documents that were split from a multi-document PDF or consolidated from
    multiple files share a group_id. Returns all parts ordered by part_number.

    Args:
        group_id: The UUID group identifier.
        patient_slug: Optional — explicit patient slug (#429).
    """
    db = _get_db(ctx)
    all_docs = await db.get_documents_by_group(group_id)
    # Filter to only documents owned by the current patient
    pid = await _resolve_patient_id(patient_slug, ctx)
    docs = []
    for d in all_docs:
        if d.id and await db.check_document_ownership(d.id, pid):
            docs.append(d)
    if not docs:
        return json.dumps({"error": "not_found"})
    return json.dumps(
        {
            "group_id": group_id,
            "total_parts": docs[0].total_parts,
            "documents": [_doc_to_dict(d) for d in docs],
        }
    )


async def update_document_category(
    ctx: Context, doc_id: int, category: str, patient_slug: str | None = None
) -> str:
    """Update the category of a document.

    Changes the category, e.g. from 'other' to 'reference'.

    Args:
        doc_id: The integer database ID of the document.
        category: New category (labs, report, imaging,
                  pathology, genetics, surgery, surgical_report, prescription,
                  referral, discharge, discharge_summary, chemo_sheet,
                  vaccination, dental, preventive, transcript, video, admin,
                  reference, advocate, other).
        patient_slug: Optional — explicit patient slug (#429).
    """
    try:
        valid_category = DocumentCategory(category)
    except ValueError:
        valid_values = [c.value for c in DocumentCategory]
        return json.dumps({"error": "invalid_category", "valid_categories": valid_values})

    db = _get_db(ctx)
    pid = await _resolve_patient_id(patient_slug, ctx)
    doc = await _get_doc_owned(db, doc_id, pid=pid)
    if not doc:
        return json.dumps({"error": "not_found"})

    old_category = doc.category.value
    await db.update_document_category(doc_id, valid_category.value)

    # Immediately move file in GDrive to match new category
    gdrive_moved = False
    gdrive = await _get_gdrive(ctx)
    if gdrive and doc.gdrive_id and old_category != valid_category.value:
        try:
            folder_id = ctx.request_context.lifespan_context.get("gdrive_folder_id", "")
            if folder_id:
                # Refresh doc with new category for folder path calculation
                updated_doc = await db.get_document(doc_id, patient_id=pid)
                if updated_doc:
                    from oncofiles.tools.hygiene import _move_doc_to_correct_folder

                    await _move_doc_to_correct_folder(
                        gdrive,
                        updated_doc,
                        valid_category.value,
                        folder_id,
                        patient_id=pid,
                    )
                    gdrive_moved = True
        except Exception:
            logger.warning(
                "Category changed but GDrive move failed for doc %s", doc.id, exc_info=True
            )

    return json.dumps(
        {
            "id": doc_id,
            "old_category": old_category,
            "new_category": valid_category.value,
            "filename": doc.filename,
            "gdrive_moved": gdrive_moved,
        }
    )


async def reassign_document(ctx: Context, doc_id: int, target_patient_slug: str) -> str:
    """Reassign a document to a different patient (admin data repair tool).

    Use this when a document was imported under the wrong patient during sync.
    Updates patient_id on the document record. Enforced admin-only (#487):
    requires either the static MCP_BEARER_TOKEN caller or an OAuth caller
    whose Google email is in DASHBOARD_ADMIN_EMAILS.

    Args:
        doc_id: The integer database ID of the document to reassign.
        target_patient_slug: Target patient slug or UUID (e.g. 'jana-testova').
    """
    from oncofiles.tools._helpers import _require_admin_or_raise

    try:
        _require_admin_or_raise("reassign_document")
    except ValueError:
        return json.dumps({"error": "forbidden"})

    db = _get_db(ctx)

    # Resolve target patient up front so we can scope the lookup correctly.
    target_pid = await db.resolve_patient_id(target_patient_slug)
    if not target_pid:
        return json.dumps({"error": "patient_not_accessible"})

    # Look up the document's CURRENT patient via raw SQL — get_document is
    # patient-scoped (#499/#516) and reassign is the one tool that legitimately
    # needs to read across patients (admin-only, #487). The raw SELECT here is
    # the explicit cross-patient read; the admin gate above is the only thing
    # that authorises it.
    old_pid_row = await db.db.execute("SELECT patient_id FROM documents WHERE id = ?", (doc_id,))
    old_row = await old_pid_row.fetchone()
    if not old_row:
        return json.dumps({"error": "not_found"})
    old_pid = old_row["patient_id"]

    if old_pid == target_pid:
        return json.dumps({"error": "already_assigned"})

    # Now fetch the full doc using the resolved old_pid so we have the row.
    doc = await db.get_document(doc_id, patient_id=old_pid)
    if not doc:
        return json.dumps({"error": "not_found"})

    # Reassign (#791: the target must name a real tenant, never a legacy default)
    from oncofiles.database._tenant import require_patient_id

    try:
        require_patient_id(target_pid)
    except ValueError:
        return json.dumps({"error": "invalid_input"})
    await db.db.execute(
        "UPDATE documents SET patient_id = ? WHERE id = ?",
        (target_pid, doc_id),
    )
    await db.db.commit()

    logger.info(
        "reassign_document: doc %d moved from %s to %s",
        doc_id,
        old_pid[:8],
        target_pid[:8],
    )

    return json.dumps(
        {
            "reassigned": True,
            "doc_id": doc_id,
            "filename": doc.filename,
            "from_patient": old_pid,
            "to_patient": target_pid,
        }
    )


async def audit_patient_isolation(ctx: Context) -> str:
    """Scan all patients for cross-patient filename contamination.

    Admin-only (#487): enumerates every patient's slug + display_name; must
    not be callable by patient-scoped tokens. Enforcement added after the
    2026-04-24 audit found the docstring already claimed admin-sounding
    scope while the code had zero check.

    Checks every document's filename against all patients' display names.
    Reports any document whose filename contains a DIFFERENT patient's name.
    Generic — works for any number of patients, no hardcoded names.
    """
    from oncofiles.tools._helpers import _require_admin_or_raise

    try:
        _require_admin_or_raise("audit_patient_isolation")
    except ValueError:
        return json.dumps({"error": "forbidden"})

    db = _get_db(ctx)
    patients = await db.list_patients(active_only=True)

    # Build name→patient mapping (compact names without spaces)
    name_to_patient: dict[str, str] = {}
    for p in patients:
        compact = p.display_name.replace(" ", "")
        if compact and len(compact) > 3:  # skip very short names
            name_to_patient[compact] = p.patient_id

    mismatches: list[dict] = []

    for p in patients:
        docs = await db.list_documents(limit=DOC_QUERY_LIMIT, patient_id=p.patient_id)

        for doc in docs:
            if doc.deleted_at:
                continue
            for name, owner_pid in name_to_patient.items():
                if owner_pid == p.patient_id:
                    continue  # skip own name
                if name in doc.filename:
                    mismatches.append(
                        {
                            "doc_id": doc.id,
                            "filename": doc.filename,
                            "assigned_patient": p.slug,
                            "detected_name": name,
                            "name_belongs_to": next(
                                (pt.slug for pt in patients if pt.patient_id == owner_pid), "?"
                            ),
                        }
                    )

    return json.dumps(
        {
            "patients_scanned": len(patients),
            "mismatches": mismatches,
            "total_mismatches": len(mismatches),
            "clean": len(mismatches) == 0,
        }
    )


def register(mcp):
    mcp.tool()(upload_document)
    mcp.tool()(list_documents)
    mcp.tool()(search_documents)
    mcp.tool()(get_document)
    mcp.tool()(get_document_by_id)
    mcp.tool()(delete_document)
    mcp.tool()(restore_document)
    mcp.tool()(list_trash)
    mcp.tool()(find_duplicates)
    mcp.tool()(get_document_versions)
    mcp.tool()(get_related_documents)
    mcp.tool()(get_document_group)
    mcp.tool()(update_document_category)
    mcp.tool()(reassign_document)
    mcp.tool()(audit_patient_isolation)

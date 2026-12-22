"""Shared helper functions for tool modules."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date

from fastmcp import Context
from fastmcp.utilities.types import Image

from oncofiles import patient_context, source_refs
from oncofiles.database import Database
from oncofiles.files_api import FilesClient
from oncofiles.gdrive_client import DownloadTooLargeError, GDriveClient
from oncofiles.models import Document
from oncofiles.ocr import OCR_MODEL, extract_text_from_image

logger = logging.getLogger(__name__)

GDRIVE_FILE_URL = "https://drive.google.com/file/d/{}/view"
PUBMED_URL = "https://pubmed.ncbi.nlm.nih.gov/{}/"
CLINICALTRIALS_URL = "https://clinicaltrials.gov/study/{}"


# ── Source attribution helpers ───────────────────────────────────────────────


def _gdrive_url(gdrive_id: str | None) -> str | None:
    """Build a Google Drive view URL from a file ID."""
    return GDRIVE_FILE_URL.format(gdrive_id) if gdrive_id else None


def _research_source_url(source: str, external_id: str) -> str | None:
    """Build an external URL for a research entry based on source type."""
    if not external_id:
        return None
    source_lower = source.lower()
    if source_lower == "pubmed":
        # external_id may be "PMID:12345" or just "12345"
        numeric = external_id.replace("PMID:", "").replace("PMID", "").strip()
        if numeric.isdigit():
            return PUBMED_URL.format(numeric)
    elif source_lower in ("clinicaltrials", "clinicaltrials.gov"):
        # external_id is typically "NCT04123456"
        eid = external_id.strip()
        if eid.upper().startswith("NCT"):
            return CLINICALTRIALS_URL.format(eid)
    return None


# ── Clinical-response disclaimer (#400) ───────────────────────────────────────
#
# Oncofiles is an information tool for patients and caregivers. It is NOT an
# oncologist and does not diagnose or recommend treatment. Every clinical tool
# that returns lab values, safety flags, checklists, or trial eligibility MUST
# carry this disclaimer so chat clients and dashboards have a traceable "verify
# with your physician" signal next to the data.

CLINICAL_DISCLAIMER_SK = (
    "Informatívny nástroj pre pacienta a opatrovateľa. Nenahrádza onkológa. "
    "Pred akýmkoľvek rozhodnutím o liečbe overte u ošetrujúceho lekára."
)
CLINICAL_DISCLAIMER_EN = (
    "Informational tool for the patient and caregiver. Does not replace your "
    "oncologist. Verify with your treating physician before any treatment decision."
)


def _with_clinical_disclaimer(payload: dict | list) -> dict:
    """Wrap a clinical tool response with the standard disclaimer.

    For dict payloads the disclaimer is merged in-place; for list payloads the
    list is nested under ``data`` so the disclaimer sits alongside it.
    """
    if isinstance(payload, list):
        return {
            "data": payload,
            "disclaimer": {"sk": CLINICAL_DISCLAIMER_SK, "en": CLINICAL_DISCLAIMER_EN},
        }
    out = dict(payload)
    out["disclaimer"] = {"sk": CLINICAL_DISCLAIMER_SK, "en": CLINICAL_DISCLAIMER_EN}
    return out


# ── Patient context (delegated to patient_context module) ────────────────────


def _patient_context_text(patient_id: str) -> str:
    """Patient context block for tool output. The patient is always explicit (#733)."""
    if not patient_id:
        raise ValueError("_patient_context_text requires a patient_id (#733)")
    return patient_context.format_context_text(patient_id)


# ── Context accessors ────────────────────────────────────────────────────────


def _get_patient_id(*, required: bool = True) -> str:
    """Get the current patient_id (set by PatientResolutionMiddleware).

    Args:
        required: If True (default), raises ValueError when no patient is
            selected OR when resolution returned the no-access sentinel.
            Set to False for bootstrapping tools (list_patients,
            select_patient) that must work without a patient.

    Raises:
        ValueError: with a caller-actionable message distinguishing the
            three no-patient states: unauthorized caller (sentinel),
            sentinel-from-unauthorized-OAuth, and never-set.
    """
    from oncofiles.constants import NO_PATIENT_ACCESS_SENTINEL
    from oncofiles.patient_middleware import get_current_patient_id

    pid = get_current_patient_id()
    if pid and pid != NO_PATIENT_ACCESS_SENTINEL:
        # #1173 second layer (the patient middleware is the first): a patient
        # shared read-only is no patient for a tool outside VIEWER_TOOLS.
        from oncofiles.patient_middleware import viewer_tool_allowed
        from oncofiles.persistent_oauth import viewer_grants_for_caller

        if pid in viewer_grants_for_caller() and not viewer_tool_allowed():
            pid = NO_PATIENT_ACCESS_SENTINEL
        # #1386 second layer: a builder key outside its scope gets no patient.
        from oncofiles.patient_middleware import builder_key_refusal

        if builder_key_refusal() is not None:
            pid = NO_PATIENT_ACCESS_SENTINEL
    if pid == NO_PATIENT_ACCESS_SENTINEL:
        if required:
            # Caller authenticated (OAuth or bearer) but we couldn't bind
            # them to a patient. Distinct message from "no patient selected"
            # so the UX can prompt them to (a) sign in on the dashboard and
            # make sure their Google email matches caregiver_email, OR
            # (b) pass an explicit patient_slug in their tool call if they
            # know their slug.
            raise ValueError(
                "No patient access resolved for your account. "
                "This usually means your Google email does not match the "
                "caregiver_email of any patient, or you are not signed in "
                "on the dashboard yet. "
                "Fix: (1) sign in at https://oncofiles.com/dashboard with "
                "the Google account you want to use, (2) create a patient "
                "or verify your email appears in its caregiver_email, then "
                "(3) in claude.ai reconnect the Oncofiles connector (Settings "
                "→ Connectors → Oncofiles → Remove → Add again). "
                "Alternatively pass patient_slug=<your-slug> in this tool call."
            )
        return ""  # treat sentinel as "no patient" for bootstrapping callers
    if not pid and required:
        raise ValueError(
            "No patient selected. "
            "Use list_patients() to see available patients, "
            "then select_patient(patient_id) to choose one. "
            "If you have no patients yet, create one from the dashboard at https://oncofiles.com/dashboard"
        )
    _note_resolved(pid)
    return pid


def _note_resolved(pid: str) -> None:
    """Tell the audit middleware which patient this call acted on (#663)."""
    from oncofiles.audit_middleware import note_resolved_patient

    note_resolved_patient(pid)


async def _resolve_patient_id(
    patient_slug: str | None,
    ctx: Context,
    *,
    required: bool = True,
) -> str:
    """Resolve patient identity for a tool call (Option A per #429) with ACL gate (#497/#498).

    Stateless-HTTP safe: every patient-scoped tool should accept a
    `patient_slug` parameter and resolve via this helper. Falls back to the
    middleware-resolved current patient when slug is omitted (preserves
    backwards-compat for bearer-token flows where the token already binds
    a specific patient).

    ACL gate (added 2026-04-26 for #497/#498). Before this gate, a caller
    bearer-bound to patient X could pass `patient_slug=Y` and the resolver
    would happily return Y's patient_id — every patient-scoped tool then
    operated under Y's scope, bypassing the entire isolation layer. The fix:

    - **Admin callers** (static `MCP_BEARER_TOKEN`, OAuth caller whose Google
      email is in `DASHBOARD_ADMIN_EMAILS`) bypass the ACL — they can resolve
      any slug.
    - **Non-admin callers** must satisfy ONE of:
        * their bearer-bound `patient_id` (set by `verify_token` /
          `PatientResolutionMiddleware`) equals the resolved `patient_id`, OR
        * their OAuth-bound email is one of the patient's
          `caregiver_email` entries (comma-separated, case-insensitive).
      Otherwise the resolver raises `ValueError`. The message does not echo
      the patient's owning email or any other PHI — that would be a
      secondary leak — and it is byte-identical to the unknown-slug message
      (#590), so a foreign slug cannot be told apart from a non-existent one.

    Stdio dev note: stdio callers default to non-admin and the middleware
    binds them to the first active patient. Multi-patient stdio dev that
    needs cross-patient access should set `_verified_caller_is_admin=True`
    in the dev session OR use the static `MCP_BEARER_TOKEN` (which is admin).

    Args:
        patient_slug: Explicit slug from the caller (e.g. 'jana-testova'). Preferred.
        ctx: FastMCP request context.
        required: If True (default), raises ValueError when neither slug nor
            middleware-resolved patient is available.

    Chat scope (#1020): inside ``chat.scope.chat_scope(pid)`` the patient is
    fixed whoever the caller is (admin included): no slug or that patient's
    own slug gives ``pid``, any other slug the same not-accessible error.
    """
    from oncofiles.chat.scope import chat_patient_id

    scoped = chat_patient_id()
    if scoped is not None:
        if patient_slug:
            patient = await _get_db(ctx).get_patient_by_slug(patient_slug)
            if patient is None or patient.patient_id != scoped:
                raise ValueError(_patient_not_accessible_message(patient_slug))
        _note_resolved(scoped)
        return scoped

    if not patient_slug:
        return _get_patient_id(required=required)

    # #1386 second layer (the patient middleware is the first): a builder key
    # outside its scope resolves no patient (the same not-accessible error).
    from oncofiles.patient_middleware import builder_key_refusal

    if builder_key_refusal() is not None:
        raise ValueError(_patient_not_accessible_message(patient_slug))

    db = _get_db(ctx)
    patient = await db.get_patient_by_slug(patient_slug)
    if not patient:
        raise ValueError(_patient_not_accessible_message(patient_slug))
    pid = patient.patient_id

    if _is_admin_caller():
        _note_resolved(pid)
        return pid

    from oncofiles.constants import NO_PATIENT_ACCESS_SENTINEL
    from oncofiles.patient_middleware import get_current_patient_id

    bound_pid = get_current_patient_id()
    bearer_match = bool(bound_pid) and bound_pid != NO_PATIENT_ACCESS_SENTINEL and bound_pid == pid

    # Same comma-separated matching as login, list_patients and the dashboard
    # (#651): a second caregiver in the list must not be denied here.
    from oncofiles.persistent_oauth import _email_matches_caregiver

    caller_email = _caller_email().strip()
    caregiver_match = _email_matches_caregiver(caller_email, patient.caregiver_email)

    if caregiver_match:
        _note_resolved(pid)
        return pid

    # #1173: a patient shared read-only with this account resolves ONLY for a
    # read-only viewer tool (sharing.VIEWER_TOOLS); for any other tool it is
    # the same not-accessible error as a foreign slug (no oracle). A viewer
    # binding never counts as a bearer match for other tools either.
    from oncofiles.patient_middleware import viewer_tool_allowed
    from oncofiles.persistent_oauth import viewer_grants_for_caller

    viewed = viewer_grants_for_caller()
    if pid in viewed:
        if viewer_tool_allowed():
            _note_resolved(pid)
            return pid
        raise ValueError(_patient_not_accessible_message(patient_slug))

    if bearer_match:
        _note_resolved(pid)
        return pid

    raise ValueError(_patient_not_accessible_message(patient_slug))


def _patient_not_accessible_message(patient_slug: str) -> str:
    """The single error text for an unknown OR foreign patient slug (#590).

    "Not found" and "access denied" used to be two different messages, which
    made `_resolve_patient_id` an existence oracle: a non-admin caller could
    probe slugs and learn which ones belong to real patients. Both cases now
    return this exact text. It echoes only the slug the caller supplied and
    never a patient_id, name or owning email. It deliberately contains both
    "Patient not found" and "access denied" so existing callers that match
    either phrase keep working.
    """
    return (
        f"Patient not found or access denied: {patient_slug!r}. "
        "Use list_patients() or whoami() to see the patients available to you."
    )


# ── Admin scope & ownership (#487 / v5.15 Phase 3) ──────────────────────────


def _is_admin_caller() -> bool:
    """Return True if the current request has admin scope.

    Admin is either: (a) the static `MCP_BEARER_TOKEN` caller (operator /
    Claude Desktop / dev), or (b) an OAuth caller whose Google email matches
    `DASHBOARD_ADMIN_EMAILS`. `verify_token()` in persistent_oauth.py sets
    the `_verified_caller_is_admin` ContextVar for both cases.

    The ContextVar defaults to False; local stdio invocations (direct
    function calls from tests or stdio transport) need to opt in if they
    want admin behavior. Returning False here for stdio is the safe
    default — tests that need admin should set the ContextVar explicitly.

    Always False inside a chat turn (#1020): the chat is fixed to one patient
    and no admin bypass may widen it.
    """
    from oncofiles.chat.scope import chat_patient_id

    if chat_patient_id() is not None:
        return False
    try:
        from oncofiles.persistent_oauth import _verified_caller_is_admin

        return bool(_verified_caller_is_admin.get())
    except Exception:
        return False


def _caller_email() -> str:
    """Return the caller's OAuth-bound Google email, or empty string.

    Populated by `verify_token()` for MCP OAuth tokens (#478 email binding);
    empty for static-bearer / patient-bearer / stdio callers.
    """
    try:
        from oncofiles.persistent_oauth import _verified_caller_email

        return _verified_caller_email.get() or ""
    except Exception:
        return ""


async def _accessible_patients(db: Database) -> list:
    """Active patients the current MCP caller may see listed (#590).

    The one scoping rule behind ``list_patients`` and ``whoami``:

    - A caller with an OAuth-bound Google email — **admin or not** — sees
      only the patients whose ``caregiver_email`` contains that email. The
      admin flag still lets such a caller *resolve* a slug they already know
      (``_resolve_patient_id``), but it no longer lets a chat session
      enumerate every patient. The cross-patient overview lives on the
      authenticated dashboard (``/api/patients``), not in MCP.
    - An admin caller without an email is, in production, only the static
      ``MCP_BEARER_TOKEN`` (server-to-server: Oncoteam's patient registry
      sync relies on the full list). It keeps every active patient.
    - Anyone else (patient bearer ``onco_*``, stdio) sees only the patient
      bound to the request, or nothing.
    """
    from oncofiles.constants import NO_PATIENT_ACCESS_SENTINEL
    from oncofiles.patient_middleware import get_current_patient_id
    from oncofiles.persistent_oauth import _email_matches_caregiver, viewer_grants_for_caller

    patients = await db.list_patients(active_only=True)
    caller_email = _caller_email().strip()
    if caller_email:
        # #1173: plus the patients shared read-only with this account
        viewed = viewer_grants_for_caller()
        return [
            p
            for p in patients
            if _email_matches_caregiver(caller_email, p.caregiver_email) or p.patient_id in viewed
        ]
    if _is_admin_caller():
        return patients
    bound_pid = get_current_patient_id()
    if bound_pid and bound_pid != NO_PATIENT_ACCESS_SENTINEL:
        return [p for p in patients if p.patient_id == bound_pid]
    return []


def _require_admin_or_raise(tool_name: str) -> None:
    """Raise ValueError if the current caller is not admin.

    Used by admin-only MCP tools per #487. The ValueError surfaces to the
    MCP client as a JSON-encoded error (wrapped by the tool's try/except),
    so callers see a clear reason rather than a silent cross-patient action.
    """
    if not _is_admin_caller():
        raise ValueError(
            f"{tool_name!r} requires admin scope. "
            "This tool can mutate or audit data across patients and is restricted "
            "to the static MCP_BEARER_TOKEN caller or an OAuth caller whose Google "
            "email is in DASHBOARD_ADMIN_EMAILS."
        )


def _check_ownership_or_admin(
    entity_name: str, entity_id: int | str, owner_pid: str | None, caller_pid: str
) -> str | None:
    """Verify the caller owns `entity_id` OR has admin scope.

    Returns None on success, or an error string for the tool to JSON-encode.
    Admin callers bypass the pid check; non-admin callers must match the
    entity's `patient_id` exactly.

    Used by read-by-id MCP tools that take an integer id (get_email,
    get_calendar_event, get_document_by_id, etc.) to close the #487 C1
    cross-patient enumeration finding.
    """
    if _is_admin_caller():
        return None
    if not owner_pid:
        return f"{entity_name} {entity_id}: no patient_id on record; cannot verify ownership."
    if not caller_pid:
        return (
            f"{entity_name} {entity_id}: access denied — no authenticated patient. "
            "Sign in or pass patient_slug."
        )
    if owner_pid != caller_pid:
        # Do NOT echo the real owner's pid — that would be a secondary leak.
        return f"{entity_name} {entity_id}: access denied (not owned by the calling patient)."
    return None


def _safe_error(exc: BaseException, category: str = "internal") -> dict[str, str]:
    """Build a sanitized error payload for MCP tool responses (#489).

    Replaces `{"error": str(exc)}` patterns. Raw exception messages can
    contain cross-patient UUIDs (from SQL bind params), internal URL paths,
    or stack-frame fragments — per Felix Vítek's oncoteam#438 Bug 2 analysis
    and our parallel scan.

    Returns a two-key dict: a stable `error` category (a code of
    ``mcp_errors.REASONS``, #1415) and the exception class name for debugging. Always logs the
    full exception server-side with stack trace.

    Usage:
        try:
            ...
        except Exception as exc:
            return json.dumps(_safe_error(exc, "lab_fetch_failed"))
    """
    logger.exception("tool error [%s]", category)
    return {"error": category, "kind": type(exc).__name__}


def _cloud_ai_disabled_response() -> str | None:
    """JSON error for tools that need the Anthropic cloud, or None when it is available.

    #618: with CLOUD_AI_ENABLED off (the default) or without ANTHROPIC_API_KEY
    these tools refuse up front instead of failing per document (or storing
    unprocessed data). #1415: the answer is the code ``cloud_ai_disabled``;
    the reason sentence stays on the server.
    """
    from oncofiles.cloud_guard import cloud_ai_disabled_reason

    if cloud_ai_disabled_reason() is None:
        return None
    return json.dumps({"error": "cloud_ai_disabled", "kind": "CloudAIDisabledError"})


def _assistant_actor(ctx: Context) -> tuple[str, dict]:
    """Who entered a row through a user write tool (#1387), from the VERIFIED
    request context, never from a tool parameter: ``(extracted_by, marks)``
    with ``extracted_by = assistant:<client kind>`` and
    ``marks = {"authored_by": "assistant", "client_kind": <kind>}``. The kind is
    ``persistent_oauth.caller_client_kind`` (a code of ``usage.CLIENT_KINDS``:
    from the token verified for this call), ``unknown`` when none applies."""
    from oncofiles.database._facts import ASSISTANT_FAMILY
    from oncofiles.persistent_oauth import caller_client_kind

    transport = ""
    try:
        lifespan = ctx.request_context.lifespan_context
        transport = lifespan.get("transport", "") if isinstance(lifespan, dict) else ""
    except Exception:  # no request context (in-process call): no transport
        transport = ""
    kind = caller_client_kind(transport) or "unknown"
    return f"{ASSISTANT_FAMILY}{kind}", {"authored_by": "assistant", "client_kind": kind}


def _with_actor_marks(metadata_json: str | None, marks: dict) -> str:
    """The caller's metadata JSON with the actor ``marks`` (#1387) set on top:
    a JSON object keeps its keys (a caller value under a mark key is
    overwritten), anything else is kept under ``caller_metadata``."""
    meta: dict = {}
    if metadata_json not in (None, ""):
        try:
            parsed = json.loads(metadata_json)
        except (TypeError, ValueError):
            parsed = metadata_json
        meta = dict(parsed) if isinstance(parsed, dict) else {"caller_metadata": parsed}
    meta.update(marks)
    return json.dumps(meta, ensure_ascii=False)


def _get_db(ctx: Context) -> Database:
    return ctx.request_context.lifespan_context["db"]


def _get_files(ctx: Context) -> FilesClient:
    return ctx.request_context.lifespan_context["files"]


def _lifespan_fallback(ctx: Context, key: str):
    """The lifespan Google client ``key``, but ONLY for the patient whose grant
    it holds (security review 2026-12-15): any other patient without its own
    clients gets None ("not connected"), never another patient's Google
    identity. Without a resolved patient (stdio / operator) it is kept."""
    lifespan = ctx.request_context.lifespan_context
    if not isinstance(lifespan, dict):
        return None
    pid = _get_patient_id(required=False)
    # Fail closed: with a resolved patient the clients go only to the patient
    # the lifespan names as their owner (none named = nobody).
    if pid and pid != lifespan.get("primary_patient_id"):
        return None
    return lifespan.get(key)


async def _get_gdrive(ctx: Context) -> GDriveClient | None:
    """Get GDrive client for the current patient (per-patient isolation)."""
    clients = await _get_patient_clients(ctx)
    if clients:
        return clients[0]
    return _lifespan_fallback(ctx, "gdrive")


async def _get_gmail_client(ctx: Context):
    """Get Gmail client for the current patient (per-patient isolation)."""
    clients = await _get_patient_clients(ctx)
    if clients:
        return clients[1]
    return _lifespan_fallback(ctx, "gmail_client")


async def _get_calendar_client(ctx: Context):
    """Get Calendar client for the current patient (per-patient isolation)."""
    clients = await _get_patient_clients(ctx)
    if clients:
        return clients[2]
    return _lifespan_fallback(ctx, "calendar_client")


async def _get_patient_clients(ctx: Context) -> tuple | None:
    """Load per-patient GDrive/Gmail/Calendar clients via _create_patient_clients."""
    pid = _get_patient_id(required=False)
    if not pid:
        return None
    db = _get_db(ctx)
    # Import here to avoid circular imports
    from oncofiles.server import _create_patient_clients

    return await _create_patient_clients(db, pid)


def _parse_date(value: str | None) -> date | None:
    """Parse a YYYY-MM-DD date string, raising ValueError with a friendly message."""
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"Invalid date format: '{value}'. Expected YYYY-MM-DD.") from None


def _clamp_limit(limit: int, max_val: int = 200) -> int:
    """Clamp limit to [1, max_val]."""
    return min(max(limit, 1), max_val)


def _doc_to_dict(d: Document) -> dict:
    """Convert a Document to a JSON-serializable dict for tool output."""
    result = {
        "id": d.id,
        "file_id": d.file_id,
        "filename": d.filename,
        "document_date": d.document_date.isoformat() if d.document_date else None,
        "institution": d.institution,
        "category": d.category.value,
        "description": d.description,
        "gdrive_url": _gdrive_url(d.gdrive_id),
        # #1051: the dashboard deep link ("Open in Oncofiles"), ids only
        "dashboard_url": source_refs.dashboard_url(d.id),
    }
    if d.version > 1:
        result["version"] = d.version
    if d.previous_version_id:
        result["previous_version_id"] = d.previous_version_id
    if d.ai_summary:
        result["ai_summary"] = d.ai_summary
    if d.ai_tags:
        result["ai_tags"] = d.ai_tags
    if d.structured_metadata:
        result["structured_metadata"] = json.loads(d.structured_metadata)
    if d.group_id:
        result["group_id"] = d.group_id
        result["part_number"] = d.part_number
        result["total_parts"] = d.total_parts
    if d.split_source_doc_id:
        result["split_source_doc_id"] = d.split_source_doc_id
    return result


def _doc_header(doc: Document) -> str:
    date_str = doc.document_date.isoformat() if doc.document_date else "unknown"
    return (
        f"**{doc.filename}** | {doc.category.value} | {date_str} | {doc.institution or 'unknown'}"
    )


# A document is put inline (the view tool, the lab tools, OCR) only when it is
# an image, a PDF or text, and no longer than the largest file ingest accepts.
# Checked on the STORED size and type before any download, and again on the
# bytes that arrive.
INLINE_MAX_BYTES = 50 * 1024 * 1024
TOO_LARGE = "document_too_large"
NOT_VIEWABLE = "document_type_not_viewable"


def _inline_kind(doc: Document) -> str | None:
    """``image`` | ``pdf`` | ``text`` for a type that may be put inline, else
    None (video, audio, archives, anything unknown)."""
    mime = (doc.mime_type or "").split(";", 1)[0].strip().lower()
    if mime == "application/pdf":
        return "pdf"
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("text/"):
        return "text"
    return None


def inline_refusal(doc: Document) -> str | None:
    """Why this document is never downloaded for an inline view (a reason code
    of ``mcp_errors.REASONS``), or None. Reads the stored row only."""
    if _inline_kind(doc) is None:
        return NOT_VIEWABLE
    if int(doc.size_bytes or 0) > INLINE_MAX_BYTES:
        return TOO_LARGE
    return None


def _pdf_to_images(content_bytes: bytes) -> list[str | Image]:
    """A PDF's pages as JPEG images, rendered in the isolated child
    (``pdf_child.page_jpegs``: page and pixel caps); blocking, so callers run
    it in a worker thread. Pages past the cap are named in a closing note; a
    render that is refused gives one note and no image."""
    from oncofiles.curated import pdf_child

    try:
        jpegs, total = pdf_child.page_jpegs(content_bytes)
    except pdf_child.IsolatedRenderError as exc:
        return [f"[PDF pages not rendered: {exc.code}]"]
    items: list[str | Image] = [Image(data=jpeg, format="jpeg") for jpeg in jpegs]
    if total > len(jpegs):
        items.append(f"[Pages {len(jpegs) + 1}-{total} of {total} are not rendered]")
    return items


def _inline_content(doc: Document, content_bytes: bytes) -> list[str | Image]:
    """Return the appropriate inline content for a document.

    Returns a list of content items. PDFs are converted to per-page JPEG images
    since Claude.ai connectors don't support EmbeddedResource (PDF) content.
    Blocking for a PDF (a child process): call it through ``_inline``.
    """
    kind = _inline_kind(doc)
    if len(content_bytes) > INLINE_MAX_BYTES:
        return [f"[Not shown inline: {TOO_LARGE}]"]
    if kind == "image":
        fmt = doc.mime_type.split("/")[1].split(";", 1)[0].strip().lower()
        return [Image(data=content_bytes, format=fmt)]
    if kind == "pdf":
        return _pdf_to_images(content_bytes)
    if kind == "text":
        return [content_bytes.decode("utf-8", errors="replace")]
    return [f"[Not shown inline: {NOT_VIEWABLE}]"]


async def _served(
    doc: Document, content_bytes: bytes
) -> tuple[bool, list[str | Image], bytes | None]:
    """The ``_try_download`` answer for downloaded bytes: refused when longer
    than the cap (whatever size was stored), else ``_inline_content`` run off
    the event loop."""
    if len(content_bytes) > INLINE_MAX_BYTES:
        return False, [f"[Not shown inline: {TOO_LARGE}]"], None
    items = await asyncio.to_thread(_inline_content, doc, content_bytes)
    return True, items, content_bytes


async def _try_download(
    files: FilesClient,
    doc: Document,
    gdrive: GDriveClient | None = None,
) -> tuple[bool, list[str | Image], bytes | None]:
    """Try to download file content. Falls back to Google Drive if available.

    Returns (success, content_items, raw_bytes).
    """
    # Refused on the stored type and size, before anything is downloaded.
    refusal = inline_refusal(doc)
    if refusal:
        return False, [f"[Not shown inline: {refusal}]"], None

    # 0. A holding-store document (#950 phase 2): the held bytes, never the
    #    Files API or Drive.
    from oncofiles import holding_store

    if holding_store.is_holding_file_id(doc.file_id):
        moved = holding_store.moved_drive_id(doc.structured_metadata)
        if moved:
            # #950 phase 3: a verified copy lives in the patient's Drive; the
            # row is served from there, never from the holding store again.
            if gdrive is None:
                return False, ["[In Google Drive: Drive client not configured]"], None
            try:
                content_bytes = await asyncio.to_thread(
                    gdrive.download, moved, max_bytes=INLINE_MAX_BYTES
                )
            except DownloadTooLargeError:
                return False, [f"[Not shown inline: {TOO_LARGE}]"], None
            except Exception as e:
                return False, [f"[GDrive download failed: {type(e).__name__}]"], None
            return await _served(doc, content_bytes)
        # the request's patient: the row was loaded scoped to it, and the
        # file's associated data binds it to that patient (another one's id
        # never decrypts).
        # Decision (#950 infra review): this read also works AFTER the trial
        # ended, on purpose. It is the person's own document, opened read-only
        # by them; nothing new is stored, and the holding reader (the model)
        # and the holding write path refuse an ended trial
        # (holding_store.check_limits, db.next_holding_extraction).
        pid = _get_patient_id(required=False)
        try:
            content_bytes = await asyncio.to_thread(holding_store.read, doc.file_id, pid)
        except Exception as e:
            return False, [f"[Holding store read failed: {type(e).__name__}]"], None
        return await _served(doc, content_bytes)

    # 1. Try Files API — curated documents are never uploaded there (#603)
    from oncofiles.curated.indexer import is_curated_file_id

    if not is_curated_file_id(doc.file_id):
        try:
            content_bytes = files.download(doc.file_id)
            return await _served(doc, content_bytes)
        except Exception:
            logger.debug("Files API download failed for %s", doc.file_id)

    # 2. Fallback: Google Drive (the only source of a Drive-only document, #777)
    if gdrive and doc.gdrive_id:
        try:
            try:
                content_bytes = await asyncio.to_thread(
                    gdrive.download, doc.gdrive_id, max_bytes=INLINE_MAX_BYTES
                )
            except DownloadTooLargeError:
                return False, [f"[Not shown inline: {TOO_LARGE}]"], None
            except Exception:
                # A Google Doc/Sheet/Slides has no binary content: the sync import
                # registers it as a PDF, so export it as one (as _enhance_document does).
                if doc.mime_type != "application/pdf":
                    raise
                content_bytes = await asyncio.to_thread(
                    gdrive.export_google_doc, doc.gdrive_id, "application/pdf"
                )
            return await _served(doc, content_bytes)
        except Exception as e:
            # #1618: the exception class only, never its text
            return False, [f"[GDrive download also failed: {type(e).__name__}]"], None

    if not doc.gdrive_id:
        return False, ["[Not downloadable. No gdrive_id for fallback — see #35]"], None
    return False, ["[Not downloadable. GDrive client not configured — see #35]"], None


def _extract_pdf_text(content_bytes: bytes) -> list[str] | None:
    """Try to extract embedded text from a PDF.

    Returns list of per-page text if PDF has substantial embedded text,
    or None if the PDF appears to be scanned (no text) or cannot be read
    within the limits. The PDF is opened in the isolated child
    (``pdf_child.page_texts``); blocking, so async callers run it in a worker
    thread.
    """
    from oncofiles.curated import pdf_child

    try:
        texts = pdf_child.page_texts(content_bytes)
    except pdf_child.IsolatedRenderError:
        return None
    pages_with_text = sum(1 for text in texts if len(text) > 50)  # non-trivial text
    # If majority of pages have text, it's a text PDF
    return texts if pages_with_text > len(texts) / 2 else None


def _resize_image_if_needed(image: Image, max_b64_bytes: int = 5_200_000) -> Image:
    """Resize image if its base64 encoding would exceed API limit (5MB).

    JPEG recompression bloats sizes, so we scale aggressively to stay under limit.
    The size comes from the file header first (``image_header``: an unknown or
    oversized canvas raises ``ValueError`` before anything is decoded) and the
    decode itself runs in the isolated child (``pdf_child.shrink_jpeg``);
    blocking, so async callers run it in a worker thread.
    """
    if (len(image.data) + 2) // 3 * 4 <= max_b64_bytes:
        return image
    from oncofiles import image_header
    from oncofiles.curated import pdf_child

    size = image_header.dimensions(image.data)
    if not size or size[0] * size[1] > image_header.MAX_DECODE_PIXELS:
        raise ValueError("image_too_large")
    # Target 3MB raw JPEG (well under 5MB b64 even after recompression bloat)
    scale = min(0.7, (3_000_000 / len(image.data)) ** 0.5)
    try:
        return Image(data=pdf_child.shrink_jpeg(image.data, scale), format="jpeg")
    except pdf_child.IsolatedRenderError as exc:
        raise ValueError(exc.code) from None


async def _ensure_ocr_text(
    db: Database,
    doc: Document,
    content_items: list[str | Image],
    content_bytes: bytes | None = None,
) -> list[str]:
    """Get text for a document: cache -> PDF native text -> Vision OCR.

    Returns a list of extracted text strings (one per page).
    """
    # 1. Check cache
    if await db.has_ocr_text(doc.id):
        pages = await db.get_ocr_pages(doc.id)
        return [p["extracted_text"] for p in pages]

    # 2. For PDFs, try native text extraction first (free, fast)
    if doc.mime_type == "application/pdf" and content_bytes:
        pdf_texts = await asyncio.to_thread(_extract_pdf_text, content_bytes)
        if pdf_texts:
            for page_num, text in enumerate(pdf_texts, start=1):
                await db.save_ocr_page(doc.id, page_num, text, "pymupdf-native")
            return pdf_texts

    # Curated documents get their text only from the local-model sidecar
    # (indexed as document_pages); never a cloud Vision OCR fallback (#603).
    from oncofiles.curated.indexer import is_curated_file_id

    if is_curated_file_id(doc.file_id):
        return []

    # 3. Fall back to Vision OCR for scanned docs / images
    images = [item for item in content_items if isinstance(item, Image)]
    if not images:
        return []

    texts = []
    for page_num, image in enumerate(images, start=1):
        try:
            resized = await asyncio.to_thread(_resize_image_if_needed, image)
        except ValueError:
            continue  # an image that cannot be decoded within the limits: no OCR
        text = extract_text_from_image(resized, db=db, document_id=doc.id)
        await db.save_ocr_page(doc.id, page_num, text, OCR_MODEL)
        texts.append(text)

    return texts


async def _check_baseline_labs(db: Database, patient_id: str | None = None) -> str | None:
    """Check if pre-treatment baseline labs exist. Returns warning if missing."""
    from oncofiles.models import TreatmentEventQuery

    pid = patient_id if patient_id is not None else _get_patient_id()
    events = await db.list_treatment_events(
        TreatmentEventQuery(event_type="chemo", limit=1), patient_id=pid
    )
    if not events:
        return None

    # Get earliest chemo event date
    all_chemo = await db.list_treatment_events(
        TreatmentEventQuery(event_type="chemo", limit=200), patient_id=pid
    )
    if not all_chemo:
        return None

    earliest = min(e.event_date for e in all_chemo)
    baseline_labs = await db.get_labs_before_date(earliest.isoformat(), patient_id=pid)
    if not baseline_labs:
        return (
            f"**WARNING: BASELINE LABS MISSING** — No pre-treatment lab results found "
            f"before first chemo cycle ({earliest.isoformat()}). Baseline values are "
            f"essential for trend analysis and toxicity grading."
        )
    return None

"""Stable error contract of the MCP server (#1391, epic #1386; same shape as DingoDot).

A failed tool call answers ``isError: true`` and carries the same object in
``structuredContent`` and, as compact JSON, in its one text block::

    {"error": {"code": "NOT_FOUND", "message": "...", "retryable": false,
               "hint": "...", "docs_url": "https://.../docs/errors.md#not_found",
               "correlation_id": "req_0123456789abcdef0123", "reason": "not_found"}}

* ``code`` is one of the closed UPPER_SNAKE ``ErrorCode`` values; ``message``,
  ``retryable`` and ``hint`` are the static texts of ``SPECS``. No field ever
  carries the text of an exception, SQL, a path, a patient id or a value:
  what really happened is in the server log under the same ``correlation_id``.
* ``reason`` (optional) is one of the closed lowercase codes of ``REASONS``:
  the code a tool used to return as ``{"error": "<code>"}``, so clients that
  matched it keep a stable key.
* ``correlation_id`` is ``req_<20 hex>``. On ``/mcp`` it is minted by
  ``RequestIdMiddleware`` and sent as the ``x-request-id`` response header of
  every answer of that path (the 401 included, whose OAuth body stays
  FastMCP's own); in-process and on stdio the tool middleware mints one.
* A tool result that is a JSON object whose ``error`` is a known lowercase
  code (``REASONS``) is answered in the envelope too, with the code as
  ``reason``; the object's other top-level keys (``current_version``,
  ``record_id``, a refused import's report ...) stay next to ``error``. The
  in-process callers (the dashboard chat, ``chat/tools.py``) call the tool
  functions directly and keep reading the old shape.

``classify`` is the one place where exceptions and the former refusal
sentences are mapped to a code. ``docs/errors.md`` is generated from ``SPECS``
and ``REASONS`` (``python -m oncofiles.mcp_errors --markdown``); a test fails
when it drifts.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import sqlite3
import sys
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from fastmcp.exceptions import DisabledError, NotFoundError, ToolError
from fastmcp.exceptions import ValidationError as FastMCPValidationError
from fastmcp.server.middleware import Middleware
from fastmcp.tools.base import ToolResult
from mcp.types import TextContent
from pydantic import ValidationError as PydanticValidationError

logger = logging.getLogger(__name__)

DOCS_URL = "https://github.com/peter-fusek/oncofiles/blob/main/docs/errors.md"
REQUEST_ID_HEADER = "x-request-id"
# The one path whose answers carry the header and the HTTP-level envelope.
MCP_PATH = "/mcp"


class ErrorCode(StrEnum):
    PATIENT_NOT_ACCESSIBLE = "PATIENT_NOT_ACCESSIBLE"
    PATIENT_REQUIRED = "PATIENT_REQUIRED"
    NOT_FOUND = "NOT_FOUND"
    INVALID_PARAMETER = "INVALID_PARAMETER"
    VERSION_CONFLICT = "VERSION_CONFLICT"
    PRECONDITION_FAILED = "PRECONDITION_FAILED"
    NOT_PERMITTED = "NOT_PERMITTED"
    SCOPE_INSUFFICIENT = "SCOPE_INSUFFICIENT"
    HUMAN_APPROVAL_REQUIRED = "HUMAN_APPROVAL_REQUIRED"
    NOT_CONNECTED = "NOT_CONNECTED"
    FEATURE_DISABLED = "FEATURE_DISABLED"
    TOOL_NOT_AVAILABLE = "TOOL_NOT_AVAILABLE"
    NOT_AVAILABLE_FOR_PATIENT_KIND = "NOT_AVAILABLE_FOR_PATIENT_KIND"
    CELL_MISMATCH = "CELL_MISMATCH"
    BUSY = "BUSY"
    QUOTA_EXCEEDED = "QUOTA_EXCEEDED"
    CONTENT_EXCLUDED = "CONTENT_EXCLUDED"
    RATE_LIMITED = "RATE_LIMITED"
    REQUEST_TOO_LARGE = "REQUEST_TOO_LARGE"
    TEMPORARILY_UNAVAILABLE = "TEMPORARILY_UNAVAILABLE"
    INTERNAL_ERROR = "INTERNAL_ERROR"


@dataclass(frozen=True)
class Spec:
    """Static texts of one code. ``when`` is for the documentation only;
    ``reserved`` = no path returns it yet."""

    message: str
    retryable: bool
    hint: str
    when: str
    reserved: bool = False


E = ErrorCode
SPECS: dict[ErrorCode, Spec] = {
    E.PATIENT_NOT_ACCESSIBLE: Spec(
        # the legacy prefix of tools/_helpers._patient_not_accessible_message
        # stays, so string checks of existing clients still match
        "Patient not found or access denied.",
        False,
        "Use list_patients() or whoami() to see the patients available to you, and pass one of "
        "their slugs as patient_slug.",
        "The patient_slug is unknown, misspelled, or a patient this caller may not read. The "
        "answer is the same in every case.",
    ),
    E.PATIENT_REQUIRED: Spec(
        "No patient is selected for this call.",
        False,
        "Pass patient_slug, or call list_patients() and select_patient(). If no patient is "
        "listed, sign in at https://oncofiles.com/dashboard with the Google account that is the "
        "patient's caregiver, then reconnect the connector.",
        "The tool needs a patient and the caller is bound to none.",
    ),
    E.NOT_FOUND: Spec(
        "The item does not exist for this patient.",
        False,
        "Take ids from a listing tool of the same patient (search_documents, timeline, "
        "outreach_list ...); never invent an id.",
        "An id or name that is not an item of the patient: unknown, deleted, or of another "
        "patient. The answer is the same in every case.",
    ),
    E.INVALID_PARAMETER: Spec(
        "A parameter is missing or has an invalid value.",
        False,
        "Correct the parameter (see `param` when present and the tool's input schema) and call "
        "again.",
        "An argument does not match the input schema or a format the tool checks. `param` "
        "names the parameter when it is known; `reason` names the rule.",
    ),
    E.VERSION_CONFLICT: Spec(
        "The item was changed by someone else since you read it.",
        False,
        "Read the item again and retry with its current version (`current_version`).",
        "A write with `expected_version` that no longer matches the stored version.",
    ),
    E.PRECONDITION_FAILED: Spec(
        "The item is not in a state this action applies to.",
        False,
        "Read the item again; `reason` names the missing condition.",
        "The action needs a state the item does not have (for example a document that is not "
        "waiting for review).",
    ),
    E.NOT_PERMITTED: Spec(
        "This caller may not perform this action.",
        False,
        "Do not retry. The patient's caregiver or the operator can do it in the dashboard.",
        "The action needs another role (admin, the patient's caregiver), or onboarding is not "
        "open for this account.",
    ),
    E.SCOPE_INSUFFICIENT: Spec(
        "The credentials of this call do not include the needed scope.",
        False,
        "Ask the patient's caregiver for a key with the needed scope.",
        "Reserved for builder API keys with scopes (#1386).",
        reserved=True,
    ),
    E.HUMAN_APPROVAL_REQUIRED: Spec(
        "This step needs the approval of a person in the Oncofiles dashboard.",
        False,
        "Tell the person what you prepared and ask them to approve it in the dashboard; do not "
        "try another way.",
        "Reserved for later write tools whose result a person confirms.",
        reserved=True,
    ),
    E.NOT_CONNECTED: Spec(
        "The needed account or folder is not connected.",
        False,
        "Ask the caregiver to connect Google Drive (or sign in to Google again) in the dashboard.",
        "Google Drive, Gmail or Calendar is not connected for the patient, needs a new sign-in, "
        "or the folder is not a curated patient folder.",
    ),
    E.FEATURE_DISABLED: Spec(
        "This feature is switched off on this server.",
        False,
        "Do not retry; use another tool or ask the operator.",
        "A runtime switch of the server turns the feature off.",
    ),
    E.TOOL_NOT_AVAILABLE: Spec(
        "Unknown tool: it is not available on this endpoint.",
        False,
        "Call tools/list and use a listed tool.",
        "The tool name is unknown, retired, or not served on this endpoint.",
    ),
    E.NOT_AVAILABLE_FOR_PATIENT_KIND: Spec(
        "This tool does not apply to this kind of patient.",
        False,
        "Use the tools listed for this patient.",
        "Reserved for tools that serve only some patient types.",
        reserved=True,
    ),
    E.CELL_MISMATCH: Spec(
        "This server does not serve the patient.",
        False,
        "Use the server address given for this patient; do not retry here.",
        "Reserved for separate deployments (demo and real patients are served apart).",
        reserved=True,
    ),
    E.BUSY: Spec(
        "Other work for this patient is running; nothing was changed.",
        True,
        "Retry in a few minutes.",
        "A curated run, a background job or another request of the same kind holds the patient.",
    ),
    E.QUOTA_EXCEEDED: Spec(
        "A usage limit is reached.",
        False,
        "Wait until the limit resets (usually the next day) or ask the operator.",
        "A per-patient or per-day limit of the tool (documents, turns, pages) is used up.",
    ),
    E.CONTENT_EXCLUDED: Spec(
        "This content is excluded from processing.",
        False,
        "Do not retry; the item stays in the patient's records but is never read here.",
        "Raw genotype data or a document marked exclude_extract.",
    ),
    E.RATE_LIMITED: Spec(
        "Too many requests.",
        True,
        "Wait the number of seconds in `rate_limit.retry_after` (also sent as the Retry-After "
        "header), then retry.",
        "The request limit of /mcp was exceeded. Returned by the HTTP layer with status 429, "
        "before any tool runs.",
    ),
    E.REQUEST_TOO_LARGE: Spec(
        "The request body is too large.",
        False,
        "Send a smaller request.",
        "The body of a /mcp request is over the limit. Returned by the HTTP layer with status 413.",
    ),
    E.TEMPORARILY_UNAVAILABLE: Spec(
        "A dependency of the service did not answer.",
        True,
        "Retry after a short pause; if it persists, report the correlation_id to the maintainer.",
        "The database, Google or the network did not answer in time.",
    ),
    E.INTERNAL_ERROR: Spec(
        "The tool failed; details are kept in the server log only.",
        False,
        "Check the arguments against the tool's input schema. If they are right, do not retry "
        "in a loop: report the correlation_id to the maintainer.",
        "Anything else. The cause is never returned to the caller; the maintainer finds it in "
        "the server log by the correlation id.",
    ),
}
assert set(SPECS) == set(ErrorCode)  # noqa: S101 - every code has its texts

# The closed set of lowercase codes tools return today as {"error": "<code>"}
# (and the outreach rule codes), each with its contract code. A returned code
# outside this map stays unconverted; tests/test_1391_mcp_errors.py fails when
# a tool module returns a literal code that is not listed.
REASONS: dict[str, ErrorCode] = {
    # not found (an unknown and a foreign id answer the same)
    "archived": E.PRECONDITION_FAILED,
    "demo_read_only": E.TOOL_NOT_AVAILABLE,
    "feature_disabled": E.FEATURE_DISABLED,
    "patient_not_allowed": E.FEATURE_DISABLED,  # #1456: patient not on the allowlist
    "file_not_found": E.NOT_FOUND,  # #1456: operator import file missing
    "bad_file_name": E.INVALID_PARAMETER,  # #1456: not a plain file name
    "invalid_capture": E.INVALID_PARAMETER,  # #1456: a DTC capture file refused
    "human_approval_required": E.HUMAN_APPROVAL_REQUIRED,
    "identity_field_locked": E.NOT_PERMITTED,  # name, birth date, patient type
    "key_scope_insufficient": E.SCOPE_INSUFFICIENT,
    "not_found": E.NOT_FOUND,
    "record_not_found": E.NOT_FOUND,
    "label_not_found": E.NOT_FOUND,
    "use_correct_fact": E.PRECONDITION_FAILED,
    "wrong_patient": E.NOT_FOUND,
    "unknown_calendar": E.NOT_FOUND,
    "unknown_lead": E.NOT_FOUND,
    "unknown_document": E.NOT_FOUND,
    "no_matching_documents": E.NOT_FOUND,
    "no_matching_questions": E.NOT_FOUND,
    "no_candidate": E.NOT_FOUND,
    # patient (#1415: the codes of the converted free-text returns)
    "patient_not_accessible": E.PATIENT_NOT_ACCESSIBLE,
    "patient_slug_required": E.PATIENT_REQUIRED,
    # invalid input
    "invalid": E.INVALID_PARAMETER,
    "invalid_input": E.INVALID_PARAMETER,
    "invalid_items": E.INVALID_PARAMETER,
    "invalid_json": E.INVALID_PARAMETER,
    "invalid_request": E.INVALID_PARAMETER,
    "invalid_since": E.INVALID_PARAMETER,
    "invalid_value": E.INVALID_PARAMETER,
    "bad_request": E.INVALID_PARAMETER,
    "empty_query": E.INVALID_PARAMETER,
    "empty_body": E.INVALID_PARAMETER,
    "question_file_invalid": E.INVALID_PARAMETER,
    "unknown_body_region": E.INVALID_PARAMETER,
    "unknown_field": E.INVALID_PARAMETER,
    "missing_field": E.INVALID_PARAMETER,
    "too_long": E.INVALID_PARAMETER,
    "too_many": E.INVALID_PARAMETER,
    "duplicate": E.INVALID_PARAMETER,
    "external_id_taken": E.INVALID_PARAMETER,
    "expected_version_required": E.INVALID_PARAMETER,
    "birth_date_field": E.INVALID_PARAMETER,
    "birth_date_text": E.INVALID_PARAMETER,
    "birth_number": E.INVALID_PARAMETER,
    "private_contact": E.INVALID_PARAMETER,
    "clinical_value": E.INVALID_PARAMETER,
    "invalid_base64": E.INVALID_PARAMETER,
    "invalid_category": E.INVALID_PARAMETER,
    "invalid_date": E.INVALID_PARAMETER,
    "invalid_folder_id": E.INVALID_PARAMETER,
    "not_a_folder": E.INVALID_PARAMETER,
    "file_too_large": E.INVALID_PARAMETER,
    # upload_document (#1618): the dashboard upload's type and content checks
    "type_not_allowed": E.INVALID_PARAMETER,
    "empty_file": E.INVALID_PARAMETER,
    "content_mismatch": E.INVALID_PARAMETER,
    # view_document: refused on the stored size / type, before any download
    "document_too_large": E.PRECONDITION_FAILED,
    "document_type_not_viewable": E.PRECONDITION_FAILED,
    "token_exchange_failed": E.INVALID_PARAMETER,
    "folder_owner_unknown": E.INVALID_PARAMETER,
    "override_on_write": E.INVALID_PARAMETER,
    "query_rejected": E.INVALID_PARAMETER,
    # state
    "conflict": E.VERSION_CONFLICT,
    "verdict_not_allowed": E.INVALID_PARAMETER,  # #1496: a care option's verdict rule
    "not_in_review": E.PRECONDITION_FAILED,
    "no_sidecar": E.PRECONDITION_FAILED,
    "hard_check": E.PRECONDITION_FAILED,
    "not_in_trash": E.PRECONDITION_FAILED,
    "already_assigned": E.PRECONDITION_FAILED,
    "container_folder": E.PRECONDITION_FAILED,
    "no_text": E.PRECONDITION_FAILED,
    "no_birth_date": E.PRECONDITION_FAILED,
    "no_other_folder": E.PRECONDITION_FAILED,
    "busy": E.BUSY,
    "export_busy": E.BUSY,
    "stopping": E.BUSY,
    # permission
    "forbidden": E.NOT_PERMITTED,
    "read_only": E.NOT_PERMITTED,
    # #1557 record targeting (record_target): which record a write lands in
    "record_required": E.PATIENT_REQUIRED,
    "record_mismatch": E.PRECONDITION_FAILED,
    "subject_unknown": E.PRECONDITION_FAILED,
    "write_not_allowed": E.NOT_PERMITTED,
    "unauthorized": E.NOT_PERMITTED,
    "session_required": E.NOT_PERMITTED,
    "onboarding_closed": E.NOT_PERMITTED,
    "legacy_sync_admin_only": E.NOT_PERMITTED,
    "drive_upload_refused": E.NOT_PERMITTED,
    "google_link_refused": E.NOT_PERMITTED,
    "folder_not_accessible": E.NOT_PERMITTED,
    "permission_denied": E.NOT_PERMITTED,
    # connections and switches
    "drive_not_connected": E.NOT_CONNECTED,
    "needs_reauth": E.NOT_CONNECTED,
    "not_curated": E.NOT_CONNECTED,
    "no_sync_folder": E.NOT_CONNECTED,
    "auth_failed": E.NOT_CONNECTED,
    "folder_not_found": E.NOT_CONNECTED,
    "source_disabled": E.FEATURE_DISABLED,
    "oauth_not_configured": E.FEATURE_DISABLED,
    "cloud_ai_disabled": E.FEATURE_DISABLED,
    "local_model_not_configured": E.FEATURE_DISABLED,
    "deprecated": E.TOOL_NOT_AVAILABLE,
    # limits and content
    "daily_limit": E.QUOTA_EXCEEDED,
    "record_limit": E.QUOTA_EXCEEDED,
    "signup_capacity": E.QUOTA_EXCEEDED,
    "document_limit": E.QUOTA_EXCEEDED,
    "raw_genotype_excluded": E.CONTENT_EXCLUDED,
    "rate_limited": E.RATE_LIMITED,
    "body_too_large": E.REQUEST_TOO_LARGE,
    # failures
    "drive_failed": E.TEMPORARILY_UNAVAILABLE,
    "google_failed": E.TEMPORARILY_UNAVAILABLE,
    "network_unavailable": E.TEMPORARILY_UNAVAILABLE,
    "upload_failed": E.TEMPORARILY_UNAVAILABLE,
    "download_failed": E.TEMPORARILY_UNAVAILABLE,
    "drive_error": E.TEMPORARILY_UNAVAILABLE,
    "clinical_trials_failed": E.TEMPORARILY_UNAVAILABLE,
    "query_timeout": E.TEMPORARILY_UNAVAILABLE,
    "store_failed": E.INTERNAL_ERROR,
    "internal": E.INTERNAL_ERROR,
    "sync_failed": E.INTERNAL_ERROR,
    "lab_fetch_failed": E.INTERNAL_ERROR,
    "query_db_execution_failed": E.INTERNAL_ERROR,
    "pre_store_failed": E.INTERNAL_ERROR,
    # #1415 part 3 (tools/curated.py): existing snake_case codes kept byte for byte
    "preview_required": E.PRECONDITION_FAILED,  # #1415 part 3: a real run needs a fresh preview
    "index_stale": E.PRECONDITION_FAILED,  # #1415 part 3: sidecar / source changed since the index
    "since_missing": E.PRECONDITION_FAILED,  # #1415 part 3: AUTO_EXTRACT_SINCE unset
    "rss_limit": E.TEMPORARILY_UNAVAILABLE,  # #1415 part 3: memory above the job limit
    "tesseract_profile_disabled": E.FEATURE_DISABLED,  # #1415 part 3
    "asr_unavailable": E.FEATURE_DISABLED,  # #1415 part 3: speech-to-text off
    "model_not_allowed": E.INVALID_PARAMETER,  # #1415 part 3: not in the LiteLLM model list
    "model_state_unknown": E.TEMPORARILY_UNAVAILABLE,  # #1415 part 3: model list unreadable
    "no_front_matter": E.PRECONDITION_FAILED,  # #1415 part 3: confirm-review refusals
    "override_blocked": E.PRECONDITION_FAILED,  # #1415 part 3
    "override_present": E.PRECONDITION_FAILED,  # #1415 part 3
    "override_not_recognised": E.PRECONDITION_FAILED,  # #1415 part 3
    "sidecar_unreadable": E.PRECONDITION_FAILED,  # #1415 part 3
    "backup_not_in_logs": E.PRECONDITION_FAILED,  # #1415 part 3: restore refusals
    "backup_not_of_this_document": E.PRECONDITION_FAILED,  # #1415 part 3
    "candidate_malformed": E.PRECONDITION_FAILED,  # #1415 part 3
    "not_utf8": E.PRECONDITION_FAILED,  # #1415 part 3
    "not_tesseract_sidecar": E.PRECONDITION_FAILED,  # #1415 part 3
    "near_empty_unknown_ink": E.PRECONDITION_FAILED,  # #1415 part 3: restore refusal (reocr)
    # #1559: chat tidy needs_info codes (the item is not kept; ask the person)
    "unit_missing": E.INVALID_PARAMETER,
    "date_ambiguous": E.INVALID_PARAMETER,
    "name_unrecognised": E.INVALID_PARAMETER,
    "value_not_in_quote": E.INVALID_PARAMETER,
    "implausible_value": E.INVALID_PARAMETER,
    "several_values": E.INVALID_PARAMETER,
    "not_personal": E.INVALID_PARAMETER,
    # #1559: chat tidy refusals (nothing of the item is kept)
    "insurance_number": E.INVALID_PARAMETER,
    "credential_in_text": E.INVALID_PARAMETER,
    # #1560 health facts tools (chat_store.ChatStoreError codes + gating)
    "feature_not_enabled_for_account": E.FEATURE_DISABLED,
    "too_many_items": E.INVALID_PARAMETER,
    "invalid_item": E.INVALID_PARAMETER,
    "external_id_reused": E.PRECONDITION_FAILED,
    "live_cap_reached": E.QUOTA_EXCEEDED,
    "not_retractable": E.NOT_PERMITTED,
    "storage_key_missing": E.TEMPORARILY_UNAVAILABLE,
}

BUILDER_DOCS_URL = "https://oncofiles.com/docs/builders"


@dataclass(frozen=True)
class ReasonText:
    """Fixed texts of ONE reason that say more than its code's (static, like
    ``SPECS``; ``docs_url`` replaces the code's anchor)."""

    message: str
    hint: str
    docs_url: str


# #1588: the read-only demo (play cell). The code stays TOOL_NOT_AVAILABLE; the
# texts tell a first-time client what does work there and how to get the rest.
REASON_TEXTS: dict[str, ReasonText] = {
    "demo_read_only": ReasonText(
        "This tool is listed but not served on the read-only demo.",
        "The demo answers read tools on one invented patient: whoami, list_patients, "
        "patient_overview, fact_catalog, fact_series, timeline, visit_brief, dashboard_feed, "
        "search_documents, document_detail, document_text. For your own records add "
        "https://oncofiles.com/mcp as a custom connector and sign in with Google.",
        BUILDER_DOCS_URL,
    ),
    "identity_field_locked": ReasonText(
        "The patient's name, date of birth and patient type cannot be changed by an assistant.",
        "Nothing was written. Send the other fields without this one. If the stored value is "
        "wrong, tell the person to write to the support address on the website.",
        BUILDER_DOCS_URL,
    ),
}
assert set(REASON_TEXTS) <= set(REASONS)  # noqa: S101 - only known reasons have texts

_REASON_SHAPE = re.compile(r"[a-z][a-z0-9_]{0,48}")
_PARAMETER = re.compile(r"[a-z][a-z0-9_]{0,40}")
_CORRELATION = re.compile(r"req_[0-9a-f]{20}")
_TOOL_NAME = re.compile(r"[A-Za-z0-9_]{1,64}")

# Former refusal sentences raised as ValueError -> code. Matched against the
# text of the exception; the text itself is never returned.
LEGACY_SENTENCES: tuple[tuple[re.Pattern[str], ErrorCode], ...] = tuple(
    (re.compile(p), code)
    for p, code in (
        (r"^Patient not found or access denied", E.PATIENT_NOT_ACCESSIBLE),
        (r"^No patient (selected|access resolved)", E.PATIENT_REQUIRED),
        (r"requires admin scope", E.NOT_PERMITTED),
        (r"^Invalid date format", E.INVALID_PARAMETER),
        (r"^invalid cursor", E.INVALID_PARAMETER),
        (r"^[a-z_]+ must be ", E.INVALID_PARAMETER),
        (r"^At most \d+ ", E.INVALID_PARAMETER),
        (r"^Tag longer than", E.INVALID_PARAMETER),
        (r"^Unknown tool", E.TOOL_NOT_AVAILABLE),
    )
)

# Exceptions recognised by their class name (any class in the MRO), so this
# module imports none of the modules that define them.
_CLASS_CODES: dict[str, ErrorCode] = {
    "CloudForbiddenError": E.FEATURE_DISABLED,
    "DriveWriteBlockedError": E.NOT_PERMITTED,
    "DriveWriteRefusedError": E.NOT_PERMITTED,
    "LocalLLMLaneBusyError": E.BUSY,
}

# Correlation id of the request in progress; set by the outermost layer that
# owns it (``RequestIdMiddleware`` on /mcp, else the tool middleware).
CORRELATION_ID: ContextVar[str | None] = ContextVar("oncofiles_correlation_id", default=None)


def new_correlation_id() -> str:
    return "req_" + secrets.token_hex(10)


def valid_correlation_id(value: object) -> bool:
    return isinstance(value, str) and _CORRELATION.fullmatch(value) is not None


def current_correlation_id() -> str:
    """The id of the request in progress, else a fresh one."""
    cid = CORRELATION_ID.get()
    return cid if valid_correlation_id(cid) else new_correlation_id()


def docs_url(code: ErrorCode) -> str:
    return f"{DOCS_URL}#{code.value.lower()}"


class McpError(ToolError):
    """A refusal or failure with a code of the contract. The exception text is
    the static message of the code; ``reason`` must be a key of ``REASONS``;
    ``param`` a parameter name (checked against the tool's own schema before
    it is shown)."""

    def __init__(
        self, code: ErrorCode, *, reason: str | None = None, param: str | None = None
    ) -> None:
        self.code = ErrorCode(code)
        self.reason = reason if reason in REASONS else None
        self.param = param if isinstance(param, str) and _PARAMETER.fullmatch(param) else None
        super().__init__(f"{self.code.value}: {SPECS[self.code].message}")


def _validation_param(error: BaseException) -> str | None:
    pyd = error if isinstance(error, PydanticValidationError) else error.__cause__
    if not isinstance(pyd, PydanticValidationError):
        return None
    try:
        loc = pyd.errors(include_url=False, include_context=False, include_input=False)[0]["loc"]
    except Exception:  # noqa: BLE001 - an unreadable validation error is still invalid input
        return None
    return loc[0] if loc and isinstance(loc[0], str) else None


def _classify_one(error: BaseException) -> McpError | None:
    if isinstance(error, McpError):
        return error
    names = {cls.__name__ for cls in type(error).__mro__}
    for name, code in _CLASS_CODES.items():
        if name in names:
            return McpError(code)
    if isinstance(error, (NotFoundError, DisabledError)):
        return McpError(E.TOOL_NOT_AVAILABLE)
    if isinstance(error, (FastMCPValidationError, PydanticValidationError)):
        return McpError(E.INVALID_PARAMETER, param=_validation_param(error))
    if isinstance(error, sqlite3.OperationalError | TimeoutError | ConnectionError):
        return McpError(E.TEMPORARILY_UNAVAILABLE)
    try:
        from oncofiles.network_errors import is_network_unavailable

        if is_network_unavailable(error):
            return McpError(E.TEMPORARILY_UNAVAILABLE)
    except Exception:  # noqa: BLE001, S110 - the classifier itself must never fail
        pass
    if isinstance(error, (ToolError, ValueError, LookupError)):
        try:
            text = str(error)
        except Exception:  # noqa: BLE001 - an unprintable exception has no known sentence
            return None
        for pattern, code in LEGACY_SENTENCES:
            if pattern.search(text):
                return McpError(code)
    return None


def classify(error: BaseException) -> McpError:
    """The contract error for any exception: the first link of the cause chain
    with a known meaning, else ``INTERNAL_ERROR``. Nothing of the exception
    text is copied into the result."""
    link: BaseException | None = error
    for _ in range(8):
        if link is None:
            break
        known = _classify_one(link)
        if known is not None:
            return known
        link = link.__cause__ or (None if link.__suppress_context__ else link.__context__)
    return McpError(E.INTERNAL_ERROR)


def root_type(error: BaseException) -> str:
    """Type name of the innermost cause, for the server log (never the text)."""
    link = error
    for _ in range(8):
        if link.__cause__ is None:
            break
        link = link.__cause__
    return type(link).__name__


def envelope(
    code: ErrorCode,
    correlation_id: str,
    *,
    reason: str | None = None,
    param: str | None = None,
    rate_limit: dict | None = None,
) -> dict:
    """The error object: static texts, a closed reason, a checked parameter
    name and numbers only."""
    code = ErrorCode(code)
    spec = SPECS[code]
    own = REASON_TEXTS.get(reason) if isinstance(reason, str) else None
    body: dict[str, Any] = {
        "code": code.value,
        "message": own.message if own else spec.message,
        "retryable": spec.retryable,
        "hint": own.hint if own else spec.hint,
        "docs_url": own.docs_url if own else docs_url(code),
        "correlation_id": correlation_id
        if valid_correlation_id(correlation_id)
        else new_correlation_id(),
    }
    if reason in REASONS:
        body["reason"] = reason
    if isinstance(param, str) and _PARAMETER.fullmatch(param):
        body["param"] = param
    if rate_limit is not None:
        body["rate_limit"] = {k: int(v) for k, v in rate_limit.items() if isinstance(v, int)}
    return {"error": body}


def dumps(body: dict) -> str:
    return json.dumps(body, ensure_ascii=True, separators=(",", ":"))


def error_result(body: dict) -> ToolResult:
    """A tool result with ``isError``: ``body`` as structured content and as
    the one text block, byte for byte the same JSON."""
    return ToolResult(
        content=[TextContent(type="text", text=dumps(body))],
        structured_content=body,
        is_error=True,
    )


def http_body(code: ErrorCode, correlation_id: str, *, rate_limit: dict | None = None) -> bytes:
    """The JSON body of an HTTP-level refusal of /mcp (429, 413)."""
    return dumps(envelope(code, correlation_id, rate_limit=rate_limit)).encode()


def returned_error(result: ToolResult) -> tuple[str, dict] | None:
    """A result whose one text block is a JSON object with a known lowercase
    ``error`` code (``REASONS``): (reason, the other top-level keys). Anything
    else (a free-text error, a list, an unknown code) is None."""
    content = result.content
    if result.is_error or len(content) != 1 or not isinstance(content[0], TextContent):
        return None
    text = content[0].text
    if not text.startswith("{") or '"error"' not in text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    reason = data.get("error")
    if not isinstance(reason, str) or not _REASON_SHAPE.fullmatch(reason):
        return None
    if reason not in REASONS:
        return None
    return reason, {k: v for k, v in data.items() if k != "error"}


def is_failure(code: ErrorCode) -> bool:
    """A failure of the service (logged as an error) vs a refusal of the call."""
    return code in (E.INTERNAL_ERROR, E.TEMPORARILY_UNAVAILABLE)


def _log_line(tool: str, code: ErrorCode, reason: str | None, kind: str, cid: str) -> None:
    shown = tool if _TOOL_NAME.fullmatch(tool) else "?"
    status = "error" if is_failure(code) else "refused"
    level = logging.WARNING if is_failure(code) else logging.INFO
    logger.log(
        level,
        "mcp tool=%s status=%s code=%s reason=%s type=%s id=%s",
        shown,
        status,
        code.value,
        reason or "-",
        kind,
        cid,
    )


class ErrorContract(Middleware):
    """FastMCP middleware (outermost): every raised error of a tool call and
    every returned ``{"error": "<known code>"}`` becomes the envelope with one
    log line under the same correlation id."""

    async def on_call_tool(self, context, call_next):
        cid = CORRELATION_ID.get()
        token = None
        if not valid_correlation_id(cid):
            cid = new_correlation_id()
            token = CORRELATION_ID.set(cid)
        name = str(getattr(context.message, "name", "") or "")
        try:
            try:
                result = await call_next(context)
            except Exception as exc:  # noqa: BLE001 - every failure is answered in the contract
                error = classify(exc)
                param = error.param
                if param is not None and not await _is_tool_param(context, name, param):
                    param = None
                _log_line(name, error.code, error.reason, root_type(exc), cid)
                return error_result(envelope(error.code, cid, reason=error.reason, param=param))
            found = returned_error(result) if isinstance(result, ToolResult) else None
            if found is None:
                return result
            reason, extra = found
            code = REASONS[reason]
            body = envelope(code, cid, reason=reason)
            body.update(extra)
            _log_line(name, code, reason, "returned", cid)
            return error_result(body)
        finally:
            if token is not None:
                CORRELATION_ID.reset(token)


async def _is_tool_param(context, name: str, param: str) -> bool:
    """``param`` is a property of the called tool's input schema."""
    try:
        server = context.fastmcp_context.fastmcp
        tool = await server.get_tool(name)
        return param in ((tool.parameters or {}).get("properties") or {})
    except Exception:  # noqa: BLE001 - unknown = not shown
        return False


def install(server) -> None:
    """Put ``ErrorContract`` outermost in the server's middleware chain."""
    if not any(isinstance(m, ErrorContract) for m in server.middleware):
        server.middleware.insert(0, ErrorContract())


class RequestIdMiddleware:
    """ASGI middleware for the exact path ``/mcp``: mints the correlation id,
    keeps it in ``CORRELATION_ID`` for the request and sends it as the
    ``x-request-id`` header (unless an inner layer already set it). Any other
    path is handed on untouched, byte for byte."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("path") != MCP_PATH:
            await self.app(scope, receive, send)
            return
        cid = new_correlation_id()
        token = CORRELATION_ID.set(cid)
        header = REQUEST_ID_HEADER.encode()

        async def send_with_id(message):
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers") or [])
                if not any(k.lower() == header for k, _v in headers):
                    headers.append((header, cid.encode()))
                    message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            CORRELATION_ID.reset(token)


# ── documentation ────────────────────────────────────────────────────────────


def render_markdown() -> str:
    """``docs/errors.md``: generated from ``SPECS`` and ``REASONS``."""
    lines = [
        "# MCP error codes",
        "",
        "<!-- Generated by `uv run python -m oncofiles.mcp_errors --markdown > docs/errors.md`."
        " Do not edit by hand; tests/test_1391_mcp_errors.py fails when it drifts. -->",
        "",
        "A failed tool call of the Oncofiles MCP server answers `isError: true`. Its text "
        "content and its `structuredContent` carry the same object:",
        "",
        "```json",
        '{"error": {"code": "NOT_FOUND", "message": "...", "retryable": false, "hint": "...",',
        '           "docs_url": "...#not_found", "correlation_id": "req_0123456789abcdef0123",',
        '           "reason": "not_found"}}',
        "```",
        "",
        "- `code`: one of the codes below (closed list). `message`, `retryable` and `hint` are "
        "fixed per code and never contain exception text, paths, SQL or ids.",
        "- `reason` (optional): a closed lowercase code with the precise rule (the code tools "
        'returned before as `{"error": "<code>"}`). Other top-level keys a tool returned '
        "(for example `current_version`) stay next to `error`.",
        "- `param` (optional): the parameter that failed the input schema.",
        "- `correlation_id`: `req_` + 20 hex characters. On `/mcp` every answer also carries it "
        "as the `x-request-id` header; quote it when you report a problem.",
        "- `/mcp` rate limiting answers HTTP 429 with this object (`RATE_LIMITED`, "
        "`rate_limit.retry_after`) and a `Retry-After` header. A missing or invalid token "
        "answers HTTP 401 with the OAuth body (it only gains the header).",
        "",
        "## Codes",
        "",
        "| Code | Retryable | Message | Hint |",
        "| --- | --- | --- | --- |",
    ]
    for code in ErrorCode:
        spec = SPECS[code]
        flag = "yes" if spec.retryable else "no"
        lines.append(f"| `{code.value}` | {flag} | {spec.message} | {spec.hint} |")
    lines += ["", "## When each code is returned", ""]
    for code in ErrorCode:
        spec = SPECS[code]
        reasons = sorted(r for r, c in REASONS.items() if c is code)
        lines += [f"### {code.value}", ""]
        lines.append(spec.when + (" *Reserved: not returned yet.*" if spec.reserved else ""))
        if reasons:
            lines += ["", "Reasons: " + ", ".join(f"`{r}`" for r in reasons)]
        lines.append("")
    lines += [
        "## Reasons with their own texts",
        "",
        "A few reasons answer their own `message`, `hint` and `docs_url` in place of the "
        "code's; `code` and `retryable` are the code's.",
        "",
        "| Reason | Code | Message | Hint | docs_url |",
        "| --- | --- | --- | --- | --- |",
    ]
    for reason in sorted(REASON_TEXTS):
        text = REASON_TEXTS[reason]
        lines.append(
            f"| `{reason}` | `{REASONS[reason].value}` | {text.message} | {text.hint} | "
            f"{text.docs_url} |"
        )
    lines.append("")
    return "\n".join(lines)


if __name__ == "__main__":  # pragma: no cover - a documentation helper
    if sys.argv[1:] == ["--markdown"]:
        sys.stdout.write(render_markdown())
    else:
        sys.stderr.write("usage: python -m oncofiles.mcp_errors --markdown\n")
        sys.exit(2)

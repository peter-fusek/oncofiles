"""Which MCP tools a connector sees: user vs operator surface (#887).

The maintainer (2026-11-17): operator tools do not belong in Claude.ai.
Every registered tool is classified here, exactly once:

* ``USER_TOOLS`` — what a patient or caregiver uses in a chat: documents,
  search, view, timeline, facts and fact review, patient overview,
  session diary, export / FHIR, clinical records, treatment events and the
  Google connect flows. Served on the public ``/mcp`` endpoint.
* ``OPERATOR_TOOLS`` — maintenance: curated runs, re-OCR, compare, promote,
  re-read, extraction previews and writes, scorecards, backfills, audits,
  repairs, legacy Drive sync/setup, token admin, reassign, system internals,
  raw SQL, tools that compute clinical interpretation in code or read legacy
  tables curated patients do not have (#928), plus every deprecated tool
  (Oncoteam sunset #721, legacy lab readers). Served only on ``/ops/mcp``.

How it is enforced (native FastMCP ``Transform``, the same mechanism as
``tool_annotations``): ``ToolSurfaceTransform`` drops operator tools from
``tools/list`` and makes ``get_tool`` return ``None`` for them (so
``tools/call`` answers "unknown tool") unless the current HTTP request came
through ``OpsGate``. ``OpsGate`` wraps the same streamable-http handler as
``/mcp`` (same process, same lifespan, same in-memory job registries and
locks), answers the app's plain 404 to any peer that is not loopback
(direct TCP peer only; forwarding headers are never consulted, so Traefik
traffic is always refused), accepts only the static operator bearer
(constant-time compare), and marks the ASGI scope. The marker lives in the server-side scope, so a
client cannot set it. Unclassified tools are hidden on ``/mcp`` (fail
closed); ``tests/test_tool_surface.py`` fails when a tool is unclassified.

Outside an HTTP request (stdio transport, in-process calls, tests) there is
no connector to protect and the full surface is served.

After a deploy that changes this list, a Claude.ai connector shows the new
(shorter) list only after Settings → Connectors → Oncofiles → ``...`` →
**Refresh tools list**.
"""

from __future__ import annotations

import hmac
from collections.abc import Callable, Sequence

from fastmcp.server.transforms import Transform
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocketClose

OPS_MCP_PATH = "/ops/mcp"
# Set by OpsGate on the server-side ASGI scope; never derived from client input.
OPS_SCOPE_KEY = "oncofiles.ops_surface"

USER_TOOLS: frozenset[str] = frozenset(
    {
        # documents
        "delete_document",
        "get_document",
        "get_document_by_id",
        "get_document_group",
        "get_document_versions",
        "get_related_documents",
        "list_documents",
        "list_trash",
        "restore_document",
        "search_documents",
        "update_document_category",
        "upload_document",
        "view_document",
        # preventive care: records next to labelled guideline intervals (#928)
        "get_preventive_care_status",
        # facts model (#603, #726) and fact review (#742)
        "correct_fact",
        "dashboard_feed",
        "document_detail",
        "document_text",
        "encounter_detail",
        "fact_catalog",
        "fact_series",
        "imaging_overview",
        "patient_overview",
        "people_and_places",
        "timeline",
        "unverify_fact",
        "verify_fact",
        # lesion identity across imaging examinations: a person's decision (#1102)
        "confirm_lesion_link",
        # exercise programs as the therapist prescribed them, read-only (#1353)
        "exercise_program",
        # what is new since the last visit, facts only (#1258)
        "visit_brief",
        # consumer DNA test results, read-only, personal use behind a switch (#1458)
        "genetic_predispositions",
        # care workspace (#1496): agent rules
        "agent_rules",
        "agent_rules_import",
        "agent_rules_upsert",
        "doctor_questions_import",
        "doctor_questions_summary",
        "doctor_questions_upsert",
        "care_options_import",
        "care_options_summary",
        "care_options_upsert",
        "care_runs_import",
        "care_runs_upsert",
        "care_signals_import",
        "care_signals_summary",
        "care_signals_upsert",
        "care_sources_import",
        "care_sources_upsert",
        # outreach CRM: leads + communication history, records only (#1175)
        "outreach_list",
        "outreach_get",
        "outreach_due",
        "outreach_summary",
        "outreach_upsert_lead",
        "outreach_add_message",
        "outreach_set_stage",
        "outreach_import",
        # artifact registry: builders' artifacts per patient (#1408; hidden
        # while ARTIFACT_REGISTRY_ENABLED is off, FEATURE_GATED_TOOLS)
        "artifact_register",
        "artifact_list",
        "artifact_get",
        "artifact_add_version",
        "artifact_archive",
        # health facts said in a conversation (#1560; hidden while
        # HEALTH_FACTS_ENABLED is off and from accounts off its allowlist,
        # FEATURE_GATED_TOOLS)
        "health_facts_preview",
        "health_facts_save",
        "health_record_summary",
        "health_facts_retract",
        # clinical records
        "add_clinical_record",
        "add_clinical_record_note",
        "delete_clinical_record",
        "get_clinical_record",
        "get_record_audit",
        "list_clinical_record_notes",
        "list_clinical_records",
        "restore_clinical_record",
        "search_notes",
        "update_clinical_record",
        # treatment events
        "add_treatment_event",
        "delete_treatment_event",
        "get_treatment_event",
        "restore_treatment_event",
        "update_treatment_event",
        # session diary (kept 2026-11-11)
        "delete_conversation",
        "diary_add",
        "get_conversation",
        "get_conversation_stats",
        "get_journey_timeline",
        "log_conversation",
        "restore_conversation",
        "search_conversations",
        # patient
        "get_patient_context",
        "list_patients",
        "select_patient",
        "update_patient_context",
        "whoami",
        # export / FHIR
        "export_document_package",
        "export_manifest",
        "export_patient_summary",
        "fhir_capabilities",
        "fhir_read",
        "fhir_search",
        "patient_everything",
        # curated folder: read-only state of the patient's own folder
        "curated_folder_status",
        # Google connect flows and stored mail/calendar
        "calendar_auth_enable",
        "gdrive_auth_callback",
        "gdrive_auth_status",
        "gdrive_auth_url",
        "get_calendar_event",
        "get_email",
        "gmail_auth_enable",
        "integration_status",
        "search_calendar_events",
        "search_emails",
    }
)

OPERATOR_TOOLS: frozenset[str] = frozenset(
    {
        # curated pipeline: runs, index, re-OCR, re-read, extraction (#562 ff.)
        "curated_chat_scorecard",
        "curated_classify_scorecard",
        "curated_clinical_extract",
        "curated_clinical_extract_preview",
        "curated_clinical_retract",
        "curated_clinical_undo_replace",
        "curated_extraction_scorecard",
        # #1353: exercise programs from visit transcripts (tools.exercise_extract)
        "curated_exercise_extract",
        "curated_exercise_extract_preview",
        # #1674: administrative events from documents; the second one stores suggestions
        "curated_admin_extract_preview",
        "curated_admin_extract",
        "curated_fact_review_backfill",
        # #1554: pre-#1387 assistant rows -> unverified (admin, dry run by default)
        "assistant_rows_backfill",
        # #1137: admin requeue / old-document backfill of the automatic extraction
        "auto_extract_requeue",
        "curated_folder_run",
        "curated_index",
        "curated_lab_extract",
        "curated_lab_retract",
        "curated_llm_extract_preview",
        "curated_promote_candidates",
        "curated_reocr",
        "curated_reocr_compare",
        "curated_reocr_status",
        "curated_reread_verify",
        "curated_restore_sidecar",
        "curated_scorecard_report",
        # #1353: local speech-to-text of filed videos (admin, dry run by default)
        "curated_video_audio",
        # AI enrichment / backfills (cloud AI is off by default)
        "backfill_activity_log_attribution",
        "backfill_ai_classification",
        "backfill_lab_values_from_metadata",
        "backfill_orphan_prompt_logs",
        "detect_and_clone_vaccinations",
        "detect_and_consolidate_documents",
        "detect_and_split_documents",
        "enhance_documents",
        "extract_all_metadata",
        "extract_document_metadata",
        "store_lab_values",
        # audits / repairs / hygiene
        "audit_document_pipeline",
        "audit_gdrive_folder_hygiene",
        "audit_patient_isolation",
        "consolidate_external_gdrive_files",
        "find_duplicates",
        "reassign_document",
        "redact_activity_log_inputs",
        "repair_broken_groups",
        "repair_gdrive_folder_hygiene",
        "unblock_stuck_documents",
        "validate_categories",
        # legacy Drive sync / setup (curated folders are skipped anyway)
        "gdrive_fix_permissions",
        "gdrive_set_folder",
        "gdrive_sync",
        "gdrive_sync_status",
        "reconcile_gdrive",
        "rename_documents_to_standard",
        "setup_gdrive",
        "sync_from_gdrive",
        "sync_to_gdrive",
        # system internals
        "get_document_status_matrix",
        "get_pipeline_status",
        "get_prompt_log_entry",
        "list_tool_definitions",
        "qa_analysis",
        "query_db",
        "search_prompt_log",
        "system_health",
        # token admin (#824)
        "list_patient_tokens",
        "revoke_patient_tokens",
        # erasure on request (#856)
        "erase_patient",
        "erase_account_traces",
        # seals (or opens again) the stored Google tokens
        "google_tokens_convert",
        # one-off lifecycle e-mail to one named patient (#1136)
        "lifecycle_send",
        "dtc_genetics_import",
        # one-off test of the weekly adoption digest (#709)
        "adoption_digest_send",
        # #1353: propose links from prescribed exercises to the patient's videos
        "exercise_video_links",
        # deprecated: Oncoteam sunset (#721)
        "add_activity_log",
        "add_research_entry",
        "get_activity_stats",
        "get_agent_state",
        "list_agent_states",
        "list_research_entries",
        "search_activity_log",
        "search_research",
        "set_agent_state",
        # clinical interpretation in code / legacy tables curated patients lack
        # (#928, design #711 §4.4): hardcoded protocol thresholds and checklists,
        # lab analysis prompts, Oncoteam-era trial search and analysis store
        "add_clinical_analysis",
        "analyze_labs",
        "compare_labs",
        "fetch_clinical_trials",
        "get_lab_safety_check",
        "get_precycle_checklist",
        # deprecated: legacy lab readers / treatment list (removed after 2027-01-10)
        "compare_lab_panels",
        "get_lab_summary",
        "get_lab_time_series",
        "get_lab_trends",
        "list_treatment_events",
    }
)


def ops_surface_active() -> bool:
    """True when the full (operator) surface may be served.

    Inside an HTTP request: only when ``OpsGate`` admitted it. Outside one
    (stdio, in-process): always.
    """
    from fastmcp.server.dependencies import get_http_request

    try:
        request = get_http_request()
    except RuntimeError:
        return True
    return bool(request.scope.get(OPS_SCOPE_KEY))


def visible_on_user_surface(name: str) -> bool:
    return name in USER_TOOLS


def _artifact_registry_enabled() -> bool:
    from oncofiles.artifacts import enabled

    return enabled()


# Tools behind a runtime feature switch: while the switch is off they are
# hidden on EVERY surface (``tools/list`` and ``get_tool``, so a call is
# "unknown tool"), and the tools refuse by themselves too (#1408).
FEATURE_GATED_TOOLS: dict[str, Callable[[], bool]] = {
    name: _artifact_registry_enabled
    for name in (
        "artifact_register",
        "artifact_list",
        "artifact_get",
        "artifact_add_version",
        "artifact_archive",
    )
}


def _health_facts_visible() -> bool:
    from oncofiles.health_facts import surface_visible

    return surface_visible()


# #1560: the health-facts tools; their gate also sees the verified caller (the
# account allowlist) and keeps them out of the anonymous catalogue.
# #1591: so they are never among the tools a caller is shown before sign-in;
# public copy counts the catalogue without them (``mcp_reference``).
SIGNED_IN_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "health_facts_preview",
        "health_facts_save",
        "health_record_summary",
        "health_facts_retract",
    }
)
FEATURE_GATED_TOOLS.update(dict.fromkeys(sorted(SIGNED_IN_ONLY_TOOLS), _health_facts_visible))


def feature_hidden(name: str) -> bool:
    gate = FEATURE_GATED_TOOLS.get(name)
    return gate is not None and not gate()


# ── titles and hints for the connector directories (#1256) ────────────────────
# Every user tool gets a human title, and every tool an explicit behaviour hint.
# A tool that set no hints of its own (the write and bulk-export tools, on
# purpose since #608) gets the MCP spec defaults written out
# (readOnlyHint=false, destructiveHint=true): what clients assumed anyway, so
# they keep asking for a manual Allow. A new user tool needs a title here
# (tests/test_1256_tool_titles.py).
USER_TOOL_TITLES: dict[str, str] = {
    "artifact_add_version": "Record a new artifact version",
    "artifact_archive": "Archive an artifact",
    "artifact_get": "Get a registered artifact",
    "artifact_list": "List my apps and artifacts",
    "artifact_register": "Register an artifact",
    "add_clinical_record": "Add a clinical record",
    "add_clinical_record_note": "Add a note to a clinical record",
    "add_treatment_event": "Add a treatment event",
    "calendar_auth_enable": "Connect Google Calendar",
    "confirm_lesion_link": "Confirm or reject a lesion link",
    "correct_fact": "Correct a value",
    "curated_folder_status": "Folder processing status",
    "dashboard_feed": "Dashboard feed of values",
    "delete_clinical_record": "Delete a clinical record",
    "delete_conversation": "Delete a diary entry",
    "delete_document": "Move a document to the trash",
    "delete_treatment_event": "Delete a treatment event",
    "diary_add": "Add a diary entry",
    "document_detail": "Document detail with its values",
    "document_text": "Read a document's text",
    "encounter_detail": "Visit detail",
    "exercise_program": "Exercise program from the therapist",
    "visit_brief": "What is new since the last visit",
    "genetic_predispositions": "Consumer DNA test results",
    "export_document_package": "Export a document package",
    "export_manifest": "Export the document list",
    "export_patient_summary": "Export a patient summary",
    "fact_catalog": "Which lab values and markers exist",
    "fact_series": "Lab values over time (blood tests, markers)",
    "fhir_capabilities": "FHIR capabilities",
    "fhir_read": "Read a FHIR resource",
    "fhir_search": "Search FHIR resources",
    "gdrive_auth_callback": "Finish connecting Google Drive",
    "gdrive_auth_status": "Google Drive connection status",
    "gdrive_auth_url": "Connect Google Drive",
    "get_calendar_event": "Get a calendar event",
    "get_clinical_record": "Get a clinical record",
    "get_conversation": "Get a diary entry",
    "get_conversation_stats": "Diary statistics",
    "get_document": "Get a document by name",
    "get_document_by_id": "Get a document",
    "get_document_group": "Get the parts of a document",
    "get_document_versions": "Document versions",
    "get_email": "Get an e-mail",
    "get_journey_timeline": "Care timeline",
    "get_patient_context": "Patient profile",
    "get_preventive_care_status": "Preventive checks found in the records",
    "get_record_audit": "Change history of a record",
    "get_related_documents": "Related documents",
    "get_treatment_event": "Get a treatment event",
    "gmail_auth_enable": "Connect Gmail",
    "health_facts_preview": "Preview health facts before saving",
    "health_facts_retract": "Withdraw saved health facts",
    "health_facts_save": "Save health facts from this conversation",
    "health_record_summary": "Summary of my health record",
    "imaging_overview": "Imaging examinations overview",
    "integration_status": "Connected services",
    "list_clinical_record_notes": "List notes of a clinical record",
    "list_clinical_records": "List clinical records",
    "list_documents": "List documents",
    "list_patients": "List my patients",
    "list_trash": "List the trash",
    "log_conversation": "Save a session to the diary",
    "agent_rules": "Agent rules for this patient",
    "agent_rules_import": "Import agent rules",
    "agent_rules_upsert": "Add or update an agent rule",
    "care_options_import": "Import care options",
    "care_options_summary": "Care options considered",
    "care_options_upsert": "Add or update a care option",
    "care_runs_import": "Import care option searches",
    "care_runs_upsert": "Add or update a care option search",
    "care_signals_import": "Import signals",
    "care_signals_summary": "Signals noted for this patient",
    "care_signals_upsert": "Add or update a signal",
    "care_sources_import": "Import watched sources",
    "care_sources_upsert": "Add or update a watched source",
    "doctor_questions_import": "Import questions for the doctor",
    "doctor_questions_summary": "Questions for the doctor",
    "doctor_questions_upsert": "Add or update a question for the doctor",
    "outreach_add_message": "Record an outreach message",
    "outreach_due": "Outreach leads due for action",
    "outreach_get": "Get an outreach lead",
    "outreach_import": "Import outreach leads",
    "outreach_list": "List outreach leads",
    "outreach_set_stage": "Change an outreach lead's stage",
    "outreach_summary": "Outreach summary",
    "outreach_upsert_lead": "Add or update an outreach lead",
    "patient_everything": "All records of the patient (FHIR)",
    "patient_overview": "Patient overview",
    "people_and_places": "Doctors and institutions",
    "restore_clinical_record": "Restore a clinical record",
    "restore_conversation": "Restore a diary entry",
    "restore_document": "Restore a document from the trash",
    "restore_treatment_event": "Restore a treatment event",
    "search_calendar_events": "Search calendar events",
    "search_conversations": "Search the diary",
    "search_documents": "Search documents",
    "search_emails": "Search e-mails",
    "search_notes": "Search notes",
    "select_patient": "Choose the patient",
    "timeline": "Timeline of events",
    "unverify_fact": "Mark a value as unverified",
    "update_clinical_record": "Update a clinical record",
    "update_document_category": "Change a document's category",
    "update_patient_context": "Update the patient profile",
    "update_treatment_event": "Update a treatment event",
    "upload_document": "Upload a document",
    "verify_fact": "Mark a value as verified",
    "view_document": "View a document",
    "whoami": "Who am I",
}  # fmt: skip


# User tools that reach a service outside our server on the user's behalf
# (openWorldHint=true, #1256). Every other user tool touches only our own server
# and the patient's own stored data (openWorldHint=false). A module that set the
# hint itself keeps it; tests/test_1256_open_world_and_params.py checks both.
OPEN_WORLD_USER_TOOLS: frozenset[str] = frozenset(
    {
        "gdrive_auth_url",  # starts a Google sign-in for Drive
        "gdrive_auth_callback",  # exchanges the code with Google's token endpoint
        "gmail_auth_enable",  # starts a Google sign-in for Gmail
        "calendar_auth_enable",  # starts a Google sign-in for Calendar
        "view_document",  # downloads the original from the patient's Drive / Files API
        "upload_document",  # writes the file into the patient's Google Drive
        "update_document_category",  # moves the file in the patient's Google Drive
        "delete_document",  # deletes the Anthropic Files API copy
    }
)


# idempotentHint for the user tools whose registration leaves it unset (#1256,
# connector directory review: every listed tool states all four hints). True =
# calling it again with the same arguments changes nothing more (a read, a set
# to a given value, a move to or from the trash); False = every call adds
# something new or spends a one-time value. The read-only and destructive
# hints stay as they are: the write and egress tools are still never marked
# read-only, so clients keep asking. A module that set the hint itself keeps
# it; tests/test_1256_four_hints.py checks every user tool ends up with all four.
USER_TOOL_IDEMPOTENT: dict[str, bool] = {
    "add_clinical_record": False,  # every call inserts a new record
    "add_clinical_record_note": False,  # every call attaches a new note
    "add_treatment_event": False,  # every call inserts a new event
    "calendar_auth_enable": True,  # returns a consent URL, stores nothing
    "curated_folder_status": True,  # read-only status
    "delete_clinical_record": True,  # soft delete: already deleted stays deleted
    "delete_document": True,  # to the trash: already there stays there
    "delete_treatment_event": True,  # soft delete
    "export_document_package": True,  # read-only export
    "export_manifest": True,  # read-only export
    "export_patient_summary": True,  # read-only export
    "gdrive_auth_callback": False,  # spends a one-time authorization code
    "gdrive_auth_url": True,  # returns a consent URL, stores nothing
    "gmail_auth_enable": True,  # returns a consent URL, stores nothing
    "health_facts_retract": True,  # withdrawn rows stay withdrawn
    "health_facts_save": False,  # every call may store new statements
    "patient_everything": True,  # read-only export
    "restore_clinical_record": True,  # restored stays restored
    "restore_document": True,  # restored stays restored
    "restore_treatment_event": True,  # restored stays restored
    "select_patient": True,  # sets the connection's patient to the given one
    "update_clinical_record": True,  # sets the given fields to the given values
    "update_document_category": True,  # sets the given category
    "update_patient_context": True,  # merges the given values
    "update_treatment_event": True,  # sets the given fields to the given values
    "upload_document": False,  # every call stores a new file
    "view_document": True,  # reads; a first call may cache the page text
}


def with_meta(tool):
    """The tool as clients see it: a title (user tools) and explicit hints."""
    from mcp.types import ToolAnnotations

    from oncofiles.sk_connector import tool_title

    # #1310: the Slovak twin on the Zdravomat host, else the English title
    title = tool_title(tool.name, USER_TOOL_TITLES.get(tool.name))
    current = tool.annotations
    update: dict = {}
    # mcp v2 models use snake_case field names (the camelCase spellings are
    # only wire aliases): model_copy(update=...) must name the fields, or the
    # value is set as an extra attribute and never serialised.
    if current is None or (current.read_only_hint is None and current.destructive_hint is None):
        # the spec defaults, written out: never looser than leaving them out
        update.update(read_only_hint=False, destructive_hint=True)
    if tool.name in USER_TOOLS and (current is None or current.open_world_hint is None):
        update["open_world_hint"] = tool.name in OPEN_WORLD_USER_TOOLS
    if tool.name in USER_TOOL_IDEMPOTENT and (current is None or current.idempotent_hint is None):
        update["idempotent_hint"] = USER_TOOL_IDEMPOTENT[tool.name]
    if title is not None:
        update["title"] = title
    if not update:
        return tool
    annotations = (current or ToolAnnotations()).model_copy(update=update)
    changes = {"annotations": annotations}
    if title is not None:
        changes["title"] = title
    return tool.model_copy(update=changes)


class ToolSurfaceTransform(Transform):
    """Hide operator (and unclassified) tools from every non-ops request, and
    feature-gated tools from every request while their switch is off."""

    async def list_tools(self, tools: Sequence) -> Sequence:
        tools = [t for t in tools if not feature_hidden(t.name)]
        if ops_surface_active():
            return [with_meta(t) for t in tools]
        return [with_meta(t) for t in tools if visible_on_user_surface(t.name)]

    async def get_tool(self, name, call_next, *, version=None):
        tool = await call_next(name, version=version)
        if tool is None or feature_hidden(tool.name):
            return None
        if ops_surface_active() or visible_on_user_surface(tool.name):
            return with_meta(tool)
        return None


# ── /ops/mcp endpoint ────────────────────────────────────────────────────────


def _bearer_from_scope(scope: Scope) -> str:
    for key, value in scope.get("headers") or []:
        if key.lower() == b"authorization":
            raw = value.decode("latin-1").strip()
            if raw[:7].lower() == "bearer ":
                return raw[7:].strip()
            return ""
    return ""


def _operator_token() -> str:
    from oncofiles import config

    return config.MCP_BEARER_TOKEN or ""


LOOPBACK_CLIENTS: frozenset[str] = frozenset({"127.0.0.1", "::1"})


def _is_loopback_client(scope: Scope) -> bool:
    """The direct TCP peer only (``scope["client"]``). X-Forwarded-For,
    Forwarded and X-Real-IP are never consulted."""
    client = scope.get("client")
    if not client:
        return False
    return str(client[0]) in LOOPBACK_CLIENTS


class OpsGate:
    """ASGI wrapper for ``/ops/mcp``: loopback peer AND static operator bearer.

    1. A peer that is not 127.0.0.1 / ::1 (or no peer at all) gets the app's
       ordinary 404, before any auth check, so the endpoint's existence is
       not revealed. Traefik traffic arrives from the container network and
       is always refused; ``docker exec … python -m oncofiles.ops`` is
       loopback.
    2. On loopback, anything but the static operator bearer (no header, a
       patient ``onco_*`` token, an OAuth token, a wrong value, or no operator
       token configured) → 401 before the MCP handler runs.

    The token is never logged.
    """

    def __init__(self, app: ASGIApp, token_getter: Callable[[], str] = _operator_token):
        self.app = app
        self._token_getter = token_getter

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not _is_loopback_client(scope):
            if scope["type"] == "websocket":
                await WebSocketClose()(scope, receive, send)
                return
            # The same response as any unknown path (the app's 404 handling).
            raise HTTPException(status_code=404)
        expected = self._token_getter() or ""
        presented = _bearer_from_scope(scope)
        if not (
            expected and presented and hmac.compare_digest(presented.encode(), expected.encode())
        ):
            response = JSONResponse(
                {"error": "unauthorized", "detail": "operator bearer required"},
                status_code=401,
                headers={"WWW-Authenticate": 'Bearer realm="oncofiles-ops"'},
            )
            await response(scope, receive, send)
            return
        scope[OPS_SCOPE_KEY] = True
        await self.app(scope, receive, send)


def install_ops_route(app, mcp_path: str) -> bool:
    """Add ``/ops/mcp`` to a FastMCP streamable-http app, next to ``mcp_path``.

    Reuses the ``/mcp`` route's endpoint (FastMCP's auth wrapper around the
    one streamable-http handler), so both paths share the session manager,
    lifespan and process. Returns False when there is no such route (SSE).
    ``hidden_routes.install_hidden_route_guards`` then makes the route match
    every method (anything but POST/DELETE is the unknown-path 404, never
    405 + ``Allow``) and adds the ``/ops/mcp/…`` catch-all, so the router
    never reveals the endpoint either (pentest 2026-11-27).
    """
    routes = app.router.routes
    if any(getattr(r, "path", None) == OPS_MCP_PATH for r in routes):
        return True
    for route in routes:
        if isinstance(route, Route) and route.path == mcp_path:
            ops = Route(
                OPS_MCP_PATH,
                endpoint=OpsGate(route.app),
                methods=sorted(route.methods - {"HEAD"}) if route.methods else None,
            )
            routes.insert(0, ops)
            return True
    return False

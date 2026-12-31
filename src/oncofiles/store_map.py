"""Which store is authoritative for every DB table (#1052 store map).

``docs/architecture/store_map.md`` is the one-page human map (Drive, DB, local
encrypted files, memory, backups); this module is its machine-checked half for
the database: every table of the migrated schema is classified as

* ``AUTHORITATIVE_DB``: the database row IS the record. Losing it loses data
  (only the backups and the pre-store copies hold it again).
* ``READ_MODEL``: a copy rebuilt from another store: the patient's Drive
  (curated indexer, local extraction jobs over the sidecar text), Gmail /
  Calendar, the repo's migrations, or another table (full-text indexes).
* ``OPERATIONAL``: queues, run history, audit and telemetry, rate counters,
  bookkeeping. Needed to run the service, not part of the medical record.

``tests/test_1052_store_map.py`` builds the schema from ``migrations/`` and
fails on a table missing here (a new table is classified in the same PR) or a
stale entry, and checks that the classified set equals the #856 data rights
classification (``data_rights.REGISTRY`` + ``data_rights.NOT_PATIENT_DATA``),
which says what an export and an erasure do with each table. The two lists
answer different questions; neither copies the other's reasons.

A ``note`` says what the copy is rebuilt from (read model) or why the row is
authoritative where that is not obvious. Codes only, no patient data.
"""

from __future__ import annotations

AUTHORITATIVE_DB = "authoritative_db"
READ_MODEL = "read_model"
OPERATIONAL = "operational"
KINDS = frozenset({AUTHORITATIVE_DB, READ_MODEL, OPERATIONAL})

# Verification and corrections of curated facts are journaled into the Drive
# sidecar (`fact_review`, #1052 option A, maintainer decision 2026-11-28);
# a re-index restores them. Legacy (non-curated) rows stay DB-only.
_MOVING = (
    "verification/corrections of curated facts journaled to the Drive sidecar "
    "(#1052 option A); legacy rows DB-only"
)

_A, _R, _O = AUTHORITATIVE_DB, READ_MODEL, OPERATIONAL

# table -> (kind, note)
TABLES: dict[str, tuple[str, str]] = {
    # ── read model: rebuilt from Drive by the curated indexer (#603) ─────
    "documents": (
        _R,
        "curated mirror rows (gdrive:) rebuilt from the Drive tree by index_patient; "
        "holding: rows index the local holding store (authoritative there until moved)",
    ),
    "document_pages": (_R, "curated-sidecar text from Drive; holding-local text from held files"),
    "clinical_records": (
        _R,
        "rule / LLM facts re-derived from the sidecar text; device facts (#1304) are "
        "re-delivered by their connector; assistant chat rows (source chat-statement) "
        "re-derived from chat_statements by chat_store.rebuild (#1558); " + _MOVING,
    ),
    "fact_rereads": (_R, "verify-only re-read of the Drive original; " + _MOVING),
    "encounters": (
        _R,
        "derived by fact extraction from the sidecar text; source=calendar rows "
        "copied from the patient's chosen Google calendars (#1317)",
    ),
    "practitioners": (_R, "derived by fact extraction from the sidecar text"),
    "organizations": (_R, "shared directory, derived by fact extraction"),
    "departments": (_R, "shared directory, derived by fact extraction"),
    "devices": (_R, "shared list of extractor/model versions and device models (#1304)"),
    # hard-data tables (#711): written by user-invoked local extraction jobs
    "conditions": (_R, "LLM clinical extraction from the sidecar text; " + _MOVING),
    "cancer_stages": (_R, "LLM clinical extraction from the sidecar text"),
    "treatment_courses": (_R, "LLM clinical extraction from the sidecar text"),
    "treatment_cycles": (_R, "LLM clinical extraction from the sidecar text"),
    "medication_events": (_R, "LLM clinical extraction from the sidecar text"),
    "procedures": (_R, "LLM clinical extraction from the sidecar text"),
    "specimens": (_R, "hard-data table (#711), written only through database/_hard_facts.py"),
    "reports": (_R, "hard-data table (#711), written only through database/_hard_facts.py"),
    "codings": (_R, "codes attached by extraction; local lab codes seeded by migrations"),
    "provenance": (_R, "one row per extracted fact, written with it"),
    "identifiers": (_R, "attached by extraction (allowlisted systems only)"),
    "links": (_R, "links between extracted entities"),
    "document_cross_references": (
        _R,
        "legacy cloud call over document text (off while cloud AI is off)",
    ),
    "lab_values": (_R, "legacy cloud lab extraction; read only for patients without coded facts"),
    "fact_codes": (_R, "vocabulary seeded by migrations (git)"),
    "exercise_codes": (_R, "exercise vocabulary seeded by migrations (git), #1353"),
    "fact_code_composites": (_R, "learned composite readings (local model + validation), #1582"),
    # ── read model: other sources ────────────────────────────────────────
    "email_entries": (
        _R,
        "Gmail messages handled by the #1316 label import (ids, date, keyed sender hash, "
        "counts, filed ids; legacy-sync rows may hold more)",
    ),
    "calendar_entries": (_R, "copied from the patient's Calendar (legacy sync)"),
    "documents_fts": (_R, "full-text index of documents, kept by triggers"),
    "documents_fts_config": (_R, "FTS5 shadow table"),
    "documents_fts_data": (_R, "FTS5 shadow table"),
    "documents_fts_docsize": (_R, "FTS5 shadow table"),
    "documents_fts_idx": (_R, "FTS5 shadow table"),
    "conversation_entries_fts": (_R, "full-text index of the diary, kept by triggers"),
    "conversation_entries_fts_config": (_R, "FTS5 shadow table"),
    "conversation_entries_fts_data": (_R, "FTS5 shadow table"),
    "conversation_entries_fts_docsize": (_R, "FTS5 shadow table"),
    "conversation_entries_fts_idx": (_R, "FTS5 shadow table"),
    # ── authoritative in the DB ──────────────────────────────────────────
    "patients": (_A, "the patient profile"),
    "patient_context": (_A, "profile and treatment context (DOB may also be in the README)"),
    "patient_consents": (_A, "consent record"),
    "curated_settings": (_A, "per-patient automatic-processing switch"),
    "calendar_sources": (
        _A,
        "the calendars the caregiver chose per patient (#1317) and their sync tokens",
    ),
    "clinical_record_audit": (_A, "change history of facts; " + _MOVING),
    "clinical_record_notes": (_A, "user notes on facts"),
    "fact_review_outbox": (
        _O,
        "queue of fact_review journal writes to the Drive sidecar (#1052); "
        "drained when the patient is idle, kept as written/failed",
    ),
    "gmail_import_settings": (
        _O,
        "the chosen Gmail label id (never its name) + history / listing checkpoints of the "
        "#1316 label import; a reset only re-lists (messages are skipped by Gmail id)",
    ),
    "auto_extract_state": (
        _O,
        "which curated documents the automatic post-filing extraction handled (#1137): "
        "done / skipped / failed per stage with a code; never deleted",
    ),
    "lesion_link_reviews": (
        _A,
        "a person's confirm / reject of a lesion link across imaging examinations "
        "(#1102); journaled into the later lesion's curated sidecar "
        "(lesion_link_review, #1108) and restored on re-index; DB only otherwise",
    ),
    "agent_rules": (_A, "care workspace (#1496): how an assistant works with this record"),
    "doctor_questions": (_A, "care workspace (#1496): the caregiver's questions for the doctor"),
    "care_options": (_A, "care workspace (#1496): studies, drugs and tests considered"),
    "care_runs": (_A, "care workspace (#1496): the searches that found the care options"),
    "care_signals": (_A, "care workspace (#1496): news and study updates that may matter"),
    "care_sources": (_A, "care workspace (#1496): the sources watched for signals"),
    "care_events": (_A, "who changed a care workspace item and when (#1496), append-only"),
    "outreach_leads": (
        _A,
        "outreach CRM leads (#1175): institutions and people contacted about trials, "
        "written through MCP; Oncofiles is the system of record",
    ),
    "outreach_messages": (_A, "outreach communication history (#1175), append-only"),
    "outreach_events": (_A, "who changed an outreach lead and when (#1175), append-only"),
    "artifacts": (
        _A,
        "builders' artifacts registered per patient through MCP (#1408): title, link, "
        "client kind, fact ids shown; soft delete (archived) only",
    ),
    "chat_statements": (
        _A,
        "health facts a person asked an AI assistant to save (#1558): the source of the "
        "derived assistant chat facts; free text AES-GCM sealed",
    ),
    "admin_events": (
        _A,
        "sick leave and other administrative events (#1674): what happened, as said or "
        "printed; the current state is derived at read time; text AES-GCM sealed",
    ),
    "admin_event_suggestions": (
        _A,
        "administrative events read from documents (#1674), waiting for a person or decided; "
        "never part of the record; the printed words AES-GCM sealed",
    ),
    "artifact_versions": (
        _A,
        "append-only artifact versions (#1408); the optional source text AES-GCM sealed",
    ),
    "genetic_test_snapshots": (
        _A,
        "imported DTC genetics captures (#1455, personal use): the whole capture "
        "AES-GCM sealed (rsIDs and genotypes only there), never read by a model",
    ),
    "genetic_predispositions": (
        _A,
        "DTC genetics results as the provider printed them (title, status), one live "
        "row per provider code (#1455)",
    ),
    "genetic_predisposition_history": (
        _A,
        "DTC genetics changes per imported capture (#1455), append-only",
    ),
    "exercise_prescriptions": (
        _A,
        "exercise program items (#1353): what the therapist said, with a person's "
        "verification / corrections; the transcript extractor (phase 2) and the sidecar "
        "journal of reviews (phase 3) are not built yet, so the row is the record",
    ),
    "exercise_sources": (
        _A,
        "documents linked to an exercise (demo video, transcript) with the time range; "
        "a person's assignment is the record (#1353)",
    ),
    "clinical_analyses": (_A, "stored analyses written through MCP"),
    "treatment_events": (_A, "legacy user-entered treatment events"),
    "document_references": (_A, "legacy event references to documents"),
    "research_entries": (_A, "research notes written through MCP"),
    "agent_state": (_A, "assistant state written through MCP"),
    "conversation_entries": (_A, "session diary, local only (never Drive)"),
    "chat_messages": (_A, "encrypted chat history (#1022)"),
    "chat_turn_traces": (_A, "encrypted per-turn chat trace, 7 days, owner only (#1049)"),
    "signal_bindings": (_A, "connected Signal senders (#1032)"),
    "signal_link_codes": (_A, "one-time Signal link code hashes"),
    "inbound_addresses": (_A, "document e-mail address token hashes (#950)"),
    "inbound_quarantine": (_A, "quarantine items; files in local encrypted store until approved"),
    "trial_accounts": (_A, "welcome@ trial state (#950)"),
    "patient_members": (
        _A,
        "read-only invitations; address hashed + sealed, Google sub hashed (#1173, #1219)",
    ),
    "public_links": (_A, "public read-only links; token only as keyed hash (#1173)"),
    "device_ingest_tokens": (_A, "device ingest token hashes, Apple Health (#1305)"),
    "device_source_settings": (_A, "device source switch + metric selection (#1305)"),
    "withings_connections": (
        _A,
        "the Withings grant (AES-GCM tokens) and pull checkpoints (#1306, personal use)",
    ),
    "oauth_tokens": (_A, "Google grant + folder link (credential)"),
    "patient_tokens": (_A, "patient bearer token hashes (credential)"),
    "mcp_oauth_clients": (_A, "registered MCP OAuth apps"),
    "mcp_oauth_tokens": (_A, "MCP connector token digests (credential)"),
    "mcp_oauth_rotated_tokens": (_O, "exchanged refresh-token digests (credential, #1618)"),
    "mcp_oauth_revocations": (_A, "MCP grant revocation tombstones (credential, #1557)"),
    "newsletter_subscribers": (_A, "waitlist addresses"),
    # ── operational ──────────────────────────────────────────────────────
    "inbound_jobs": (_O, "durable inbound mail queue (#952); done rows kept"),
    "inbound_claimed_jobs": (_O, "unverified mail awaiting DKIM verification"),
    "inbound_quarantine_tokens": (_O, "single-use quarantine action links"),
    "patient_member_mails": (_O, "invitation e-mail throttle, 24 h caps (#1173)"),
    "lifecycle_mail_log": (
        _O,
        "lifecycle e-mail throttle state per patient and kind (#1136): instants and counts",
    ),
    "ocr_cache_entries": (
        _O,
        "encrypted OCR readings kept from the curated preview to the real run (#1137); "
        "deleted once consumed by a successful real run or after a few days",
    ),
    "curated_runs": (_O, "curated run / job / scorecard history"),
    "sync_history": (_O, "legacy sync runs"),
    "onboarding_events": (_O, "onboarding milestones"),
    "activity_log": (_O, "audit of tool calls and user actions"),
    "usage_daily": (
        _O,
        "daily usage counters per patient and signal (#709): codes and counts, kept 13 months",
    ),
    "prompt_log": (_O, "cloud-AI call telemetry, 90-day retention"),
    "llm_usage_daily": (
        _O,
        "local-model calls and token counts per patient, day, model and caller (#1423), 13 months",
    ),
    "llm_usage_system_daily": (
        _O,
        "local-model calls and token counts of no patient (#1423), 13 months",
    ),
    "discovery_daily": (
        _O,
        "AI-channel funnel counters per day, signal and class code (#1556), 13 months",
    ),
    "dashboard_access_log": (_O, "dashboard access audit, 90-day retention (#868)"),
    "patient_selection": (_O, "UI state: last selected patient"),
    "session_revocations": (_O, "dashboard logout denylist"),
    "account_preferences": (_O, "account language preference (UI + mail language and sender)"),
    "signal_sender_limits": (_O, "per-sender Signal throttle counters"),
    "schema_migrations": (_O, "migration bookkeeping"),
    "sqlite_sequence": (_O, "SQLite internal"),
}


def kind_of(table: str) -> str:
    """The table's class; KeyError for an unclassified table."""
    return TABLES[table][0]


def tables_of(kind: str) -> set[str]:
    return {t for t, (k, _) in TABLES.items() if k == kind}

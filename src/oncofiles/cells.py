"""Which cell this process serves: production (default) or the play demo (#1386).

Runtime env ``ONCOFILES_CELL``:

* unset, empty or ``prod`` -> production, exactly today's app (``server.main``);
* ``play`` -> the anonymous read-only demo MCP (``play_server``): one invented
  patient from a read-only SQLite file (``PLAY_DB_PATH``), no secrets, no
  Drive / Files API / model / mail, no background work;
* anything else -> the process refuses to start (fail closed: a typo must
  never start a half-configured cell).

The play cell is a SEPARATE process (its own container, host and DB file), never
a mode of the production process: ``server.main`` hands over to
``play_server.main`` before anything starts.

Boot guard: a play process refuses to start while any production secret or
production setting is present in its environment (``forbidden_env``). The list
lives here, once, and is tested (``tests/test_play_cell.py``).

Import-free on purpose (stdlib only): it runs before ``oncofiles.config`` is
imported, so no data directory is created and no ``.env`` is read before the
guard has looked at the environment. ``play_server`` checks the environment a
second time after its imports (``config`` calls ``load_dotenv``).
"""

from __future__ import annotations

import os
from collections.abc import Mapping

CELL_ENV = "ONCOFILES_CELL"
PROD = "prod"
PLAY = "play"
CELLS = frozenset({PROD, PLAY})

PLAY_DB_ENV = "PLAY_DB_PATH"


class CellConfigError(RuntimeError):
    """The process may not start: unknown cell, forbidden env or bad play DB.

    The message names env variable NAMES and codes only, never a value."""


def current_cell(environ: Mapping[str, str] | None = None) -> str:
    """``prod`` or ``play``; raises ``CellConfigError`` for any other value."""
    env = os.environ if environ is None else environ
    raw = (env.get(CELL_ENV) or "").strip().lower()
    if raw in ("", PROD):
        return PROD
    if raw == PLAY:
        return PLAY
    raise CellConfigError(f"{CELL_ENV} must be '{PROD}' or '{PLAY}' (code: unknown_cell)")


def is_play(environ: Mapping[str, str] | None = None) -> bool:
    return current_cell(environ) == PLAY


# ── boot guard ───────────────────────────────────────────────────────────────
# Production secrets and production settings a play process must never hold.
# Exact names first, then prefixes (whole families: Google, mail relays, the
# local model, inbound mail, device connectors, Turso) and suffixes (any
# secret-shaped name). Adding a name is always safe; removing one needs a
# review (the play container must stay unable to reach production).
FORBIDDEN_ENV_NAMES: frozenset[str] = frozenset(
    {
        "MCP_BEARER_TOKEN",
        "HOLDING_STORE_SECRET",
        "ANTHROPIC_API_KEY",
        "CLOUD_AI_ENABLED",
        "DATABASE_PATH",  # the production DB; play reads PLAY_DB_PATH only
        "DASHBOARD_ADMIN_EMAILS",
        "DASHBOARD_ALLOWED_EMAILS",  # the older name of the same list
        "NOTIFY_TO_EMAIL",
        "GOOGLE_OAUTH_CLIENT_ID",
        "SK_SITE_URL",
    }
)
FORBIDDEN_ENV_PREFIXES: tuple[str, ...] = (
    "GOOGLE_",
    "GMAIL_",
    "BREVO",
    "SMTP_",
    "MAIL_",
    "LOCAL_LLM_",
    "LLM_",
    "TURSO_",
    "INBOUND_",
    "SIGNAL_",
    "WITHINGS_",
    "APPLE_HEALTH_",
    "ANTHROPIC_",
    "OPENAI_",
    "CHAT_HISTORY_",
    "AUTO_EXTRACT_",
    "CURATED_",
)
FORBIDDEN_ENV_SUFFIXES: tuple[str, ...] = (
    "_SECRET",
    "_TOKEN",
    "_API_KEY",
    "_PASSWORD",
    "_PRIVATE_KEY",
    "_CREDENTIALS",
    "_CREDENTIALS_BASE64",
)


def is_forbidden_env_name(name: str) -> bool:
    upper = name.upper()
    return (
        upper in FORBIDDEN_ENV_NAMES
        or upper.startswith(FORBIDDEN_ENV_PREFIXES)
        or upper.endswith(FORBIDDEN_ENV_SUFFIXES)
    )


def forbidden_env(environ: Mapping[str, str] | None = None) -> list[str]:
    """Sorted NAMES of forbidden variables that are set (an empty value counts
    too: a production template with blank secrets is still the wrong one)."""
    env = os.environ if environ is None else environ
    return sorted(name for name in env if is_forbidden_env_name(name))


def boot_guard(environ: Mapping[str, str] | None = None) -> str:
    """Refuse to start a play process with any production env; return the
    play DB path. Raises ``CellConfigError`` (names only, never values)."""
    env = os.environ if environ is None else environ
    if current_cell(env) != PLAY:
        raise CellConfigError(f"play mode needs {CELL_ENV}={PLAY} (code: not_play)")
    bad = forbidden_env(env)
    if bad:
        raise CellConfigError(
            "play cell refuses to start with production env set: "
            + ", ".join(bad)
            + " (code: forbidden_env)"
        )
    path = (env.get(PLAY_DB_ENV) or "").strip()
    if not path:
        raise CellConfigError(f"{PLAY_DB_ENV} is required in play mode (code: no_play_db)")
    return path


# ── what the play cell serves ────────────────────────────────────────────────
# The tools the demo ANSWERS: read-only user tools that read only the DB (no
# Drive, Files API, model or mail; AST lock in tests/test_play_cell.py) and
# that a read-only viewer may call (a subset of sharing.VIEWER_TOOLS). Every
# other user tool stays LISTED (the same contract as production, so an
# artifact built on the demo moves to real data unchanged) and answers
# ``demo_read_only``. Not here: select_patient (stores a default patient);
# whoami and list_patients (account-based) get a fixed demo answer from
# ``play_server.demo_identity`` instead of running.
PLAY_READ_TOOLS: frozenset[str] = frozenset(
    {
        "agent_rules",  # the demo record has none: an honest empty list
        "dashboard_feed",
        "document_detail",
        "document_text",
        "encounter_detail",
        "exercise_program",
        "fact_catalog",
        "fact_series",
        "fhir_capabilities",
        "fhir_read",
        "fhir_search",
        "get_clinical_record",
        "get_document",
        "get_document_by_id",
        "get_document_group",
        "get_document_versions",
        "get_journey_timeline",
        "get_patient_context",
        "get_preventive_care_status",
        "get_related_documents",
        "get_treatment_event",
        "health_facts_preview",
        "health_record_summary",
        "imaging_overview",
        "list_clinical_record_notes",
        "list_clinical_records",
        "list_documents",
        "patient_overview",
        "people_and_places",
        "search_documents",
        "search_notes",
        "timeline",
        "visit_brief",
    }
)

# Answerable on the demo record, yet NOT viewer tools (sharing.VIEWER_TOOLS):
# the health facts preview and summary (#1560) are the record owner's in
# production. Over the demo's HTTP endpoint they are hidden like every
# health-facts tool (never in an anonymous catalogue, ``feature_hidden``, #1588);
# they stay here for a surface that lists them (in-process).
PLAY_READ_NOT_VIEWER_TOOLS: frozenset[str] = frozenset(
    {"health_facts_preview", "health_record_summary"}
)

# Credential / grant tables a play DB must hold no row of (checked at start).
PLAY_EMPTY_TABLES: tuple[str, ...] = (
    "patient_tokens",
    "oauth_tokens",
    "mcp_oauth_tokens",
    "mcp_oauth_clients",
    "mcp_oauth_revocations",
    "mcp_oauth_rotated_tokens",
    "public_links",
    "patient_members",
    "session_revocations",
    "device_ingest_tokens",
    "inbound_addresses",
    "inbound_quarantine_tokens",
    "withings_connections",
)

"""The #709 adoption retention predicates, shared by production and the dry run.

Maintainer decision 2026-12-04 (#709): raw ``activity_log`` rows are deleted
180 days after they were written; the daily usage rollups (``usage_daily``)
are kept 13 months, and so are the local-model usage rollups
(``llm_usage_daily`` and ``llm_usage_system_daily``, #1423), and so is the
AI-channel funnel rollup (``discovery_daily``, #1556).
``database._adoption`` runs these statements for the ``adoption_retention``
loop (``oncofiles.adoption_retention``), and
``oncofiles.job_dryrun adoption_retention`` counts the SAME rows on a
read-only copy of the production DB, so the counts cannot drift.

Also the people filter of the adoption view (``PEOPLE_MCP_WHERE``): operator
traffic (the static bearer, stdio, unattributed legacy rows) and the status
poll tools are no adoption signal.

This module imports nothing from ``oncofiles`` (no config, no DB driver): the
dry run loads it without touching the environment.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

ACTIVITY_KEEP_DAYS = 180
USAGE_KEEP_MONTHS = 13
# ``activity_log.created_at`` is ISO-8601 UTC with ``T`` and ``Z`` (migration
# 007 default): a cutoff in the same format compares as a string.
TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
# At most this many rows per statement (committed per chunk).
CHUNK_ROWS = 500

# Step 1: raw activity rows past 180 days (param: the activity cutoff).
ACTIVITY_WHERE = "created_at < ?"
# Step 2: daily rollups past 13 months (param: the usage cutoff, an ISO date).
USAGE_WHERE = "usage_date < ?"
# Step 3 (#1423): the local-model usage rollups, same 13 months, same predicate.
LLM_USAGE_TABLES = ("llm_usage_daily", "llm_usage_system_daily")
LLM_USAGE_WHERE = "usage_date < ?"
# Step 4 (#1556): the AI-channel funnel rollup, same 13 months, same predicate.
DISCOVERY_TABLES = ("discovery_daily",)
DISCOVERY_WHERE = "usage_date < ?"

# Status / poll tools: most of the volume, no person behind them (#709 snapshot).
POLL_TOOLS = ("curated_reocr_status", "curated_folder_status")
# Auth methods of people using an MCP client (static_bearer = operator traffic;
# stdio = a local developer; '' = rows before migration 085, unattributed).
PEOPLE_AUTH_METHODS = ("oauth", "patient_bearer")


def _sql_list(values: tuple[str, ...]) -> str:
    return ", ".join("'" + v.replace("'", "''") + "'" for v in values)


# An audited MCP tool call by a person (columns of ``activity_log``).
PEOPLE_MCP_WHERE = (
    f"agent_id = 'auto' AND auth_method IN ({_sql_list(PEOPLE_AUTH_METHODS)}) "
    f"AND tool_name NOT IN ({_sql_list(POLL_TOOLS)})"
)
# A chat turn by a person (never the background scorecard).
PEOPLE_CHAT_WHERE = "tool_name = 'chat_turn' AND agent_id = 'chat'"


def ts(now: datetime) -> str:
    return now.astimezone(UTC).strftime(TS_FORMAT)


def activity_cutoff(now: datetime) -> str:
    return ts(now - timedelta(days=ACTIVITY_KEEP_DAYS))


def months_back(day: date, months: int) -> date:
    """The same day ``months`` calendar months earlier (clamped to the month's end)."""
    y, m = divmod(day.year * 12 + (day.month - 1) - months, 12)
    m += 1
    for d in range(day.day, 27, -1):
        try:
            return date(y, m, d)
        except ValueError:
            continue
    return date(y, m, min(day.day, 28))


def usage_cutoff(now: datetime) -> str:
    return months_back(now.astimezone(UTC).date(), USAGE_KEEP_MONTHS).isoformat()


def delete_activity_sql() -> str:
    """One chunk of step 1 (params: activity cutoff, chunk)."""
    return (
        "DELETE FROM activity_log WHERE id IN "
        f"(SELECT id FROM activity_log WHERE {ACTIVITY_WHERE} ORDER BY id LIMIT ?)"
    )


def delete_usage_sql() -> str:
    """One chunk of step 2 (params: usage cutoff, chunk)."""
    return (
        "DELETE FROM usage_daily WHERE id IN "
        f"(SELECT id FROM usage_daily WHERE {USAGE_WHERE} ORDER BY id LIMIT ?)"
    )


def delete_llm_usage_sql(table: str) -> str:
    """One chunk of step 3 for one of ``LLM_USAGE_TABLES`` (params: usage
    cutoff, chunk). Only those two names are accepted (no caller text)."""
    if table not in LLM_USAGE_TABLES:
        raise ValueError("not an llm usage table")
    if table == "llm_usage_daily":
        return (
            "DELETE FROM llm_usage_daily WHERE id IN "
            f"(SELECT id FROM llm_usage_daily WHERE {LLM_USAGE_WHERE} ORDER BY id LIMIT ?)"
        )
    return (
        "DELETE FROM llm_usage_system_daily WHERE id IN "
        f"(SELECT id FROM llm_usage_system_daily WHERE {LLM_USAGE_WHERE} ORDER BY id LIMIT ?)"
    )


def delete_discovery_sql() -> str:
    """One chunk of step 4 (#1556; params: usage cutoff, chunk)."""
    return (
        "DELETE FROM discovery_daily WHERE id IN "
        f"(SELECT id FROM discovery_daily WHERE {DISCOVERY_WHERE} ORDER BY id LIMIT ?)"
    )

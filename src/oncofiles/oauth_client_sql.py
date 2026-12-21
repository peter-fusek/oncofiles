"""MCP OAuth client (DCR) predicates, shared by production and the dry run (#1555).

* :data:`REGISTERED_SINCE_WHERE` with :func:`window_start` is the rolling
  24-hour window ``DCR_REGISTRATION_DAILY_MAX`` counts
  (``persistent_oauth.PersistentOAuthProvider.register_client``: the count
  and the insert are ONE conditional statement, :data:`CAPPED_INSERT_SQL`,
  so two containers of a rolling deploy cannot both pass the last slot), and
  the window the identical-registration dedupe looks back over.
* :data:`TOKENLESS_WHERE` with :func:`gc_cutoff` matches client rows older
  than :data:`TOKENLESS_GRACE_S` that hold no row in ``mcp_oauth_tokens``.
  Nothing deletes them yet: removing them needs a RUNBOOK lifecycle row and a
  maintainer decision (#1555). ``oncofiles.job_dryrun oauth_client_gc`` only
  COUNTS them on a read-only copy. Caveat for that decision: the token cleanup
  removes token rows 30 days after they expire, so "no token row" means "no
  live or recently expired token", not "never received a token".

``created_at`` is the ``%Y-%m-%dT%H:%M:%SZ`` text the table's DEFAULT writes
(migration 015), so the cutoffs compare as text in that same format.

This module imports nothing from ``oncofiles`` (no config, no DB driver): the
dry run loads it without touching the environment.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

CUTOFF_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
# The DCR cap and the dedupe look back this far.
WINDOW_S = 24 * 3600
# A client row this old without any token row is a GC candidate (count only).
TOKENLESS_GRACE_S = 24 * 3600

# Client rows registered at or after the window start (param: the start text).
REGISTERED_SINCE_WHERE = "created_at >= ?"

# Insert a client only while fewer than the cap were registered in the window
# (params: client_id, client_info_json, window start, cap).
CAPPED_INSERT_SQL = (
    "INSERT INTO mcp_oauth_clients (client_id, client_info_json) "
    "SELECT ?, ? WHERE (SELECT COUNT(*) FROM mcp_oauth_clients "
    f"WHERE {REGISTERED_SINCE_WHERE}) < ?"
)

# Client rows older than the cutoff without any token row (param: the cutoff text).
TOKENLESS_WHERE = (
    "created_at < ? AND NOT EXISTS (SELECT 1 FROM mcp_oauth_tokens t "
    "WHERE t.client_id = mcp_oauth_clients.client_id)"
)


def _fmt(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime(CUTOFF_FORMAT)


def window_start(now: datetime) -> str:
    """The start of the rolling registration window ending at ``now``."""
    return _fmt(now - timedelta(seconds=WINDOW_S))


def gc_cutoff(now: datetime) -> str:
    """Client rows created before this text are old enough to count as token-less."""
    return _fmt(now - timedelta(seconds=TOKENLESS_GRACE_S))

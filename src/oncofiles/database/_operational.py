"""Operational: agent state, activity log, OAuth tokens."""

from __future__ import annotations

import logging
from datetime import date, timedelta

from oncofiles.models import (
    ActivityLogEntry,
    ActivityLogQuery,
    AgentState,
    OAuthToken,
)

from ._converters import _row_to_activity_log, _row_to_agent_state, _row_to_oauth_token
from ._tenant import require_patient_id

logger = logging.getLogger(__name__)

# "key" is a reserved word — always quote it in SQL and use aliased SELECT
_AGENT_STATE_SELECT = (
    'SELECT id, agent_id, "key" AS state_key, value, patient_id,'
    " created_at, updated_at FROM agent_state"
)


class OperationalMixin:
    """Agent state, activity log, and OAuth token operations."""

    # ── Agent state (#32) ────────────────────────────────────────────────

    async def set_agent_state(self, state: AgentState) -> AgentState:
        """Upsert an agent state key-value pair. Returns the saved state.

        ``state.patient_id`` is required (#791); system aggregates use
        ``SYSTEM_NO_PATIENT``.
        """
        pid = require_patient_id(state.patient_id, allow_system=True)

        async def _do_upsert():
            await self.db.execute(
                """
                INSERT INTO agent_state (patient_id, agent_id, "key", value, updated_at)
                VALUES (?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
                ON CONFLICT(patient_id, agent_id, "key") DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (pid, state.agent_id, state.key, state.value),
            )
            await self.db.commit()

        await _do_upsert()

        async with self.db.execute(
            _AGENT_STATE_SELECT + ' WHERE patient_id = ? AND agent_id = ? AND "key" = ?',
            (pid, state.agent_id, state.key),
        ) as cursor:
            row = await cursor.fetchone()
            return _row_to_agent_state(row)

    async def get_agent_state(
        self, key: str, agent_id: str = "oncoteam", *, patient_id: str = ""
    ) -> AgentState | None:
        """Get a single agent state value by key, scoped by patient_id."""
        async with self.db.execute(
            _AGENT_STATE_SELECT + ' WHERE patient_id = ? AND agent_id = ? AND "key" = ?',
            (patient_id, agent_id, key),
        ) as cursor:
            row = await cursor.fetchone()
            return _row_to_agent_state(row) if row else None

    async def list_agent_states(
        self, agent_id: str = "oncoteam", *, patient_id: str = ""
    ) -> list[AgentState]:
        """List all state keys for an agent, scoped by patient_id."""
        async with self.db.execute(
            _AGENT_STATE_SELECT + ' WHERE patient_id = ? AND agent_id = ? ORDER BY "key"',
            (patient_id, agent_id),
        ) as cursor:
            rows = await cursor.fetchall()
            return [_row_to_agent_state(r) for r in rows]

    # ── Activity log (#38) ──────────────────────────────────────────────

    async def insert_activity_log(self, entry: ActivityLogEntry) -> ActivityLogEntry:
        """Append an activity log entry (immutable).

        Persists `patient_id` (#484 sweep follow-up) so read-side scoping in
        search_activity_log / get_activity_stats actually sees per-patient
        rows instead of all rows carrying the migration 029 DEFAULT.
        A call that acted on no single patient passes ``SYSTEM_NO_PATIENT``;
        ``''`` and the legacy defaults are rejected (#791).
        """
        require_patient_id(entry.patient_id, allow_system=True)
        _last_rowid: list[int] = []

        async def _do_insert():
            cursor = await self.db.execute(
                """
                INSERT INTO activity_log
                    (session_id, agent_id, tool_name, input_summary, output_summary,
                     duration_ms, status, error_message, tags, patient_id,
                     auth_method, caller_email_hash, client_kind, result, channel, key_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.session_id,
                    entry.agent_id,
                    entry.tool_name,
                    entry.input_summary,
                    entry.output_summary,
                    entry.duration_ms,
                    entry.status,
                    entry.error_message,
                    entry.tags,
                    entry.patient_id,
                    entry.auth_method,
                    entry.caller_email_hash,
                    entry.client_kind,
                    entry.result,
                    entry.channel,
                    entry.key_id,
                ),
            )
            await self.db.commit()
            _last_rowid.clear()
            _last_rowid.append(cursor.lastrowid)

        await _do_insert()
        entry.id = _last_rowid[0] if _last_rowid else None
        return entry

    async def count_chat_turns_on_day(
        self, *, patient_id: str, day: str, agent_id: str = "chat"
    ) -> int:
        """Accepted chat turns of one patient on one UTC day (#1052).

        Counts the ``chat_turn`` audit rows (one per turn, errors included)
        whose ``created_at`` (stored as ``YYYY-MM-DDTHH:MM:SSZ``, UTC) falls on
        ``day`` (ISO date). Seeds the in-memory daily turn limit after a
        restart; no table of its own. ``agent_id`` picks the kind: ``chat``
        (a person) or ``chat-scorecard`` (background turns, own budget).
        """
        start = date.fromisoformat(day)
        lo = f"{start.isoformat()}T00:00:00Z"
        hi = f"{(start + timedelta(days=1)).isoformat()}T00:00:00Z"
        async with self.db.execute(
            "SELECT COUNT(*) FROM activity_log "
            "WHERE patient_id = ? AND tool_name = 'chat_turn' AND agent_id = ? "
            "AND created_at >= ? AND created_at < ?",
            (patient_id, agent_id, lo, hi),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def log_soft_delete_activity(
        self,
        *,
        action: str,
        table: str,
        row_id: int,
        patient_id: str,
        actor: str | None,
    ) -> None:
        """Audit row for a soft delete / restore on a table without its own audit (#723).

        Writes ids only, never row content (titles and notes are PHI). A
        failure to write the audit row is logged and never undoes the delete.
        """
        try:
            await self.insert_activity_log(
                ActivityLogEntry(
                    patient_id=patient_id,
                    session_id="soft-delete",
                    agent_id=actor or "system",
                    tool_name=f"{action}:{table}",
                    input_summary=f"{table} id={row_id}",
                    output_summary=action,
                    tags='["soft-delete"]',
                )
            )
        except Exception:
            logger.exception("soft-delete audit row failed: %s %s id=%s", action, table, row_id)

    async def search_activity_log(self, query: ActivityLogQuery) -> list[ActivityLogEntry]:
        """Search activity log with filters.

        Patient scoping (#484 sweep follow-up): when `query.patient_id` is set,
        only rows with that patient_id are returned. Admin callers pass empty
        string to see system-wide. Prior to this fix the column existed
        (migration 029) but the SQL builder never filtered on it — any
        caller with search_activity_log MCP-tool access could enumerate
        every patient's agent/tool call history.
        """
        conditions: list[str] = []
        params: list[str | int] = []

        if query.patient_id:
            conditions.append("patient_id = ?")
            params.append(query.patient_id)
        if query.session_id:
            conditions.append("session_id = ?")
            params.append(query.session_id)
        if query.agent_id:
            conditions.append("agent_id = ?")
            params.append(query.agent_id)
        if query.tool_name:
            conditions.append("tool_name = ?")
            params.append(query.tool_name)
        if query.status:
            conditions.append("status = ?")
            params.append(query.status)
        if query.date_from:
            conditions.append("created_at >= ?")
            params.append(query.date_from.isoformat())
        if query.date_to:
            conditions.append("created_at <= ?")
            params.append(query.date_to.isoformat() + "T23:59:59Z")
        if query.text:
            like_param = f"%{query.text}%"
            conditions.append("(input_summary LIKE ? OR output_summary LIKE ?)")
            params.extend([like_param, like_param])

        where = " AND ".join(conditions) if conditions else "1=1"
        sql = f"SELECT * FROM activity_log WHERE {where} ORDER BY created_at DESC LIMIT ?"
        params.append(query.limit)

        async with self.db.execute(sql, params) as cursor:
            rows = await cursor.fetchall()
            return [_row_to_activity_log(r) for r in rows]

    async def get_activity_stats(
        self,
        session_id: str | None = None,
        agent_id: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        patient_id: str = "",
    ) -> list[dict]:
        """Get aggregated activity counts grouped by tool_name and status.

        Patient scoping (#484 sweep follow-up): when `patient_id` is non-empty,
        filter stats to that patient. Admin callers pass empty string for
        system-wide view. Prior behaviour leaked cross-patient aggregate
        counts to every caller.
        """
        conditions: list[str] = []
        params: list[str | int] = []

        if patient_id:
            conditions.append("patient_id = ?")
            params.append(patient_id)
        if session_id:
            conditions.append("session_id = ?")
            params.append(session_id)
        if agent_id:
            conditions.append("agent_id = ?")
            params.append(agent_id)
        if date_from:
            conditions.append("created_at >= ?")
            params.append(date_from.isoformat())
        if date_to:
            conditions.append("created_at <= ?")
            params.append(date_to.isoformat() + "T23:59:59Z")

        where = " AND ".join(conditions) if conditions else "1=1"
        sql = (
            f"SELECT tool_name, status, COUNT(*) as count, "
            f"AVG(duration_ms) as avg_duration_ms "
            f"FROM activity_log WHERE {where} "
            f"GROUP BY tool_name, status ORDER BY count DESC"
        )

        async with self.db.execute(sql, params) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    # ── OAuth tokens (#12) ─────────────────────────────────────────────

    async def upsert_oauth_token(self, token: OAuthToken) -> OAuthToken:
        """Insert or update OAuth tokens for a user/provider pair."""
        from oncofiles import google_token_seal

        require_patient_id(token.patient_id)
        at = {"patient_id": token.patient_id, "provider": token.provider}
        await self.db.execute(
            """
            INSERT INTO oauth_tokens
                (patient_id, provider, access_token, refresh_token, token_expiry,
                 gdrive_folder_id, gdrive_folder_name, owner_email, granted_scopes,
                 google_account_hash, google_account_hash_v, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
            ON CONFLICT(patient_id, provider) DO UPDATE SET
                access_token = excluded.access_token,
                refresh_token = excluded.refresh_token,
                token_expiry = excluded.token_expiry,
                gdrive_folder_id = excluded.gdrive_folder_id,
                gdrive_folder_name = COALESCE(
                    excluded.gdrive_folder_name, oauth_tokens.gdrive_folder_name),
                owner_email = COALESCE(excluded.owner_email, oauth_tokens.owner_email),
                granted_scopes = excluded.granted_scopes,
                -- #856: the account of THIS token, never kept from an older one
                -- (no COALESCE): a token stored without it is unknown.
                google_account_hash = excluded.google_account_hash,
                google_account_hash_v = excluded.google_account_hash_v,
                updated_at = excluded.updated_at
            """,
            (
                token.patient_id,
                token.provider,
                google_token_seal.for_store(token.access_token, column="access_token", **at),
                google_token_seal.for_store(token.refresh_token, column="refresh_token", **at),
                token.token_expiry.isoformat() if token.token_expiry else None,
                token.gdrive_folder_id,
                token.gdrive_folder_name,
                token.owner_email,
                token.granted_scopes,
                token.google_account_hash,
                token.google_account_hash_v,
            ),
        )
        await self.db.commit()
        return await self.get_oauth_token(token.patient_id, token.provider)

    async def count_google_oauth_accounts(self) -> dict:
        """Admin-only, cross-patient: Google accounts that granted the OAuth client.

        Counts only, never an e-mail. Two numbers:

        - ``accounts``: distinct keyed account hashes (``new_email_hash``) of
          every Google link ever STORED (``google_link`` activity_log rows with
          status ``ok``, written by ``google_link.store_google_link`` for both
          ``/oauth/callback`` and the MCP callback since #591). activity_log is
          append-only (#734), so a later revoke or re-link does not lower it,
          which matches how Google counts users against the unverified-app cap.
        - ``unaudited_links``: stored Google tokens (``oauth_tokens``) of patients
          with no such hashed audit row (linked before #591, or stored while no
          hash key existed). Their account is unknown, so each counts as one.
        """
        hashed_link = (
            "tool_name = 'google_link' AND status = 'ok' AND json_valid(input_summary) "
            "AND json_extract(input_summary, '$.new_email_hash') IS NOT NULL"
        )
        async with self.db.execute(
            "SELECT COUNT(DISTINCT json_extract(input_summary, '$.new_email_hash')) "
            f"FROM activity_log WHERE {hashed_link}"
        ) as cursor:
            row = await cursor.fetchone()
            accounts = int(row[0] or 0) if row else 0
        async with self.db.execute(
            "SELECT COUNT(*) FROM oauth_tokens WHERE provider = 'google' "
            "AND patient_id NOT IN (SELECT patient_id FROM activity_log "
            f"WHERE patient_id IS NOT NULL AND {hashed_link})"
        ) as cursor:
            row = await cursor.fetchone()
            unaudited = int(row[0] or 0) if row else 0
        return {"accounts": accounts, "unaudited_links": unaudited}

    async def get_oauth_token(self, patient_id: str, provider: str = "google") -> OAuthToken | None:
        """Get OAuth tokens for a user/provider pair."""
        async with self.db.execute(
            "SELECT * FROM oauth_tokens WHERE patient_id = ? AND provider = ?",
            (patient_id, provider),
        ) as cursor:
            row = await cursor.fetchone()
            return _row_to_oauth_token(row) if row else None

    async def delete_oauth_tokens(self, *, patient_id: str) -> int:
        """Remove every stored Google token of ONE patient (#856 Drive disconnect).

        Credential cleanup on the caregiver's explicit request: the row holds
        the access + refresh token and the folder link, so after this nothing
        can refresh or reach the patient's Drive. Drive files are untouched.
        Returns the number of rows removed.
        """
        patient_id = require_patient_id(patient_id)
        cursor = await self.db.execute(
            "DELETE FROM oauth_tokens WHERE patient_id = ?",
            (patient_id,),
        )
        await self.db.commit()
        return int(cursor.rowcount or 0)

    async def oauth_grants_for_disconnect(self, *, patient_id: str) -> list[dict]:
        """Refresh tokens of ONE patient, each with ``revocable`` (#856).

        Revoking a refresh token at Google ends the whole grant of our OAuth
        client for that Google account, so it may cut another patient's link.
        Decided ONLY from ``oauth_tokens.google_account_hash`` (+ ``_v``), which
        the OAuth callback writes in the same upsert as the token (migration
        104); never from the audit log, and never from ``owner_email`` (the
        Drive folder owner). Fail safe: a row is ``revocable`` only when its own
        hash is known at the current version, EVERY token row of another
        patient has a known current-version hash that differs, and no such row
        holds the same refresh token. NULL or another version = unknown =
        shared. Returns ``[{"refresh_token", "revocable"}]``; never logged.
        """
        from oncofiles import google_token_seal
        from oncofiles.google_link import GOOGLE_ACCOUNT_HASH_VERSION

        patient_id = require_patient_id(patient_id)

        def known(h, v) -> str | None:
            return h if (isinstance(h, str) and h and v == GOOGLE_ACCOUNT_HASH_VERSION) else None

        def grant(r) -> tuple[str, str | None]:
            token = google_token_seal.unseal(
                r[0], patient_id=r[3], provider=r[4], column="refresh_token"
            )
            # a token we cannot open may be the same one: its account is unknown
            return (token, known(r[1], r[2])) if token is not None else ("", None)

        async with self.db.execute(
            "SELECT refresh_token, google_account_hash, google_account_hash_v, "
            "patient_id, provider FROM oauth_tokens WHERE patient_id = ?",
            (patient_id,),
        ) as cursor:
            own = [grant(r) for r in await cursor.fetchall()]
        if not own:
            return []
        async with self.db.execute(
            "SELECT refresh_token, google_account_hash, google_account_hash_v, "
            "patient_id, provider FROM oauth_tokens WHERE patient_id != ?",
            (patient_id,),
        ) as cursor:
            others = [grant(r) for r in await cursor.fetchall()]
        other_accounts = {h for _, h in others}
        other_tokens = {tok for tok, _ in others}
        return [
            {
                "refresh_token": tok,
                "revocable": bool(tok)
                and account is not None
                and None not in other_accounts
                and account not in other_accounts
                and tok not in other_tokens,
            }
            for tok, account in own
        ]

    async def update_oauth_folder(
        self,
        patient_id: str,
        provider: str,
        folder_id: str,
        folder_name: str | None = None,
    ) -> None:
        """Set the GDrive folder ID (and optionally the display name) for a user's OAuth token."""
        await self.db.execute(
            "UPDATE oauth_tokens SET gdrive_folder_id = ?, gdrive_folder_name = ?, "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') "
            "WHERE patient_id = ? AND provider = ?",
            (folder_id, folder_name, patient_id, provider),
        )
        await self.db.commit()

    async def list_other_patient_folder_ids(self, *, patient_id: str) -> set[str]:
        """Drive folder ids connected by every patient except ``patient_id`` (#853).

        System-level read for the curated-folder bootstrap's isolation check:
        folder ids only, never tokens, names or e-mails.
        """
        async with self.db.execute(
            "SELECT DISTINCT gdrive_folder_id FROM oauth_tokens "
            "WHERE patient_id != ? AND gdrive_folder_id IS NOT NULL AND gdrive_folder_id != ''",
            (patient_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return {r["gdrive_folder_id"] if isinstance(r, dict) else r[0] for r in rows}

    async def update_oauth_access_token(
        self, patient_id: str, provider: str, access_token: str, token_expiry
    ) -> None:
        """Persist a refreshed access token (#591).

        Touches only ``access_token``, ``token_expiry`` and ``updated_at``: a
        refresh never changes ``owner_email``, the refresh token, the folder or
        the scopes.
        """
        from oncofiles import google_token_seal

        await self.db.execute(
            "UPDATE oauth_tokens SET access_token = ?, token_expiry = ?, "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') "
            "WHERE patient_id = ? AND provider = ?",
            (
                google_token_seal.for_store(
                    access_token, patient_id=patient_id, provider=provider, column="access_token"
                ),
                token_expiry.isoformat() if token_expiry else None,
                patient_id,
                provider,
            ),
        )
        await self.db.commit()

    async def update_oauth_owner_email(
        self, patient_id: str, provider: str, owner_email: str
    ) -> None:
        """Store the GDrive folder owner's email for permission sharing."""
        await self.db.execute(
            "UPDATE oauth_tokens SET owner_email = ?, "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') "
            "WHERE patient_id = ? AND provider = ?",
            (owner_email, patient_id, provider),
        )
        await self.db.commit()

    # ── Sync history ──────────────────────────────────────────────────────

    async def close_stale_syncs(self, *, stale_after_minutes: int = 10) -> int:
        """Mark truly-stuck 'running' sync records as timed out.

        Only rows whose started_at is older than stale_after_minutes are closed.
        Prevents a healthy concurrent sync from being flipped to 'timeout' just
        because a new sync started (#437).
        """
        cursor = await self.db.execute(
            """
            UPDATE sync_history SET
                status = 'timeout',
                finished_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now'),
                error_message = 'Marked as timed out (stale running record)'
            WHERE status = 'running'
              AND started_at < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)
            """,
            (f"-{stale_after_minutes} minutes",),
        )
        await self.db.commit()
        return cursor.rowcount

    async def insert_sync_history(self, trigger: str = "scheduled", *, patient_id: str) -> int:
        """Start a sync history record. Returns the row ID."""
        patient_id = require_patient_id(patient_id)
        # Clean up any stale 'running' records first (isolated — don't block insert)
        import logging

        try:
            stale = await self.close_stale_syncs()
            if stale:
                logging.getLogger(__name__).info(
                    "sync_history: closed %d stale running records", stale
                )
        except Exception:
            logging.getLogger(__name__).warning(
                "sync_history: failed to close stale records", exc_info=True
            )
        await self.db.execute(
            """
            INSERT INTO sync_history (started_at, sync_trigger, status, patient_id)
            VALUES (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'), ?, 'running', ?)
            """,
            (trigger, patient_id),
        )
        await self.db.commit()
        # Fetch the ID explicitly (pattern dates from the Turso era, #617)
        async with self.db.execute(
            "SELECT id FROM sync_history ORDER BY id DESC LIMIT 1"
        ) as cursor:
            row = await cursor.fetchone()
            return row["id"] if isinstance(row, dict) else row[0]

    async def complete_sync_history(
        self,
        sync_id: int,
        *,
        status: str = "completed",
        duration_s: float = 0.0,
        from_new: int = 0,
        from_updated: int = 0,
        from_errors: int = 0,
        to_exported: int = 0,
        to_organized: int = 0,
        to_renamed: int = 0,
        to_errors: int = 0,
        error_message: str | None = None,
        stats_json: str | None = None,
    ) -> None:
        """Complete a sync history record with results."""
        await self.db.execute(
            """
            UPDATE sync_history SET
                finished_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now'),
                status = ?,
                duration_s = ?,
                from_gdrive_new = ?,
                from_gdrive_updated = ?,
                from_gdrive_errors = ?,
                to_gdrive_exported = ?,
                to_gdrive_organized = ?,
                to_gdrive_renamed = ?,
                to_gdrive_errors = ?,
                error_message = ?,
                stats_json = ?
            WHERE id = ?
            """,
            (
                status,
                duration_s,
                from_new,
                from_updated,
                from_errors,
                to_exported,
                to_organized,
                to_renamed,
                to_errors,
                error_message,
                stats_json,
                sync_id,
            ),
        )
        await self.db.commit()

    async def get_sync_history(
        self, limit: int = 20, *, patient_id: str | None = None
    ) -> list[dict]:
        """Get recent sync history entries, optionally filtered by patient.

        patient_id semantics (#476 hardened): None = unscoped (admin/audit);
        any string (incl. "") = scoped — empty string matches 0 rows
        rather than silently bleeding cross-patient.
        """
        if patient_id is not None:
            async with self.db.execute(
                "SELECT * FROM sync_history WHERE patient_id = ? ORDER BY started_at DESC LIMIT ?",
                (patient_id, limit),
            ) as cursor:
                rows = await cursor.fetchall()
        else:
            async with self.db.execute(
                "SELECT * FROM sync_history ORDER BY started_at DESC LIMIT ?",
                (limit,),
            ) as cursor:
                rows = await cursor.fetchall()
        return [dict(r) for r in rows]

    async def get_last_successful_sync(self, *, patient_id: str) -> str | None:
        """Return the ISO timestamp of the last *completed* sync, or None.

        The staleness signal behind the #552 watchdog. Deliberately filters on
        ``status = 'completed'`` — ``get_sync_stats_summary`` exposes
        ``last_sync_at`` as ``MAX(started_at)`` over *all* rows, which stays
        fresh even when every run is failing, and so cannot detect an outage.

        Reads from ``sync_history`` rather than the in-memory
        ``_last_service_sync`` because the latter resets on every deploy — part
        of why a month-long outage stayed invisible.

        ``patient_id`` is a required keyword and is ANDed into the SQL, per the
        #499 scoping convention; an empty string matches zero rows.
        """
        async with self.db.execute(
            "SELECT MAX(finished_at) AS last_ok FROM sync_history "
            "WHERE status = 'completed' AND patient_id = ?",
            (patient_id,),
        ) as cursor:
            row = await cursor.fetchone()
            if row is None:
                return None
            return dict(row).get("last_ok")

    async def get_sync_stats_summary(self, *, patient_id: str | None = None) -> dict:
        """Get aggregate sync statistics for system_health.

        patient_id semantics (#476 hardened): None = unscoped (admin/audit);
        any string (incl. "") = scoped — empty string matches 0 rows.
        """
        pid_clause = "AND patient_id = ?" if patient_id is not None else ""
        params = [patient_id] if patient_id is not None else []
        async with self.db.execute(
            f"""
            SELECT
                COUNT(*) as total_syncs,
                SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) as successful,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) as failed,
                ROUND(AVG(duration_s), 1) as avg_duration_s,
                MAX(started_at) as last_sync_at,
                SUM(from_gdrive_new) as total_imported,
                SUM(from_gdrive_errors + to_gdrive_errors) as total_errors
            FROM sync_history
            WHERE started_at >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-7 days')
            {pid_clause}
            """,
            params,
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else {}

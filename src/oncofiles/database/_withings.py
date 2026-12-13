"""Withings connections (#1306, migration 131).

Raw rows only: the OAuth tokens arrive here already sealed (``tokens_enc``,
AES-GCM). Every rule lives in ``oncofiles.withings``.

Every helper takes a keyword-only ``patient_id`` and filters on it in SQL,
except ``due_withings_connections`` (the pull loop's queue, system-wide by
design). Nothing is ever deleted (#734): a disconnect sets ``status`` and
clears the sealed credential.
"""

from __future__ import annotations

from ._base import DatabaseBase
from ._tenant import require_patient_id

# withings_connections.status
WITHINGS_STATUSES = ("connected", "needs_reauth", "disconnected")
# withings_connections.last_pull_result
WITHINGS_PULL_RESULTS = (
    "ok",
    "rate_limited",
    "needs_reauth",
    "network",
    "api_error",
    "malformed",
    "token_unreadable",
    "patient_inactive",
    "internal",
)

_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ','now')"
_COLUMNS = (
    "patient_id, row_uuid, status, tokens_enc, access_expires_at, granted_scope, "
    "connected_at, disconnected_at, meas_lastupdate, synced_through_date, next_pull_at, "
    "last_pull_at, last_pull_result, last_pull_json, consecutive_failures, updated_at"
)


class WithingsMixin(DatabaseBase):
    async def get_withings_connection(self, *, patient_id: str) -> dict | None:
        async with self.db.execute(
            f"SELECT {_COLUMNS} FROM withings_connections WHERE patient_id = ?",
            (patient_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def store_withings_connection(
        self,
        *,
        patient_id: str,
        row_uuid: str,
        tokens_enc: bytes,
        access_expires_at: str,
        granted_scope: str,
        connected_by_hash: str | None,
        now: str,
    ) -> None:
        """A new grant: status connected, checkpoints reset, first pull now."""
        pid = require_patient_id(patient_id)
        await self.db.execute(
            f"""INSERT INTO withings_connections
                  (patient_id, row_uuid, status, tokens_enc, access_expires_at, granted_scope,
                   connected_by_hash, connected_at, next_pull_at, consecutive_failures)
                VALUES (?, ?, 'connected', ?, ?, ?, ?, ?, ?, 0)
                ON CONFLICT (patient_id) DO UPDATE SET
                  row_uuid = excluded.row_uuid, status = 'connected',
                  tokens_enc = excluded.tokens_enc,
                  access_expires_at = excluded.access_expires_at,
                  granted_scope = excluded.granted_scope,
                  connected_by_hash = excluded.connected_by_hash,
                  connected_at = excluded.connected_at, disconnected_at = NULL,
                  meas_lastupdate = NULL, synced_through_date = NULL,
                  next_pull_at = excluded.next_pull_at, consecutive_failures = 0,
                  updated_at = {_NOW}""",
            (pid, row_uuid, tokens_enc, access_expires_at, granted_scope, connected_by_hash, now,
             now),
        )  # fmt: skip
        await self.db.commit()

    async def update_withings_tokens(
        self, *, patient_id: str, row_uuid: str, tokens_enc: bytes, access_expires_at: str
    ) -> bool:
        """Refreshed tokens of THIS grant (``row_uuid``) while it is connected."""
        cursor = await self.db.execute(
            f"""UPDATE withings_connections
                   SET tokens_enc = ?, access_expires_at = ?, updated_at = {_NOW}
                 WHERE patient_id = ? AND row_uuid = ? AND status = 'connected'""",
            (tokens_enc, access_expires_at, patient_id, row_uuid),
        )
        await self.db.commit()
        return bool(cursor.rowcount)

    async def finish_withings_pull(
        self,
        *,
        patient_id: str,
        row_uuid: str,
        result: str,
        counts_json: str,
        now: str,
        next_pull_at: str | None,
        consecutive_failures: int,
        meas_lastupdate: int | None = None,
        synced_through_date: str | None = None,
        status: str | None = None,
    ) -> bool:
        """Record one pull of THIS grant. Checkpoints move only when given."""
        if result not in WITHINGS_PULL_RESULTS:
            result = "internal"
        if status is not None and status not in WITHINGS_STATUSES:
            raise ValueError("unknown withings status")
        cursor = await self.db.execute(
            f"""UPDATE withings_connections
                   SET last_pull_at = ?, last_pull_result = ?, last_pull_json = ?,
                       next_pull_at = ?, consecutive_failures = ?,
                       meas_lastupdate = COALESCE(?, meas_lastupdate),
                       synced_through_date = COALESCE(?, synced_through_date),
                       status = COALESCE(?, status), updated_at = {_NOW}
                 WHERE patient_id = ? AND row_uuid = ? AND status = 'connected'""",
            (now, result, counts_json, next_pull_at, consecutive_failures, meas_lastupdate,
             synced_through_date, status, patient_id, row_uuid),
        )  # fmt: skip
        await self.db.commit()
        return bool(cursor.rowcount)

    async def disconnect_withings(self, *, patient_id: str, now: str) -> bool:
        """Status disconnected and the sealed credential cleared (stored
        measurements stay). False when there was nothing to disconnect."""
        cursor = await self.db.execute(
            f"""UPDATE withings_connections
                   SET status = 'disconnected', tokens_enc = NULL, access_expires_at = NULL,
                       disconnected_at = ?, next_pull_at = NULL, updated_at = {_NOW}
                 WHERE patient_id = ? AND status != 'disconnected'""",
            (now, patient_id),
        )
        await self.db.commit()
        return bool(cursor.rowcount)

    async def due_withings_connections(self, *, now: str, limit: int = 20) -> list[dict]:
        """Connected grants of active patients whose next pull is due (the loop)."""
        async with self.db.execute(
            """SELECT w.patient_id, w.row_uuid, w.tokens_enc, w.access_expires_at,
                       w.meas_lastupdate, w.synced_through_date, w.consecutive_failures,
                       p.slug
                  FROM withings_connections w
                  JOIN patients p ON p.patient_id = w.patient_id
                 WHERE w.status = 'connected' AND p.is_active = 1
                   AND w.next_pull_at IS NOT NULL AND w.next_pull_at <= ?
                 ORDER BY w.next_pull_at LIMIT ?""",
            (now, int(limit)),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

"""Device connector tokens and settings (#1305, migration 125).

Raw rows only: the ingest token arrives here already hashed (``token_hash``)
and is never stored in clear. Every rule lives in ``oncofiles.apple_health``.

Caregiver-side helpers take a keyword-only ``patient_id`` and filter on it in
SQL. The one cross-patient read is ``live_device_token`` by the keyed hash of
the token itself, which is the point of the token. Nothing is ever deleted
(#734): a revoke sets ``revoked_at``, a disconnect sets ``enabled = 0``.
"""

from __future__ import annotations

from ._base import DatabaseBase
from ._tenant import require_patient_id

# connector ids of device_ingest_tokens / device_source_settings.source
DEVICE_SOURCES = ("apple_health",)
# device_source_settings.import_state: the export upload in the background
IMPORT_STATES = ("running", "done", "failed", "interrupted")
# device_source_settings.import_code: the result of the last import
IMPORT_CODES = (
    "ok",
    "restart",
    "cancelled",
    "internal",
    "not_zip_or_xml",
    "zip_unreadable",
    "zip_too_many_members",
    "export_xml_not_found",
    "zip_encrypted",
    "zip_ratio",
    "xml_too_large",
    "xml_malformed",
    "xml_token_too_large",
    "not_an_apple_health_export",
    "entity_declaration",
)

_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ','now')"


class DeviceSourcesMixin(DatabaseBase):
    async def insert_device_token(
        self,
        *,
        patient_id: str,
        source: str,
        token_hash: str,
        created_by_hash: str | None,
        created_at: str,
    ) -> int:
        pid = require_patient_id(patient_id)
        cursor = await self.db.execute(
            """INSERT INTO device_ingest_tokens
                 (patient_id, source, token_hash, created_by_hash, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (pid, source, token_hash, created_by_hash, created_at),
        )
        await self.db.commit()
        return int(cursor.lastrowid)

    async def list_device_tokens(self, *, patient_id: str, source: str) -> list[dict]:
        """Token rows without the hash (id and times only)."""
        async with self.db.execute(
            """SELECT id, created_at, revoked_at, last_used_at FROM device_ingest_tokens
                WHERE patient_id = ? AND source = ? ORDER BY id DESC""",
            (patient_id, source),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def count_device_tokens_since(self, *, patient_id: str, source: str, since: str) -> int:
        async with self.db.execute(
            """SELECT COUNT(*) FROM device_ingest_tokens
                WHERE patient_id = ? AND source = ? AND created_at >= ?""",
            (patient_id, source, since),
        ) as cursor:
            return int((await cursor.fetchone())[0])

    async def revoke_device_tokens(
        self, *, patient_id: str, source: str, revoked_at: str, token_id: int | None = None
    ) -> int:
        """Revoke one live token of this patient (``token_id``) or all of them."""
        sql = (
            f"UPDATE device_ingest_tokens SET revoked_at = ?, updated_at = {_NOW} "
            "WHERE patient_id = ? AND source = ? AND revoked_at IS NULL"
        )
        params: list = [revoked_at, patient_id, source]
        if token_id is not None:
            sql += " AND id = ?"
            params.append(token_id)
        cursor = await self.db.execute(sql, params)
        await self.db.commit()
        return int(cursor.rowcount or 0)

    async def live_device_token(self, *, token_hash: str, source: str) -> dict | None:
        """The live token row of this hash whose patient is active, else None."""
        async with self.db.execute(
            """SELECT t.id, t.patient_id FROM device_ingest_tokens t
                 JOIN patients p ON p.patient_id = t.patient_id
                WHERE t.token_hash = ? AND t.source = ? AND t.revoked_at IS NULL
                  AND p.is_active = 1""",
            (token_hash, source),
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def touch_device_token(self, token_id: int, *, patient_id: str, now: str) -> None:
        await self.db.execute(
            f"""UPDATE device_ingest_tokens SET last_used_at = ?, updated_at = {_NOW}
                 WHERE id = ? AND patient_id = ? AND revoked_at IS NULL""",
            (now, token_id, patient_id),
        )
        await self.db.commit()

    async def get_device_source_settings(self, *, patient_id: str, source: str) -> dict | None:
        async with self.db.execute(
            """SELECT enabled, metrics_json, last_import_at, last_import_json, import_uuid,
                      import_state, import_code, import_started_at, import_finished_at,
                      updated_at
                 FROM device_source_settings WHERE patient_id = ? AND source = ?""",
            (patient_id, source),
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def upsert_device_source_settings(
        self, *, patient_id: str, source: str, enabled: bool, metrics_json: str
    ) -> None:
        pid = require_patient_id(patient_id)
        await self.db.execute(
            f"""INSERT INTO device_source_settings (patient_id, source, enabled, metrics_json)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (patient_id, source) DO UPDATE SET
                  enabled = excluded.enabled, metrics_json = excluded.metrics_json,
                  updated_at = {_NOW}""",
            (pid, source, 1 if enabled else 0, metrics_json),
        )
        await self.db.commit()

    async def note_device_import(
        self, *, patient_id: str, source: str, at: str, counts_json: str
    ) -> None:
        await self.db.execute(
            f"""UPDATE device_source_settings
                   SET last_import_at = ?, last_import_json = ?, updated_at = {_NOW}
                 WHERE patient_id = ? AND source = ?""",
            (at, counts_json, patient_id, source),
        )
        await self.db.commit()

    async def start_device_import(
        self, *, patient_id: str, source: str, import_uuid: str, now: str
    ) -> bool:
        """Mark an export import ``running`` unless one already runs for this
        patient (conditional UPDATE); False = one is running."""
        cursor = await self.db.execute(
            f"""UPDATE device_source_settings
                   SET import_uuid = ?, import_state = 'running', import_code = NULL,
                       import_started_at = ?, import_finished_at = NULL, updated_at = {_NOW}
                 WHERE patient_id = ? AND source = ?
                   AND (import_state IS NULL OR import_state != 'running')""",
            (import_uuid, now, patient_id, source),
        )
        await self.db.commit()
        return bool(cursor.rowcount)

    async def finish_device_import(
        self, *, patient_id: str, source: str, import_uuid: str, state: str, code: str, now: str
    ) -> bool:
        """End THIS import (matched by its id) with ``state`` and a code."""
        if state not in IMPORT_STATES:
            raise ValueError("unknown import state")
        if code not in IMPORT_CODES:
            code = "internal"
        cursor = await self.db.execute(
            f"""UPDATE device_source_settings
                   SET import_state = ?, import_code = ?, import_finished_at = ?,
                       updated_at = {_NOW}
                 WHERE patient_id = ? AND source = ? AND import_uuid = ?""",
            (state, code, now, patient_id, source, import_uuid),
        )
        await self.db.commit()
        return bool(cursor.rowcount)

    async def mark_interrupted_device_imports(self, *, now: str) -> int:
        """At startup: every import still ``running`` was cut by a restart."""
        cursor = await self.db.execute(
            f"""UPDATE device_source_settings
                   SET import_state = 'interrupted', import_code = 'restart',
                       import_finished_at = ?, updated_at = {_NOW}
                 WHERE import_state = 'running'""",
            (now,),
        )
        await self.db.commit()
        return int(cursor.rowcount or 0)

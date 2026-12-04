"""Encrypted OCR cache of the curated ingest (#1137, migration 115).

Raw rows only: the entry arrives sealed (``entry_enc``) and leaves sealed.
Sealing, the cache key and every reuse rule live in
``oncofiles.curated.ocr_cache``; nothing else reads or writes
``ocr_cache_entries``.

Every helper takes a keyword-only ``patient_id``, passes it through the #791
tenant guard on writes and filters on it in SQL, so a foreign patient's rows
never match. The deletes are the table's retention (a reproducible technical
cache, never a patient document; RUNBOOK lifecycle, #734 allowlist): rows a
successful real run consumed, and rows older than the cache's TTL.
"""

from __future__ import annotations

from ._base import DatabaseBase
from ._tenant import require_patient_id

CHUNK_ROWS = 500


class OcrCacheMixin(DatabaseBase):
    async def ocr_cache_rows(self, *, patient_id: str, since: str) -> list[dict]:
        """This patient's sealed rows written at or after ``since``."""
        async with self.db.execute(
            """SELECT id, source_sha256, ocr_key, row_uuid, entry_enc, created_at
               FROM ocr_cache_entries WHERE patient_id = ? AND created_at >= ?""",
            (patient_id, since),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def put_ocr_cache_entry(
        self,
        *,
        patient_id: str,
        source_sha256: str,
        ocr_key: str,
        row_uuid: str,
        entry_enc: bytes,
    ) -> None:
        """Insert or replace (same patient, bytes and key) one sealed entry."""
        pid = require_patient_id(patient_id)
        await self.db.execute(
            """INSERT INTO ocr_cache_entries
                   (patient_id, source_sha256, ocr_key, row_uuid, entry_enc, created_at)
               VALUES (?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%SZ','now'))
               ON CONFLICT (patient_id, source_sha256, ocr_key) DO UPDATE SET
                   row_uuid = excluded.row_uuid,
                   entry_enc = excluded.entry_enc,
                   created_at = excluded.created_at""",
            (pid, source_sha256, ocr_key, row_uuid, entry_enc),
        )
        await self.db.commit()

    async def holding_ocr_sources(self, *, patient_id: str) -> list[dict]:
        """This patient's live held documents (#950) whose local reading
        recorded its OCR key (``holding.ocr``): id, mime type and metadata.
        Their pages are read with ``get_ocr_pages(..., patient_id=)``."""
        async with self.db.execute(
            """SELECT id, mime_type, structured_metadata FROM documents
               WHERE patient_id = ? AND file_id LIKE 'holding:%' AND deleted_at IS NULL
                 AND json_extract(structured_metadata, '$.holding.extract') = 'done'
                 AND json_extract(structured_metadata, '$.holding.ocr.key') IS NOT NULL""",
            (patient_id,),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def delete_ocr_cache_entries(self, *, patient_id: str, ids: list[int]) -> int:
        """Retention: rows of this patient a successful real run consumed."""
        pid = require_patient_id(patient_id)
        total = 0
        ids = [int(i) for i in ids]
        for start in range(0, len(ids), CHUNK_ROWS):
            chunk = ids[start : start + CHUNK_ROWS]
            marks = ",".join("?" * len(chunk))
            cursor = await self.db.execute(
                f"DELETE FROM ocr_cache_entries WHERE patient_id = ? AND id IN ({marks})",
                (pid, *chunk),
            )
            total += int(cursor.rowcount or 0)
            await self.db.commit()
        return total

    async def delete_expired_ocr_cache(self, *, patient_id: str, before: str) -> int:
        """Retention: this patient's rows written before ``before`` (the TTL)."""
        pid = require_patient_id(patient_id)
        cursor = await self.db.execute(
            "DELETE FROM ocr_cache_entries WHERE patient_id = ? AND created_at < ?",
            (pid, before),
        )
        await self.db.commit()
        return int(cursor.rowcount or 0)

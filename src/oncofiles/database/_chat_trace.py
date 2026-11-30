"""Encrypted per-turn chat traces (#1049, migration 111).

Raw rows only: the trace arrives sealed (``trace_enc``) and leaves sealed.
Encryption, bounding and decryption live in ``oncofiles.chat_trace``; nothing
else writes or reads ``chat_turn_traces``.

Every patient helper takes a keyword-only ``patient_id``, passes it through the
#791 tenant guard on writes and filters on it in SQL, so a foreign patient or
trace simply matches no row. The one cross-patient statement is the 7-day
retention of the ``chat_history_retention`` loop (``oncofiles.chat_retention``,
maintainer decision 2026-11-29, /privacy), the table's one allowlisted hard
delete (#734 lock), chunked and committed per chunk.
"""

from __future__ import annotations

from oncofiles import chat_retention_sql as q

from ._base import DatabaseBase
from ._tenant import require_patient_id


class ChatTraceMixin(DatabaseBase):
    async def add_chat_trace(
        self,
        *,
        patient_id: str,
        trace_uuid: str,
        trace_enc: bytes,
        created_at: str | None = None,
    ) -> int:
        """Insert one sealed trace; returns its id."""
        pid = require_patient_id(patient_id)
        cursor = await self.db.execute(
            """INSERT INTO chat_turn_traces (patient_id, trace_uuid, trace_enc, created_at)
               VALUES (?, ?, ?, COALESCE(?, strftime('%Y-%m-%dT%H:%M:%SZ','now')))""",
            (pid, trace_uuid, trace_enc, created_at),
        )
        await self.db.commit()
        return int(cursor.lastrowid)

    async def get_chat_trace(
        self, *, patient_id: str, trace_uuid: str, not_before: str
    ) -> dict | None:
        """One trace of one patient written at or after ``not_before`` (the
        7-day window); a foreign, unknown or older trace → None."""
        async with self.db.execute(
            """SELECT trace_uuid, trace_enc, created_at FROM chat_turn_traces
               WHERE patient_id = ? AND trace_uuid = ? AND created_at >= ?""",
            (patient_id, trace_uuid, not_before),
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    # ── retention (cross-patient, the chat_history_retention loop only) ──

    async def count_expired_chat_traces(self, *, trace_cutoff: str) -> int:
        """Rows the 7-day retention would delete (report mode)."""
        async with self.db.execute(
            f"SELECT COUNT(*) FROM chat_turn_traces WHERE {q.TRACE_WHERE}", (trace_cutoff,)
        ) as cursor:
            return int((await cursor.fetchone())[0] or 0)

    async def delete_expired_chat_traces(self, *, trace_cutoff: str) -> int:
        """Traces older than 7 days are deleted, in chunks, committed each."""
        total = 0
        while True:
            cursor = await self.db.execute(
                "DELETE FROM chat_turn_traces WHERE id IN "
                f"(SELECT id FROM chat_turn_traces WHERE {q.TRACE_WHERE} ORDER BY id LIMIT ?)",
                (trace_cutoff, q.CHUNK_ROWS),
            )
            n = int(cursor.rowcount or 0)
            await self.db.commit()
            total += n
            if n < q.CHUNK_ROWS:
                return total

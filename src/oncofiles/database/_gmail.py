"""Gmail email entry database mixin (+ the #1316 label source's settings)."""

from __future__ import annotations

from oncofiles.database._converters import _row_to_email_entry
from oncofiles.database._tenant import require_patient_id
from oncofiles.models import EmailEntry, EmailQuery

# Columns of gmail_import_settings that update_gmail_import_state may set.
_GMAIL_STATE_COLUMNS = frozenset(
    {
        "history_checkpoint",
        "listing_checkpoint",
        "relist_after_date",
        "initial_done_at",
        "last_run_at",
        "last_ok_at",
    }
)
_IN_CHUNK = 400  # placeholders per IN (...) query


class GmailMixin:
    """CRUD operations for email_entries table."""

    async def upsert_email_entry(self, entry: EmailEntry) -> EmailEntry:
        """Insert or update an email entry (idempotent by gmail_message_id)."""
        require_patient_id(entry.patient_id)
        async with self.db.execute(
            """
            INSERT INTO email_entries
                (patient_id, gmail_message_id, thread_id, subject, sender, recipients,
                 date, body_snippet, body_text, labels, has_attachments,
                 ai_summary, ai_relevance_score, structured_metadata,
                 linked_document_ids, is_medical, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
            ON CONFLICT(patient_id, gmail_message_id) DO UPDATE SET
                thread_id = excluded.thread_id,
                subject = excluded.subject,
                sender = excluded.sender,
                recipients = excluded.recipients,
                date = excluded.date,
                body_snippet = excluded.body_snippet,
                body_text = excluded.body_text,
                labels = excluded.labels,
                has_attachments = excluded.has_attachments,
                ai_summary = COALESCE(excluded.ai_summary, email_entries.ai_summary),
                ai_relevance_score = COALESCE(
                    excluded.ai_relevance_score, email_entries.ai_relevance_score),
                structured_metadata = COALESCE(
                    excluded.structured_metadata, email_entries.structured_metadata),
                linked_document_ids = excluded.linked_document_ids,
                is_medical = excluded.is_medical,
                updated_at = excluded.updated_at
            """,
            (
                entry.patient_id,
                entry.gmail_message_id,
                entry.thread_id,
                entry.subject,
                entry.sender,
                entry.recipients,
                entry.date.isoformat(),
                entry.body_snippet,
                entry.body_text,
                entry.labels,
                1 if entry.has_attachments else 0,
                entry.ai_summary,
                entry.ai_relevance_score,
                entry.structured_metadata,
                entry.linked_document_ids,
                1 if entry.is_medical else 0,
            ),
        ) as cursor:
            last_id = cursor.lastrowid
        await self.db.commit()
        # Re-fetch to get defaults
        if last_id:
            result = await self.get_email_entry(last_id, patient_id=entry.patient_id)
            if result:
                return result
        # Fallback: fetch by gmail_message_id
        return await self.get_email_entry_by_gmail_id(entry.gmail_message_id, entry.patient_id)

    async def get_email_entry(self, entry_id: int, *, patient_id: str) -> EmailEntry | None:
        """Get an email entry by internal ID, scoped to ``patient_id`` (#533).

        The patient filter is part of the SQL, so another patient's id reads
        as "not found" (no existence oracle), the same shape as #499.
        """
        async with self.db.execute(
            "SELECT * FROM email_entries WHERE id = ? AND patient_id = ?",
            (entry_id, patient_id),
        ) as cursor:
            row = await cursor.fetchone()
            return _row_to_email_entry(row) if row else None

    async def get_email_entry_by_gmail_id(
        self, gmail_message_id: str, patient_id: str
    ) -> EmailEntry | None:
        """Get an email entry by Gmail message ID."""
        async with self.db.execute(
            "SELECT * FROM email_entries WHERE patient_id = ? AND gmail_message_id = ?",
            (patient_id, gmail_message_id),
        ) as cursor:
            row = await cursor.fetchone()
            return _row_to_email_entry(row) if row else None

    async def search_email_entries(self, query: EmailQuery, patient_id: str) -> list[EmailEntry]:
        """Search email entries with text, date, and medical filters."""
        conditions = ["patient_id = ?"]
        params: list = [patient_id]
        if query.text:
            like = f"%{query.text}%"
            conditions.append("(subject LIKE ? OR body_snippet LIKE ? OR sender LIKE ?)")
            params.extend([like, like, like])
        if query.date_from:
            conditions.append("date >= ?")
            params.append(query.date_from.isoformat())
        if query.date_to:
            conditions.append("date <= ?")
            params.append(query.date_to.isoformat() + "T23:59:59Z")
        if query.is_medical is not None:
            conditions.append("is_medical = ?")
            params.append(1 if query.is_medical else 0)
        if query.sender:
            conditions.append("sender LIKE ?")
            params.append(f"%{query.sender}%")
        where = " AND ".join(conditions)
        sql = f"SELECT * FROM email_entries WHERE {where} ORDER BY date DESC LIMIT ?"
        params.append(min(query.limit, 200))
        async with self.db.execute(sql, params) as cursor:
            rows = await cursor.fetchall()
            return [_row_to_email_entry(r) for r in rows]

    async def list_email_entries(self, patient_id: str, limit: int = 50) -> list[EmailEntry]:
        """List recent email entries."""
        async with self.db.execute(
            "SELECT * FROM email_entries WHERE patient_id = ? ORDER BY date DESC LIMIT ?",
            (patient_id, min(limit, 200)),
        ) as cursor:
            rows = await cursor.fetchall()
            return [_row_to_email_entry(r) for r in rows]

    async def count_email_entries(self, patient_id: str) -> int:
        """Count email entries for a user."""
        async with self.db.execute(
            "SELECT COUNT(*) FROM email_entries WHERE patient_id = ?", (patient_id,)
        ) as cursor:
            row = await cursor.fetchone()
            return row["COUNT(*)"] if isinstance(row, dict) else row[0]

    # ── #1316: Gmail label source ────────────────────────────────────────

    async def record_gmail_import(
        self,
        *,
        patient_id: str,
        gmail_message_id: str,
        thread_id: str,
        sent_at: str,
        sender_hash: str | None,
        attachment_count: int,
        filed_count: int,
        skipped: dict[str, int],
        filed_drive_ids: list[str],
        linked_document_ids: list[int],
    ) -> None:
        """One handled message of the label import: ids, date, counts only.

        Subject, sender address, recipients and body stay empty; a second
        write for the same message is a no-op (``ON CONFLICT DO NOTHING``).
        """
        import json

        require_patient_id(patient_id)
        await self.db.execute(
            """
            INSERT INTO email_entries
                (patient_id, gmail_message_id, thread_id, date, has_attachments,
                 sender_hash, attachment_count, filed_count, skipped_json,
                 filed_drive_ids_json, linked_document_ids, is_medical, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1,
                    strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
            ON CONFLICT(patient_id, gmail_message_id) DO NOTHING
            """,
            (
                patient_id,
                gmail_message_id,
                thread_id,
                sent_at,
                1 if attachment_count else 0,
                sender_hash,
                attachment_count,
                filed_count,
                json.dumps(dict(sorted(skipped.items()))),
                json.dumps(list(filed_drive_ids)),
                json.dumps(list(linked_document_ids)),
            ),
        )
        await self.db.commit()

    async def gmail_imported_ids(self, message_ids: list[str], *, patient_id: str) -> set[str]:
        """The subset of ``message_ids`` already in ``email_entries`` for the patient."""
        found: set[str] = set()
        ids = list(dict.fromkeys(message_ids))
        for i in range(0, len(ids), _IN_CHUNK):
            chunk = ids[i : i + _IN_CHUNK]
            marks = ",".join("?" * len(chunk))
            async with self.db.execute(
                "SELECT gmail_message_id FROM email_entries "
                f"WHERE patient_id = ? AND gmail_message_id IN ({marks})",
                (patient_id, *chunk),
            ) as cursor:
                found.update(r[0] for r in await cursor.fetchall())
        return found

    async def gmail_files_filed_since(self, *, patient_id: str, since: str) -> int:
        """Files the label import filed for the patient since ``since`` (ISO, Z)."""
        async with self.db.execute(
            "SELECT COALESCE(SUM(filed_count), 0) FROM email_entries "
            "WHERE patient_id = ? AND sender_hash IS NOT NULL AND created_at >= ?",
            (patient_id, since),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0] or 0)

    async def get_gmail_import_settings(self, *, patient_id: str) -> dict | None:
        async with self.db.execute(
            "SELECT * FROM gmail_import_settings WHERE patient_id = ?", (patient_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def set_gmail_import_label(
        self, *, patient_id: str, label_id: str | None, updated_by_hash: str | None
    ) -> bool:
        """Store the chosen label (None = read nothing). True when it changed.

        A changed label resets the checkpoints (a fresh listing of the new
        label); the same label again keeps them.
        """
        require_patient_id(patient_id)
        before = await self.get_gmail_import_settings(patient_id=patient_id)
        await self.db.execute(
            """
            INSERT INTO gmail_import_settings (patient_id, gmail_label_id, updated_by_hash)
            VALUES (?, ?, ?)
            ON CONFLICT(patient_id) DO UPDATE SET
                history_checkpoint = CASE WHEN gmail_import_settings.gmail_label_id
                    IS excluded.gmail_label_id THEN gmail_import_settings.history_checkpoint END,
                listing_checkpoint = CASE WHEN gmail_import_settings.gmail_label_id
                    IS excluded.gmail_label_id THEN gmail_import_settings.listing_checkpoint END,
                relist_after_date = CASE WHEN gmail_import_settings.gmail_label_id
                    IS excluded.gmail_label_id THEN gmail_import_settings.relist_after_date END,
                initial_done_at = CASE WHEN gmail_import_settings.gmail_label_id
                    IS excluded.gmail_label_id THEN gmail_import_settings.initial_done_at END,
                gmail_label_id = excluded.gmail_label_id,
                updated_by_hash = excluded.updated_by_hash,
                updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
            """,
            (patient_id, label_id, updated_by_hash),
        )
        await self.db.commit()
        return (before or {}).get("gmail_label_id") != label_id

    async def list_gmail_import_targets(self) -> list[dict]:
        """Settings rows with a chosen label of active patients, oldest first."""
        async with self.db.execute(
            """SELECT s.* FROM gmail_import_settings s
               JOIN patients p ON p.patient_id = s.patient_id
               WHERE s.gmail_label_id IS NOT NULL AND p.is_active = 1
               ORDER BY s.id"""
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def update_gmail_import_state(
        self,
        *,
        patient_id: str,
        label_id: str,
        add_messages: int = 0,
        add_files: int = 0,
        **fields: str | None,
    ) -> bool:
        """Checkpoints / times of a run, only while ``label_id`` is still the
        chosen label (a label changed mid-run keeps its fresh state). True
        when the row was updated."""
        unknown = set(fields) - _GMAIL_STATE_COLUMNS
        if unknown:
            raise ValueError(f"not a gmail_import_settings state column: {sorted(unknown)}")
        sets = [f"{name} = ?" for name in fields]
        params: list = list(fields.values())
        sets.append("messages_imported = messages_imported + ?")
        sets.append("files_filed = files_filed + ?")
        params += [int(add_messages), int(add_files)]
        async with self.db.execute(
            f"UPDATE gmail_import_settings SET {', '.join(sets)} "
            "WHERE patient_id = ? AND gmail_label_id = ?",
            (*params, patient_id, label_id),
        ) as cursor:
            changed = cursor.rowcount
        await self.db.commit()
        return bool(changed)

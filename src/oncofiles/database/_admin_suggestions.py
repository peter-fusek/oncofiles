"""Storage of administrative events read from documents (#1674, migration 156).

Only already checked, sealed rows move here (``oncofiles.admin_suggestions``).
Every helper takes a keyword-only ``patient_id`` and filters on it in SQL.
Nothing is deleted (#734): a decided suggestion keeps its row.
"""

from __future__ import annotations

from ._admin_events import _row
from ._base import DatabaseBase
from ._tenant import require_patient_id

_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
_COLUMNS = (
    "suggestion_uuid", "row_uuid", "content_hash", "kind", "action", "event_date",
    "valid_from_date", "valid_until_date", "sources_json", "text_enc", "extracted_by",
)  # fmt: skip
_EVENT_COLUMNS = (
    "event_uuid", "row_uuid", "grant_key_hash", "payload_hash", "content_hash", "kind", "action",
    "event_date", "valid_from_date", "valid_until_date", "date_sources_json", "text_enc",
    "source_document_id", "page_number", "verification", "extracted_by", "client_kind",
    "created_by", "reviewed_by", "corrected_from_json",
)  # fmt: skip


class AdminSuggestionsMixin(DatabaseBase):
    async def _admin_suggestion(self, patient_id: str, where: str, value: str) -> dict | None:
        async with self.db.execute(
            f"SELECT * FROM admin_event_suggestions WHERE patient_id = ? AND {where} = ?",
            (patient_id, value),
        ) as cur:
            row = await cur.fetchone()
        return _row(row) if row else None

    async def admin_suggestion_by_uuid(
        self, *, patient_id: str, suggestion_uuid: str
    ) -> dict | None:
        return await self._admin_suggestion(patient_id, "suggestion_uuid", suggestion_uuid)

    async def admin_suggestion_by_content(
        self, *, patient_id: str, content_hash: str
    ) -> dict | None:
        return await self._admin_suggestion(patient_id, "content_hash", content_hash)

    async def open_admin_suggestions(self, *, patient_id: str) -> list[dict]:
        async with self.db.execute(
            "SELECT * FROM admin_event_suggestions WHERE patient_id = ? AND state = 'open' "
            "ORDER BY id",
            (patient_id,),
        ) as cur:
            return [_row(r) for r in await cur.fetchall()]

    async def insert_admin_suggestion(self, *, patient_id: str, row: dict) -> None:
        pid = require_patient_id(patient_id)
        marks = ", ".join("?" * len(_COLUMNS))
        await self.db.execute(
            f"INSERT INTO admin_event_suggestions (patient_id, state, version, "
            f"{', '.join(_COLUMNS)}) VALUES (?, 'open', 1, {marks})",
            (pid, *(row[c] for c in _COLUMNS)),
        )
        await self.db.commit()

    async def add_admin_suggestion_source(
        self, *, patient_id: str, suggestion_uuid: str, expected_version: int, sources_json: str
    ) -> bool:
        """Another document prints the same event (an undecided row only)."""
        cur = await self.db.execute(
            f"UPDATE admin_event_suggestions SET sources_json = ?, version = version + 1, "
            f"updated_at = {_NOW} WHERE patient_id = ? AND suggestion_uuid = ? AND version = ? "
            "AND state = 'open'",
            (sources_json, patient_id, suggestion_uuid, expected_version),
        )
        await self.db.commit()
        return cur.rowcount == 1

    async def dismiss_admin_suggestion(
        self, *, patient_id: str, suggestion_uuid: str, expected_version: int, agent: str
    ) -> bool:
        done = await self._decide(patient_id, suggestion_uuid, expected_version, agent, "dismissed")
        await self.db.commit()
        return done

    async def _decide(self, patient_id, suggestion_uuid, version, agent, state) -> bool:
        cur = await self.db.execute(
            f"UPDATE admin_event_suggestions SET state = ?, reviewed_by = ?, reviewed_at = {_NOW}, "
            f"version = version + 1, updated_at = {_NOW} WHERE patient_id = ? "
            "AND suggestion_uuid = ? AND version = ? AND state = 'open'",
            (state, agent, patient_id, suggestion_uuid, version),
        )
        return cur.rowcount == 1

    async def accept_admin_suggestion(
        self, *, patient_id: str, suggestion_uuid: str, expected_version: int, agent: str,
        event: dict,
    ) -> bool:  # fmt: skip
        """Write the confirmed event and close its suggestion, in one commit.
        The event is written only while the suggestion is open in the version
        the person saw; its ``event_uuid`` is the suggestion's (UNIQUE), so the
        same suggestion can never give two events."""
        pid = require_patient_id(patient_id)
        marks = ", ".join("?" * len(_EVENT_COLUMNS))
        try:
            cur = await self.db.execute(
                f"INSERT INTO admin_events (patient_id, status, version, "
                f"{', '.join(_EVENT_COLUMNS)}) SELECT ?, 'active', 1, {marks} WHERE EXISTS "
                "(SELECT 1 FROM admin_event_suggestions WHERE patient_id = ? "
                "AND suggestion_uuid = ? AND version = ? AND state = 'open')",
                (pid, *(event.get(c) for c in _EVENT_COLUMNS), pid, suggestion_uuid,
                 expected_version),
            )  # fmt: skip
            if cur.rowcount != 1:  # decided or changed meanwhile: nothing written
                return False
            await self._decide(pid, suggestion_uuid, expected_version, agent, "accepted")
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return True

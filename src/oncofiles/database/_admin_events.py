"""Administrative events storage (#1674, migration 155).

Only validated, already sealed rows move here (``oncofiles.admin_events``).
Every helper takes a keyword-only ``patient_id`` and filters on it in SQL, so a
row of another patient is simply not found. Nothing is deleted (#734).
"""

from __future__ import annotations

from ._base import DatabaseBase
from ._tenant import require_patient_id

_COLUMNS = (
    "event_uuid", "row_uuid", "grant_key_hash", "external_id", "payload_hash", "content_hash",
    "kind", "action", "event_date", "valid_from_date", "valid_until_date", "date_sources_json",
    "document_form", "text_enc", "verification", "extracted_by", "client_kind", "created_by",
)  # fmt: skip


def _row(raw) -> dict:
    """A row with the period under the names the tools use."""
    row = dict(raw)
    row["valid_from"], row["valid_until"] = row["valid_from_date"], row["valid_until_date"]
    return row


class AdminEventsMixin(DatabaseBase):
    async def _admin_event_where(self, patient_id: str, where: str, params: tuple) -> dict | None:
        async with self.db.execute(
            f"SELECT * FROM admin_events WHERE patient_id = ? AND deleted_at IS NULL AND {where} "
            "ORDER BY id LIMIT 1",
            (patient_id, *params),
        ) as cur:
            row = await cur.fetchone()
        return _row(row) if row else None

    async def admin_event_by_uuid(self, *, patient_id: str, event_uuid: str) -> dict | None:
        return await self._admin_event_where(patient_id, "event_uuid = ?", (event_uuid,))

    async def admin_event_by_external(
        self, *, patient_id: str, grant_key_hash: str, external_id: str
    ) -> dict | None:
        return await self._admin_event_where(
            patient_id, "grant_key_hash = ? AND external_id = ?", (grant_key_hash, external_id)
        )

    async def admin_event_by_content(self, *, patient_id: str, content_hash: str) -> dict | None:
        return await self._admin_event_where(
            patient_id, "content_hash = ? AND status = 'active'", (content_hash,)
        )

    async def admin_event_rows(self, *, patient_id: str) -> list[dict]:
        """The patient's active events, oldest first."""
        async with self.db.execute(
            "SELECT * FROM admin_events WHERE patient_id = ? AND status = 'active' "
            "AND deleted_at IS NULL ORDER BY id",
            (patient_id,),
        ) as cur:
            return [_row(r) for r in await cur.fetchall()]

    async def admin_events_saved_since(self, *, patient_id: str, since: str) -> int:
        async with self.db.execute(
            "SELECT COUNT(*) FROM admin_events WHERE patient_id = ? AND created_at >= ?",
            (patient_id, since),
        ) as cur:
            return int((await cur.fetchone())[0])

    async def insert_admin_event(self, *, patient_id: str, row: dict) -> dict:
        pid = require_patient_id(patient_id)
        row = row | {f"{k}_date": row[k] for k in ("valid_from", "valid_until")}
        marks = ", ".join("?" * len(_COLUMNS))
        await self.db.execute(
            f"INSERT INTO admin_events (patient_id, status, version, {', '.join(_COLUMNS)}) "
            f"VALUES (?, 'active', 1, {marks})",
            (pid, *(row.get(c) for c in _COLUMNS)),
        )
        await self.db.commit()
        return await self.admin_event_by_uuid(patient_id=pid, event_uuid=row["event_uuid"])

    async def review_admin_event(
        self, *, patient_id: str, event_uuid: str, expected_version: int, values: dict
    ) -> bool:
        """A person's decision on an unreviewed event, on the version they saw."""
        sets = ", ".join(f"{c} = ?" for c in values)
        cur = await self.db.execute(
            f"UPDATE admin_events SET {sets}, version = version + 1, "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') "
            "WHERE patient_id = ? AND event_uuid = ? AND version = ? AND status = 'active' "
            "AND verification = 'unverified' AND deleted_at IS NULL",
            (*values.values(), patient_id, event_uuid, expected_version),
        )
        await self.db.commit()
        return cur.rowcount == 1

    async def retract_admin_event(self, *, patient_id: str, event_uuid: str, reason: str) -> bool:
        """Withdraw an active event nobody confirmed. False = nothing matched."""
        cur = await self.db.execute(
            "UPDATE admin_events SET status = 'retracted', retract_reason = ?, "
            "retracted_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now'), "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now'), version = version + 1 "
            "WHERE patient_id = ? AND event_uuid = ? AND status = 'active' "
            "AND verification = 'unverified' AND deleted_at IS NULL",
            (reason, patient_id, event_uuid),
        )
        await self.db.commit()
        return cur.rowcount == 1

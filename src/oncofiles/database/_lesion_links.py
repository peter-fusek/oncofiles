"""A person's decisions on lesion links across imaging examinations (#1102).

The links are computed at read time (``oncofiles.lesion_links``); this table
(migration 114) keeps the confirm / reject decision per link with the two
lesions' printed identity keys, so a confirmed link can be rebuilt while both
lesions exist. A new decision soft-deletes the earlier decisions on the same
link; nothing is ever deleted (#734). Every helper takes a keyword-only
``patient_id`` and filters on it in SQL; a decision is recorded only when
both source documents belong to that patient.
"""

from __future__ import annotations

from oncofiles.lesion_links import DECISIONS as LESION_LINK_DECISIONS
from oncofiles.lesion_links import RULES as LESION_LINK_RULES

from ._base import DatabaseBase

_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"


class LesionLinksMixin(DatabaseBase):
    async def lesion_link_reviews(self, *, patient_id: str) -> list[dict]:
        """Active decisions of one patient, oldest first."""
        async with self.db.execute(
            "SELECT id, link_uuid, earlier_key, later_key, earlier_fact_uuid, later_fact_uuid, "
            "earlier_document_id, later_document_id, decision, proposed_as, match_reason, "
            "created_at FROM lesion_link_reviews WHERE patient_id = ? AND deleted_at IS NULL "
            "ORDER BY id",
            (patient_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def record_lesion_link_review(
        self,
        *,
        patient_id: str,
        link_uuid: str,
        earlier_key: str,
        later_key: str,
        earlier_fact_uuid: str | None,
        later_fact_uuid: str | None,
        earlier_document_id: int,
        later_document_id: int,
        decision: str,
        proposed_as: str,
        match_reason: str | None,
        decided_by: str,
        supersede_ids: list[int] | tuple = (),
    ) -> int:
        """Store one decision. The earlier active decisions of this link (same
        ``link_uuid``, plus ``supersede_ids``: decisions the read side applied
        to it under another id) are soft-deleted in the same transaction.
        Raises ``ValueError`` for an unknown code, a missing key or a document
        that is not this patient's."""
        if decision not in LESION_LINK_DECISIONS or proposed_as not in LESION_LINK_RULES:
            raise ValueError("unknown lesion link decision or rule")
        if not patient_id or not link_uuid or not earlier_key or not later_key:
            raise ValueError("patient_id, link_uuid and both lesion keys are required")
        async with self.db.execute(
            "SELECT COUNT(*) FROM documents WHERE patient_id = ? AND id IN (?, ?)",
            (patient_id, earlier_document_id, later_document_id),
        ) as cur:
            (owned,) = await cur.fetchone()
        if owned != len({earlier_document_id, later_document_id}):
            raise ValueError("link ends must both belong to the same patient")
        ids = [int(i) for i in supersede_ids if isinstance(i, int)]
        try:
            await self.db.execute(
                f"UPDATE lesion_link_reviews SET deleted_at = {_NOW}, deleted_by = ? "
                "WHERE patient_id = ? AND deleted_at IS NULL AND (link_uuid = ? "
                f"OR id IN ({','.join('?' * len(ids)) or 'NULL'}))",
                (decided_by, patient_id, link_uuid, *ids),
            )
            cur = await self.db.execute(
                "INSERT INTO lesion_link_reviews (patient_id, link_uuid, earlier_key, later_key, "
                "earlier_fact_uuid, later_fact_uuid, earlier_document_id, later_document_id, "
                "decision, proposed_as, match_reason, decided_by) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (patient_id, link_uuid, earlier_key, later_key, earlier_fact_uuid,
                 later_fact_uuid, earlier_document_id, later_document_id, decision,
                 proposed_as, match_reason, decided_by),
            )  # fmt: skip
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return cur.lastrowid

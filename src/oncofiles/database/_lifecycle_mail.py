"""Lifecycle e-mail state (#1136, migration 115) and the counts the mails show.

``lifecycle_mail_log`` holds ONE row per patient and kind: the throttle state
of :mod:`oncofiles.lifecycle_mail`, so a deploy or restart never sends a mail
twice. A send is CLAIMED before it happens: one conditional UPDATE moves
``sent_at`` to the claim instant (the old value goes to ``previous_sent_at``)
only when the kind's window allows it, so two runs never both send. A send the
relay accepted is confirmed (``sent_count`` + 1); a refused one is released
(``sent_at`` back to ``previous_sent_at``, ``failed_at`` set, so the next claim
waits for the retry window). Nothing is ever deleted (#734).

Every helper takes a keyword-only ``patient_id`` and filters on it in SQL. The
count helpers return integers only: no name, no file name, no value.
"""

from __future__ import annotations

import logging

from ._base import DatabaseBase
from ._tenant import require_patient_id

logger = logging.getLogger(__name__)

LIFECYCLE_MAIL_KINDS = (
    "welcome", "first_ready", "digest", "attention", "reauth",
    "nudge_drive", "nudge_documents", "nudge_ask",
    "tip_chat", "tip_brief", "tip_email", "tip_verified", "tip_data",
)  # fmt: skip
_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
# Real curated runs only (the same filter as the dashboard activity log).
_NOT_RUNS = "trigger NOT IN ('reocr', 'reread', 'clinical', 'scorecard', 'lab', 'dry_report')"


def _kind(kind: str) -> str:
    if kind not in LIFECYCLE_MAIL_KINDS:
        raise ValueError(f"unknown lifecycle mail kind: {kind!r}")
    return kind


class LifecycleMailMixin(DatabaseBase):
    async def _ensure_lifecycle_row(self, *, patient_id: str, kind: str) -> None:
        await self.db.execute(
            "INSERT INTO lifecycle_mail_log (patient_id, kind, sent_count) VALUES (?, ?, 0) "
            "ON CONFLICT (patient_id, kind) DO NOTHING",
            (require_patient_id(patient_id), _kind(kind)),
        )

    async def lifecycle_mail_state(self, *, patient_id: str, kind: str) -> dict | None:
        """The row of one patient and kind (instants and counts), or None."""
        async with self.db.execute(
            "SELECT kind, sent_at, previous_sent_at, failed_at, sent_count, review_count, "
            "resent_at, resend_count "
            "FROM lifecycle_mail_log WHERE patient_id = ? AND kind = ?",
            (patient_id, _kind(kind)),
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def claim_lifecycle_mail(
        self,
        *,
        patient_id: str,
        kind: str,
        at: str,
        sent_before: str | None,
        failed_before: str,
    ) -> bool:
        """Claim one send at instant ``at``; True when this caller may send.

        ``sent_before`` None = a once-only kind (claimable only while never
        sent); else the last send must be at or before it (the kind's window).
        ``failed_before``: a refused send must be at or before it (retry window).
        """
        await self._ensure_lifecycle_row(patient_id=patient_id, kind=kind)
        window = "sent_at IS NULL" if sent_before is None else "(sent_at IS NULL OR sent_at <= ?)"
        params: list = [at]
        if sent_before is not None:
            params.append(sent_before)
        params += [failed_before, patient_id, kind]
        cur = await self.db.execute(
            "UPDATE lifecycle_mail_log SET previous_sent_at = sent_at, sent_at = ?, "
            f"updated_at = {_NOW} "
            f"WHERE {window} AND (failed_at IS NULL OR failed_at <= ?) "
            "AND patient_id = ? AND kind = ?",
            params,
        )
        await self.db.commit()
        return (getattr(cur, "rowcount", 0) or 0) == 1

    async def confirm_lifecycle_mail(self, *, patient_id: str, kind: str, at: str) -> None:
        """The relay accepted the send claimed at ``at``."""
        await self.db.execute(
            "UPDATE lifecycle_mail_log SET sent_count = sent_count + 1, failed_at = NULL, "
            f"updated_at = {_NOW} WHERE patient_id = ? AND kind = ? AND sent_at = ?",
            (require_patient_id(patient_id), _kind(kind), at),
        )
        await self.db.commit()

    async def note_lifecycle_resend(self, *, patient_id: str, kind: str, at: str) -> None:
        """An operator re-send the relay accepted (``resent_at``, ``resend_count``
        + 1); ``sent_at`` of the first send is never touched (migration 119)."""
        await self._ensure_lifecycle_row(patient_id=patient_id, kind=kind)
        await self.db.execute(
            "UPDATE lifecycle_mail_log SET resent_at = ?, "
            "resend_count = COALESCE(resend_count, 0) + 1, "
            f"updated_at = {_NOW} WHERE patient_id = ? AND kind = ?",
            (at, require_patient_id(patient_id), _kind(kind)),
        )
        await self.db.commit()

    async def release_lifecycle_mail(
        self, *, patient_id: str, kind: str, at: str, failed_at: str
    ) -> None:
        """The relay refused the send claimed at ``at``: the window of the last
        real send comes back, and ``failed_at`` starts the retry wait."""
        await self.db.execute(
            "UPDATE lifecycle_mail_log SET sent_at = previous_sent_at, failed_at = ?, "
            f"updated_at = {_NOW} WHERE patient_id = ? AND kind = ? AND sent_at = ?",
            (failed_at, require_patient_id(patient_id), _kind(kind), at),
        )
        await self.db.commit()

    async def set_lifecycle_review_count(self, *, patient_id: str, review_count: int) -> None:
        """The attention baseline: the review count last observed."""
        await self._ensure_lifecycle_row(patient_id=patient_id, kind="attention")
        await self.db.execute(
            f"UPDATE lifecycle_mail_log SET review_count = ?, updated_at = {_NOW} "
            "WHERE patient_id = ? AND kind = 'attention'",
            (max(0, int(review_count)), patient_id),
        )
        await self.db.commit()

    # ── counts shown in the mails (integers only) ────────────────────────

    async def count_curated_review_rows(self, *, patient_id: str) -> int:
        """Filed curated documents held for a person's review (the dashboard's
        ``review_needed``, decided by ``document_stage``; the inbox is never
        indexed, so inbox items are counted from the run report instead)."""
        from oncofiles import document_stage

        async with self.db.execute(
            "SELECT file_id, structured_metadata FROM documents "
            "WHERE patient_id = ? AND deleted_at IS NULL AND file_id LIKE 'gdrive:%'",
            (patient_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return sum(
            1
            for r in rows
            if document_stage.attention_reason(file_id=r[0], structured_metadata=r[1])
            == document_stage.REASON_REVIEW_NEEDED
        )

    async def count_filed_since(self, *, patient_id: str, since: str = "") -> int:
        """Documents filed by real curated runs started at or after ``since``
        ('' = all of the patient's runs)."""
        report = "CASE WHEN json_valid(report_json) THEN report_json END"
        result = "CASE WHEN d.type = 'object' THEN json_extract(d.value, '$.result') END"
        async with self.db.execute(
            f"""SELECT COALESCE(SUM((SELECT COUNT(*) FROM json_each({report}, '$.documents') AS d
                                     WHERE {result} = 'filed')), 0)
                FROM curated_runs
                WHERE patient_id = ? AND dry_run = 0 AND {_NOT_RUNS} AND started_at >= ?""",
            (patient_id, since or ""),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0] or 0)

    async def count_new_values_since(self, *, patient_id: str, since: str = "") -> int:
        """Active facts first written at or after ``since`` (a re-extraction
        re-inserts a fact as a newer version, which is not counted again)."""
        async with self.db.execute(
            "SELECT COUNT(*) FROM clinical_records WHERE patient_id = ? "
            "AND deleted_at IS NULL AND COALESCE(version_id, 1) = 1 AND created_at >= ?",
            (patient_id, since or ""),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0] or 0)

    async def set_lifecycle_recipient_hash(self, *, patient_id: str, value: str) -> None:
        """The verified lifecycle recipient (a keyed hash, never an address)."""
        await self.db.execute(
            "UPDATE patients SET lifecycle_recipient_hash = ? WHERE patient_id = ?",
            (value, require_patient_id(patient_id)),
        )
        await self.db.commit()

    async def get_lifecycle_recipient_hash(self, *, patient_id: str) -> str | None:
        async with self.db.execute(
            "SELECT lifecycle_recipient_hash FROM patients WHERE patient_id = ?", (patient_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return row[0] if row else None

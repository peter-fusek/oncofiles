"""State of the automatic post-filing extraction (#1137, migration 117).

``auto_extract_state`` holds one row per curated document and stage
(``lab`` | ``clinical``) that the automatic stage handled: ``done``,
``skipped`` (excluded, no text) or ``failed`` (retried from
``next_attempt_at`` until ``AUTO_EXTRACT_MAX_ATTEMPTS``). Rows are never
deleted (#734). An operator requeue (``auto_extract_requeue``, migration 127)
sets a row back to ``failed`` / ``requeued`` with ``attempts`` 0, due now, and
stamps ``requeued_at``: for a document indexed before ``AUTO_EXTRACT_SINCE`` a
stage is a candidate only while its row carries that stamp. Every write takes
a keyword-only ``patient_id`` and filters on it in SQL; the candidate read is a
system-level read for the background loop (ids, categories and times only, no
document content).
"""

from __future__ import annotations

from ._base import DatabaseBase
from ._tenant import require_patient_id

AUTO_EXTRACT_STAGES = ("lab", "clinical")
AUTO_EXTRACT_STATES = ("done", "skipped", "failed")
_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"


def _in(values) -> tuple[str, tuple]:
    vals = tuple(values)
    return ("(" + ",".join("?" * len(vals)) + ")") if vals else "(NULL)", vals


class AutoExtractMixin(DatabaseBase):
    async def auto_extract_candidates(
        self,
        *,
        since: str,
        now: str,
        lab_categories,
        clinical_skip_categories,
        max_attempts: int,
        patient_ids=None,
        without_patient_ids=(),
        limit: int = 500,
    ) -> list[dict]:
        """Curated documents indexed at or after ``since`` (``documents.created_at``,
        the first index of the mirror row) of patients enrolled in automatic
        processing, with at least one stage still to run: lab for a
        lab-bearing category, clinical for any other category not skipped; a
        stage is done when it has a ``done`` / ``skipped`` row, or a ``failed``
        row that is out of attempts or not due yet. Ids, categories and times
        only; the patient's own created time feeds the new-user ordering."""
        lab_in, lab_vals = _in(lab_categories)
        skip_in, skip_vals = _in(clinical_skip_categories)

        def finished(stage: str) -> str:
            return (
                "EXISTS (SELECT 1 FROM auto_extract_state s WHERE s.document_id = d.id "
                f"AND s.patient_id = d.patient_id AND s.stage = '{stage}' AND ("
                "s.state IN ('done', 'skipped') OR (s.state = 'failed' AND "
                "(s.attempts >= ? OR COALESCE(s.next_attempt_at, '') > ?))))"
            )

        def eligible(stage: str) -> str:
            # indexed since AUTO_EXTRACT_SINCE, or explicitly requeued by an operator
            return (
                "(d.created_at >= ? OR EXISTS (SELECT 1 FROM auto_extract_state r "
                "WHERE r.document_id = d.id AND r.patient_id = d.patient_id "
                f"AND r.stage = '{stage}' AND r.requeued_at IS NOT NULL))"
            )

        sql = (
            "SELECT d.id AS document_id, d.patient_id, d.category, d.created_at, "
            "p.created_at AS patient_created_at, (d.created_at >= ?) AS in_window "
            "FROM documents d "
            "JOIN curated_settings cs ON cs.patient_id = d.patient_id AND cs.nightly_enabled = 1 "
            "JOIN patients p ON p.patient_id = d.patient_id AND p.is_active = 1 "
            "WHERE d.file_id LIKE 'gdrive:%' AND d.deleted_at IS NULL "
            "AND json_extract(d.structured_metadata, '$.curated') IS NOT NULL "
            f"AND ((COALESCE(d.category, '') IN {lab_in} AND {eligible('lab')} "
            f"AND NOT {finished('lab')}) "
            f"OR (COALESCE(d.category, '') NOT IN {skip_in} AND {eligible('clinical')} "
            f"AND NOT {finished('clinical')}))"
        )
        params: tuple = (since, *lab_vals, since, max_attempts, now,
                         *skip_vals, since, max_attempts, now)  # fmt: skip
        if patient_ids is not None:
            pin, pvals = _in(patient_ids)
            sql += f" AND d.patient_id IN {pin}"
            params += pvals
        if without_patient_ids:
            pin, pvals = _in(without_patient_ids)
            sql += f" AND d.patient_id NOT IN {pin}"
            params += pvals
        sql += " ORDER BY d.id LIMIT ?"
        params += (int(limit),)
        async with self.db.execute(sql, params) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def auto_extract_states(self, *, patient_id: str, document_id: int) -> dict[str, dict]:
        """The stage rows of one document: stage → {state, result_code, attempts, ...}."""
        async with self.db.execute(
            "SELECT stage, state, result_code, extractor_version, attempts, next_attempt_at, "
            "requeued_at "
            "FROM auto_extract_state WHERE patient_id = ? AND document_id = ?",
            (patient_id, document_id),
        ) as cur:
            return {r["stage"]: dict(r) for r in await cur.fetchall()}

    async def record_auto_extract(
        self,
        *,
        patient_id: str,
        document_id: int,
        stage: str,
        state: str,
        result_code: str | None,
        extractor_version: str | None,
        next_attempt_at: str | None = None,
        count_attempt: bool = True,
    ) -> None:
        """Upsert the stage row of one document; ``attempts`` goes up by one,
        unless ``count_attempt`` is false (the local model was unavailable:
        not the document's attempt, the row only gets its next time)."""
        require_patient_id(patient_id)
        if stage not in AUTO_EXTRACT_STAGES or state not in AUTO_EXTRACT_STATES:
            raise ValueError("unknown auto extract stage or state")
        step = 1 if count_attempt else 0
        await self.db.execute(
            "INSERT INTO auto_extract_state (patient_id, document_id, stage, state, result_code, "
            "extractor_version, attempts, next_attempt_at) "
            "SELECT ?, id, ?, ?, ?, ?, ?, ? FROM documents WHERE id = ? AND patient_id = ? "
            "ON CONFLICT (document_id, stage) DO UPDATE SET state = excluded.state, "
            "result_code = excluded.result_code, extractor_version = excluded.extractor_version, "
            "attempts = auto_extract_state.attempts + ?, "
            f"next_attempt_at = excluded.next_attempt_at, updated_at = {_NOW} "
            "WHERE auto_extract_state.patient_id = excluded.patient_id",
            (patient_id, stage, state, result_code, extractor_version, step, next_attempt_at,
             document_id, patient_id, step),
        )  # fmt: skip
        await self.db.commit()

    async def auto_extract_gave_up_counts(self, *, max_attempts: int) -> dict[str, int]:
        """Stage → number of live documents whose automatic stage gave up
        (``failed`` with ``attempts`` at or above ``max_attempts``). A
        system-level count for the operator (counts only, no ids)."""
        async with self.db.execute(
            "SELECT s.stage, COUNT(*) AS n FROM auto_extract_state s "
            "JOIN documents d ON d.id = s.document_id AND d.patient_id = s.patient_id "
            "WHERE s.state = 'failed' AND s.attempts >= ? AND d.deleted_at IS NULL "
            "GROUP BY s.stage",
            (int(max_attempts),),
        ) as cur:
            got = {r["stage"]: int(r["n"]) for r in await cur.fetchall()}
        return {stage: got.get(stage, 0) for stage in AUTO_EXTRACT_STAGES}

    async def auto_extract_requeue_targets(
        self,
        *,
        patient_id: str,
        document_ids=None,
        before: str | None = None,
        limit: int = 200,
    ) -> tuple[list[dict], int]:
        """Documents an operator requeue may touch, of THIS patient only.

        With ``document_ids``: those ids that belong to the patient (any other
        id is simply absent), each with ``curated`` = a live curated mirror
        row. Without: the old-document backfill, the patient's live curated
        mirror rows indexed before ``before`` (``documents.created_at``) that
        have no ``auto_extract_state`` row at all, oldest first, at most
        ``limit``. Returns (rows, total matching before the cap). Ids,
        categories and times only."""
        curated = (
            "(d.file_id LIKE 'gdrive:%' AND d.deleted_at IS NULL "
            "AND json_extract(d.structured_metadata, '$.curated') IS NOT NULL)"
        )
        if document_ids is not None:
            din, dvals = _in(int(i) for i in document_ids)
            sql = (
                f"SELECT d.id AS document_id, d.category, d.created_at, {curated} AS curated "
                f"FROM documents d WHERE d.patient_id = ? AND d.id IN {din} ORDER BY d.id"
            )
            async with self.db.execute(sql, (patient_id, *dvals)) as cur:
                rows = [dict(r) for r in await cur.fetchall()]
            return rows, len(rows)
        if not before:
            raise ValueError("before is required for the backfill")
        where = (
            f"d.patient_id = ? AND {curated} AND d.created_at < ? AND NOT EXISTS "
            "(SELECT 1 FROM auto_extract_state s WHERE s.document_id = d.id "
            "AND s.patient_id = d.patient_id)"
        )
        async with self.db.execute(
            f"SELECT COUNT(*) FROM documents d WHERE {where}", (patient_id, before)
        ) as cur:
            total = int((await cur.fetchone())[0])
        async with self.db.execute(
            "SELECT d.id AS document_id, d.category, d.created_at, 1 AS curated "
            f"FROM documents d WHERE {where} ORDER BY d.id LIMIT ?",
            (patient_id, before, int(limit)),
        ) as cur:
            rows = [dict(r) for r in await cur.fetchall()]
        return rows, total

    async def requeue_auto_extract(self, *, patient_id: str, items) -> dict[str, int]:
        """Send (document_id, stage) pairs of THIS patient back to the automatic
        stage: an existing row becomes ``failed`` / ``requeued`` with
        ``attempts`` 0, due now, ``requeued_at`` now (its extractor version is
        kept); a missing row is inserted the same way. Never a DELETE (#734).
        One commit. Returns {"requeued": n, "inserted": n}."""
        require_patient_id(patient_id)
        out = {"requeued": 0, "inserted": 0}
        for document_id, stage in items:
            if stage not in AUTO_EXTRACT_STAGES:
                raise ValueError("unknown auto extract stage")
            async with self.db.execute(
                "SELECT 1 FROM auto_extract_state WHERE patient_id = ? AND document_id = ? "
                "AND stage = ?",
                (patient_id, int(document_id), stage),
            ) as cur:
                exists = await cur.fetchone() is not None
            if exists:
                await self.db.execute(
                    "UPDATE auto_extract_state SET state = 'failed', result_code = 'requeued', "
                    f"attempts = 0, next_attempt_at = {_NOW}, requeued_at = {_NOW}, "
                    f"updated_at = {_NOW} "
                    "WHERE patient_id = ? AND document_id = ? AND stage = ?",
                    (patient_id, int(document_id), stage),
                )
                out["requeued"] += 1
            else:
                await self.db.execute(
                    "INSERT INTO auto_extract_state (patient_id, document_id, stage, state, "
                    "result_code, extractor_version, attempts, next_attempt_at, requeued_at) "
                    f"SELECT ?, id, ?, 'failed', 'requeued', NULL, 0, {_NOW}, {_NOW} "
                    "FROM documents WHERE id = ? AND patient_id = ?",
                    (patient_id, stage, int(document_id), patient_id),
                )
                out["inserted"] += 1
        await self.db.commit()
        return out

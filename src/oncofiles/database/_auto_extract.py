"""State of the automatic post-filing extraction (#1137, migration 117).

``auto_extract_state`` holds one row per curated document and stage
(``lab`` | ``clinical``) that the automatic stage handled: ``done``,
``skipped`` (excluded, no text) or ``failed`` (retried from
``next_attempt_at`` until ``AUTO_EXTRACT_MAX_ATTEMPTS``). Rows are never
deleted (#734). Every write takes a keyword-only ``patient_id`` and filters on
it in SQL; the candidate read is a system-level read for the background loop
(ids, categories and times only, no document content).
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

        sql = (
            "SELECT d.id AS document_id, d.patient_id, d.category, d.created_at, "
            "p.created_at AS patient_created_at "
            "FROM documents d "
            "JOIN curated_settings cs ON cs.patient_id = d.patient_id AND cs.nightly_enabled = 1 "
            "JOIN patients p ON p.patient_id = d.patient_id AND p.is_active = 1 "
            "WHERE d.file_id LIKE 'gdrive:%' AND d.deleted_at IS NULL AND d.created_at >= ? "
            "AND json_extract(d.structured_metadata, '$.curated') IS NOT NULL "
            f"AND ((COALESCE(d.category, '') IN {lab_in} AND NOT {finished('lab')}) "
            f"OR (COALESCE(d.category, '') NOT IN {skip_in} AND NOT {finished('clinical')}))"
        )
        params: tuple = (since, *lab_vals, max_attempts, now, *skip_vals, max_attempts, now)
        if patient_ids is not None:
            pin, pvals = _in(patient_ids)
            sql += f" AND d.patient_id IN {pin}"
            params += pvals
        sql += " ORDER BY d.id LIMIT ?"
        params += (int(limit),)
        async with self.db.execute(sql, params) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def auto_extract_states(self, *, patient_id: str, document_id: int) -> dict[str, dict]:
        """The stage rows of one document: stage → {state, result_code, attempts, ...}."""
        async with self.db.execute(
            "SELECT stage, state, result_code, extractor_version, attempts, next_attempt_at "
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
    ) -> None:
        """Upsert the stage row of one document; ``attempts`` goes up by one."""
        require_patient_id(patient_id)
        if stage not in AUTO_EXTRACT_STAGES or state not in AUTO_EXTRACT_STATES:
            raise ValueError("unknown auto extract stage or state")
        await self.db.execute(
            "INSERT INTO auto_extract_state (patient_id, document_id, stage, state, result_code, "
            "extractor_version, attempts, next_attempt_at) "
            "SELECT ?, id, ?, ?, ?, ?, 1, ? FROM documents WHERE id = ? AND patient_id = ? "
            "ON CONFLICT (document_id, stage) DO UPDATE SET state = excluded.state, "
            "result_code = excluded.result_code, extractor_version = excluded.extractor_version, "
            "attempts = auto_extract_state.attempts + 1, "
            f"next_attempt_at = excluded.next_attempt_at, updated_at = {_NOW} "
            "WHERE auto_extract_state.patient_id = excluded.patient_id",
            (patient_id, stage, state, result_code, extractor_version, next_attempt_at,
             document_id, patient_id),
        )  # fmt: skip
        await self.db.commit()

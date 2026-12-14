"""Artifact registry storage (#1408, migration 133).

Only validated, already sealed rows move here (``oncofiles.artifacts``
validates and seals, ``tools/artifacts.py`` resolves the patient through the
ACL gate). Every helper takes a keyword-only ``patient_id`` and filters on it
in SQL: an artifact of another patient is simply not found. Nothing is ever
deleted (#734): archiving sets the status, versions are append-only.
"""

from __future__ import annotations

import json
from typing import Any

from ._base import DatabaseBase
from ._tenant import require_patient_id

_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
_ARTIFACT_SELECT = (
    "SELECT id, patient_id, artifact_uuid, title, url, client_kind, fact_ids_json, status, "
    "archived_at, version, created_at, updated_at FROM artifacts"
)
_VERSION_SELECT = (
    "SELECT id, artifact_id, version, row_uuid, source_enc, source_sha256, source_bytes, note, "
    "created_at FROM artifact_versions"
)


def _rows(raw) -> list[dict]:
    return [dict(r) for r in raw]


class ArtifactsMixin(DatabaseBase):
    # ── reads ───────────────────────────────────────────────────────────

    async def artifacts_list(
        self, *, patient_id: str, include_archived: bool = False, limit: int = 200
    ) -> list[dict]:
        """The patient's artifacts, newest change first, each with
        ``last_version_at`` (the newest version's time)."""
        sql = (
            "SELECT a.id, a.patient_id, a.artifact_uuid, a.title, a.url, a.client_kind, "
            "a.fact_ids_json, a.status, a.archived_at, a.version, a.created_at, a.updated_at, "
            "(SELECT MAX(v.created_at) FROM artifact_versions v WHERE v.artifact_id = a.id "
            "AND v.patient_id = a.patient_id) AS last_version_at "
            "FROM artifacts a WHERE a.patient_id = ?"
        )
        params: list[Any] = [patient_id]
        if not include_archived:
            sql += " AND a.status = 'active'"
        sql += " ORDER BY a.updated_at DESC, a.id DESC LIMIT ?"
        params.append(int(limit))
        async with self.db.execute(sql, tuple(params)) as cur:
            return _rows(await cur.fetchall())

    async def artifact_by_uuid(self, *, patient_id: str, artifact_uuid: str) -> dict | None:
        async with self.db.execute(
            f"{_ARTIFACT_SELECT} WHERE patient_id = ? AND artifact_uuid = ?",
            (patient_id, artifact_uuid),
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def artifact_versions(self, *, patient_id: str, artifact_id: int) -> list[dict]:
        async with self.db.execute(
            f"{_VERSION_SELECT} WHERE patient_id = ? AND artifact_id = ? ORDER BY version",
            (patient_id, int(artifact_id)),
        ) as cur:
            return _rows(await cur.fetchall())

    async def artifact_count(self, *, patient_id: str) -> int:
        async with self.db.execute(
            "SELECT COUNT(*) FROM artifacts WHERE patient_id = ?", (patient_id,)
        ) as cur:
            row = await cur.fetchone()
        return int(row[0] or 0) if row else 0

    async def artifact_known_fact_ids(self, *, patient_id: str, fact_ids: list[str]) -> set[str]:
        """The subset of ``fact_ids`` that are stable ids of THIS patient's live
        facts: a stored ``fhir_id``, else the id computed as the insert path
        would (``effective_fact_ids``, for rows written before stable ids)."""
        wanted = sorted(set(fact_ids))
        if not wanted:
            return set()
        found: set[str] = set()
        for start in range(0, len(wanted), 500):
            chunk = wanted[start : start + 500]
            async with self.db.execute(
                "SELECT DISTINCT fhir_id FROM clinical_records WHERE patient_id = ? "
                f"AND deleted_at IS NULL AND fhir_id IN ({','.join('?' * len(chunk))})",
                (patient_id, *chunk),
            ) as cur:
                found |= {r[0] for r in await cur.fetchall()}
        missing = set(wanted) - found
        if not missing:
            return found
        async with self.db.execute(
            "SELECT DISTINCT source_document_id FROM clinical_records WHERE patient_id = ? "
            "AND deleted_at IS NULL AND fhir_id IS NULL",
            (patient_id,),
        ) as cur:
            docs = [r[0] for r in await cur.fetchall()]
        if docs:
            computed = await self.effective_fact_ids(patient_id=patient_id, document_ids=docs)
            found |= missing & set(computed.values())
        return found

    # ── writes ──────────────────────────────────────────────────────────

    async def artifact_insert(
        self,
        *,
        patient_id: str,
        artifact_uuid: str,
        title: str,
        url: str | None,
        client_kind: str,
        created_by_hash: str,
        fact_ids: list[str] | None,
        version_row: dict,
        note: str | None,
    ) -> int:
        """One artifact and its version 1, in one transaction. Returns its row id."""
        require_patient_id(patient_id)
        try:
            cur = await self.db.execute(
                "INSERT INTO artifacts (patient_id, artifact_uuid, title, url, client_kind, "
                "created_by_hash, fact_ids_json, status, version) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'active', 1)",
                (
                    patient_id,
                    artifact_uuid,
                    title,
                    url,
                    client_kind,
                    created_by_hash,
                    json.dumps(fact_ids) if fact_ids is not None else None,
                ),
            )
            artifact_id = int(cur.lastrowid)
            await self._artifact_version_insert(
                patient_id, artifact_id, 1, version_row, note, created_by_hash
            )
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return artifact_id

    async def _artifact_version_insert(
        self,
        patient_id: str,
        artifact_id: int,
        version: int,
        row: dict,
        note: str | None,
        created_by_hash: str,
    ) -> None:
        await self.db.execute(
            "INSERT INTO artifact_versions (patient_id, artifact_id, version, row_uuid, "
            "source_enc, source_sha256, source_bytes, note, created_by_hash) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                patient_id,
                artifact_id,
                version,
                row["row_uuid"],
                row["source_enc"],
                row["source_sha256"],
                row["source_bytes"],
                note,
                created_by_hash,
            ),
        )

    async def artifact_add_version_row(
        self,
        *,
        patient_id: str,
        artifact_id: int,
        expected_version: int,
        version_row: dict,
        note: str | None,
        created_by_hash: str,
        fact_ids: list[str] | None,
        url: str | None,
        title: str | None,
    ) -> int | None:
        """Append version ``expected_version + 1`` to an ACTIVE artifact; also
        replaces ``fact_ids`` / ``url`` / ``title`` when given. None when the
        artifact moved on (another version, archived): nothing written."""
        require_patient_id(patient_id)
        new_version = int(expected_version) + 1
        sets = ["version = ?", f"updated_at = {_NOW}"]
        params: list[Any] = [new_version]
        if fact_ids is not None:
            sets.append("fact_ids_json = ?")
            params.append(json.dumps(fact_ids))
        if url is not None:
            sets.append("url = ?")
            params.append(url)
        if title is not None:
            sets.append("title = ?")
            params.append(title)
        try:
            cur = await self.db.execute(
                f"UPDATE artifacts SET {', '.join(sets)} WHERE id = ? AND patient_id = ? "
                "AND version = ? AND status = 'active'",
                (*params, int(artifact_id), patient_id, int(expected_version)),
            )
            if cur.rowcount != 1:
                await self.db.rollback()
                return None
            await self._artifact_version_insert(
                patient_id, int(artifact_id), new_version, version_row, note, created_by_hash
            )
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return new_version

    async def artifact_set_archived(
        self, *, patient_id: str, artifact_id: int, archived_by_hash: str
    ) -> bool:
        """Archive an active artifact (soft delete). False when it was not
        active (already archived): nothing written."""
        require_patient_id(patient_id)
        cur = await self.db.execute(
            f"UPDATE artifacts SET status = 'archived', archived_at = {_NOW}, "
            f"archived_by_hash = ?, updated_at = {_NOW} "
            "WHERE id = ? AND patient_id = ? AND status = 'active'",
            (archived_by_hash, int(artifact_id), patient_id),
        )
        await self.db.commit()
        return cur.rowcount == 1

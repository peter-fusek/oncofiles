"""Device-measured facts (#1304, epic #762): the storage half of ``device_store``.

``device_store.store`` validates a connector's batch and builds the rows; this
mixin writes them in ONE transaction on the single DB connection:

* a fact whose stable id (``fhir_id``) is not active yet is inserted (version 1,
  or the next version after a soft-deleted one);
* the same measurement delivered again (same ``metadata.digest``) is a no-op;
* a changed measurement (a day aggregate that grew during the day) becomes a
  new version: the old row is soft-deleted with an audit row, the new one keeps
  the ``fhir_id`` with ``version_id + 1`` (as ``replace_document_facts`` does);
* a row a person verified or corrected is never replaced (``kept_protected``);
* one ``provenance`` row per batch that wrote anything (activity ``import``,
  agent role ``author``, the ``devices`` row as agent).

Every statement is scoped by ``patient_id``; nothing is ever hard-deleted.
"""

from __future__ import annotations

import json
import uuid

from oncofiles import fact_identity
from oncofiles.database._tenant import require_patient_id

_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
DEVICE_SOURCE = "device"  # clinical_records.source of every device fact
DEVICE_AUDIT_SOURCE = "device-store"
_PROTECTED = fact_identity.PROTECTED

# columns device_store fills; everything else keeps its default
ROW_COLUMNS = (
    "record_type", "code", "occurred_at", "value_num", "unit", "value_canonical",
    "unit_canonical", "unit_ucum", "effective_start", "effective_end", "effective_precision",
    "result_status", "extracted_by", "verification", "metadata_json", "fhir_id",
)  # fmt: skip


def _digest(raw: str | None) -> str | None:
    try:
        meta = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return None
    return meta.get("digest") if isinstance(meta, dict) else None


class DeviceFactsMixin:
    """Idempotent writes of device-measured ``clinical_records`` facts."""

    async def _df_one(self, sql: str, params: tuple) -> dict | None:
        async with self.db.execute(sql, params) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def device_patient_active(self, *, patient_id: str) -> bool:
        row = await self._df_one(
            "SELECT is_active FROM patients WHERE patient_id = ?", (patient_id,)
        )
        return bool(row and row["is_active"])

    async def latest_device_rows(self, *, patient_id: str) -> list[dict]:
        """The newest device-measured fact per code (#1304), whatever its
        verification, for ``patient_overview``."""
        async with self.db.execute(
            "SELECT s.* FROM fact_series_v s WHERE s.patient_id = ? AND s.code IS NOT NULL "
            "AND s.extracted_by LIKE 'device:%' AND s.effective_at = ("
            "SELECT MAX(s2.effective_at) FROM fact_series_v s2 WHERE s2.patient_id = s.patient_id "
            "AND s2.code = s.code AND s2.extracted_by LIKE 'device:%') "
            "ORDER BY s.code, s.id",
            (patient_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def _df_audit(
        self, record_id: int, action: str, after: dict | None, reason: str, agent: str
    ) -> None:
        await self.db.execute(
            "INSERT INTO clinical_record_audit (record_id, action, after_json, changed_fields, "
            "reason, source, changed_by) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                record_id, action,
                json.dumps(after, ensure_ascii=False, default=str) if after else None,
                "deleted_at,deleted_by" if action == "delete" else None,
                reason, DEVICE_AUDIT_SOURCE, agent,
            ),
        )  # fmt: skip

    async def store_device_facts(
        self,
        *,
        patient_id: str,
        rows: list[dict],
        device_id: int,
        agent: str,
    ) -> dict:
        """Write prepared device fact rows (see ``device_store``). Returns counts."""
        require_patient_id(patient_id)
        counts = {"inserted": 0, "versioned": 0, "unchanged": 0, "kept_protected": 0}
        written: list[int] = []
        try:
            for row in rows:
                fid = row["fhir_id"]
                old = await self._df_one(
                    "SELECT id, version_id, verification, metadata_json FROM clinical_records "
                    "WHERE patient_id = ? AND fhir_id = ? AND deleted_at IS NULL "
                    "ORDER BY version_id DESC, id DESC LIMIT 1",
                    (patient_id, fid),
                )
                if old is not None and _digest(old["metadata_json"]) == _digest(
                    row["metadata_json"]
                ):
                    counts["unchanged"] += 1
                    continue
                if old is not None and old["verification"] in _PROTECTED:
                    counts["kept_protected"] += 1  # a person's decision wins
                    continue
                if old is not None:
                    version = (old["version_id"] or 1) + 1
                    await self.db.execute(
                        f"UPDATE clinical_records SET deleted_at = {_NOW}, deleted_by = ?, "
                        f"updated_at = {_NOW}, updated_by = ?, last_updated = {_NOW} "
                        "WHERE id = ? AND patient_id = ? AND deleted_at IS NULL",
                        (agent, agent, old["id"], patient_id),
                    )
                    await self._df_audit(
                        old["id"], "delete", {"superseded_by_version": version},
                        "device: new version of a changed measurement", agent,
                    )  # fmt: skip
                else:
                    prev = await self._df_one(
                        "SELECT MAX(version_id) AS v FROM clinical_records "
                        "WHERE patient_id = ? AND fhir_id = ?",
                        (patient_id, fid),
                    )
                    version = ((prev or {}).get("v") or 0) + 1
                cols = list(ROW_COLUMNS)
                cur = await self.db.execute(
                    f"INSERT INTO clinical_records (patient_id, {', '.join(cols)}, version_id, "
                    "source, created_by, updated_by, last_updated) "
                    f"VALUES (?, {', '.join('?' for _ in cols)}, ?, ?, ?, ?, {_NOW})",
                    (patient_id, *(row[c] for c in cols), version, DEVICE_SOURCE, agent, agent),
                )
                new_id = cur.lastrowid
                await self._df_audit(
                    new_id, "create", {"fhir_id": fid, "version_id": version, "code": row["code"]},
                    "device: measurement stored", agent,
                )  # fmt: skip
                written.append(new_id)
                counts["versioned" if old is not None else "inserted"] += 1
            provenance_id = None
            if written:
                cur = await self.db.execute(
                    "INSERT INTO provenance (fhir_id, patient_id, target_type, target_id, "
                    "target_version, activity, agent_role, agent_device_id, reason) "
                    "VALUES (?, ?, 'fact', ?, 1, 'import', 'author', ?, ?)",
                    (
                        str(uuid.uuid4()), patient_id, written[0], device_id,
                        f"device batch: {len(written)} facts written",
                    ),
                )  # fmt: skip
                provenance_id = cur.lastrowid
            await self.db.commit()
        except BaseException:
            await self.db.rollback()
            raise
        return {**counts, "provenance_id": provenance_id, "written_ids": written}

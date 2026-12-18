"""Direct-to-consumer genetics storage (#1455, #1456, migration 137).

Raw rows only: the snapshot payload arrives here already sealed
(``payload_enc``, AES-GCM). Every rule lives in ``oncofiles.dtc_genetics``.

Every helper takes a keyword-only ``patient_id`` and filters on it in SQL.
Nothing is ever deleted (#734): a result the newest snapshot no longer lists
stays live and gets a ``missing`` history row.
"""

from __future__ import annotations

import json
import uuid

from ._base import DatabaseBase
from ._tenant import require_patient_id

# genetic_predisposition_history.change
HISTORY_CHANGES = ("new", "changed", "unchanged", "missing")
# the printed fields compared between snapshots (history names only these)
COMPARED_FIELDS = ("category_path", "category", "title_printed", "status_printed", "status")

_PRED_COLUMNS = (
    "id, provider, provider_code, category_path, category, title_printed, status_printed, "
    "status, first_seen_snapshot_id, last_seen_snapshot_id, fhir_id, version, updated_at"
)
_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ','now')"


class DtcGeneticsMixin(DatabaseBase):
    async def dtc_snapshot_by_sha(self, *, patient_id: str, content_sha256: str) -> dict | None:
        async with self.db.execute(
            "SELECT id, provider, captured_at, imported_at, result_count FROM "
            "genetic_test_snapshots WHERE patient_id = ? AND content_sha256 = ?",
            (patient_id, content_sha256),
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def dtc_latest_snapshot(self, *, patient_id: str, provider: str) -> dict | None:
        async with self.db.execute(
            "SELECT id, provider, captured_at, imported_at, result_count, counts_json FROM "
            "genetic_test_snapshots WHERE patient_id = ? AND provider = ? "
            "ORDER BY captured_at DESC, id DESC LIMIT 1",
            (patient_id, provider),
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def dtc_snapshot_count(self, *, patient_id: str) -> int:
        async with self.db.execute(
            "SELECT COUNT(*) FROM genetic_test_snapshots WHERE patient_id = ?", (patient_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0] or 0) if row else 0

    async def dtc_snapshot_payload(self, *, patient_id: str, snapshot_id: int) -> dict | None:
        """The sealed payload row (for an explicit decrypt; never a model)."""
        async with self.db.execute(
            "SELECT id, row_uuid, payload_enc FROM genetic_test_snapshots "
            "WHERE patient_id = ? AND id = ?",
            (patient_id, snapshot_id),
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def dtc_live_predispositions(self, *, patient_id: str, provider: str) -> list[dict]:
        async with self.db.execute(
            f"SELECT {_PRED_COLUMNS} FROM genetic_predispositions "
            "WHERE patient_id = ? AND provider = ? AND deleted_at IS NULL ORDER BY id",
            (patient_id, provider),
        ) as cursor:
            rows = await cursor.fetchall()
        return [dict(r) for r in rows]

    async def dtc_counts(self, *, patient_id: str) -> list[dict]:
        """Live rows per (provider, category, status): counts only."""
        async with self.db.execute(
            "SELECT provider, category, status, COUNT(*) AS n FROM genetic_predispositions "
            "WHERE patient_id = ? AND deleted_at IS NULL "
            "GROUP BY provider, category, status ORDER BY provider, category, status",
            (patient_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [dict(r) for r in rows]

    async def dtc_item_rows(self, *, patient_id: str) -> list[dict]:
        """Live results with the capture dates of the snapshots that first and
        last listed them (#1458, #1459). Printed fields and codes only: the
        sealed payload is never selected."""
        async with self.db.execute(
            "SELECT p.id, p.provider, p.provider_code, p.category, p.title_printed, "
            "p.status_printed, p.status, p.version, p.last_seen_snapshot_id, "
            "fs.captured_at AS first_seen_at, ls.captured_at AS last_seen_at "
            "FROM genetic_predispositions p "
            "JOIN genetic_test_snapshots fs ON fs.id = p.first_seen_snapshot_id "
            "AND fs.patient_id = p.patient_id "
            "JOIN genetic_test_snapshots ls ON ls.id = p.last_seen_snapshot_id "
            "AND ls.patient_id = p.patient_id "
            "WHERE p.patient_id = ? AND p.deleted_at IS NULL ORDER BY p.id",
            (patient_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [dict(r) for r in rows]

    async def dtc_provider_snapshot_count(self, *, patient_id: str, provider: str) -> int:
        async with self.db.execute(
            "SELECT COUNT(*) FROM genetic_test_snapshots WHERE patient_id = ? AND provider = ?",
            (patient_id, provider),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0] or 0) if row else 0

    async def dtc_snapshot_changes(self, *, patient_id: str, snapshot_id: int) -> dict[int, str]:
        """predisposition id → history change of one snapshot (codes only)."""
        async with self.db.execute(
            "SELECT predisposition_id, change FROM genetic_predisposition_history "
            "WHERE patient_id = ? AND snapshot_id = ?",
            (patient_id, snapshot_id),
        ) as cursor:
            rows = await cursor.fetchall()
        return {int(r["predisposition_id"]): str(r["change"]) for r in rows}

    async def store_dtc_snapshot(
        self,
        *,
        patient_id: str,
        provider: str,
        captured_at: str,
        imported_at: str,
        content_sha256: str,
        row_uuid: str,
        payload_enc: bytes,
        results: list[dict],
        created_by_hash: str | None,
    ) -> dict:
        """One snapshot + the per-result diff in ONE transaction.

        ``results`` = dicts with ``provider_code`` and every ``COMPARED_FIELDS``
        key. Returns ``{"snapshot_id", "new", "changed", "unchanged",
        "missing"}``. A failure rolls everything back (nothing half stored).
        """
        pid = require_patient_id(patient_id)
        live = {
            r["provider_code"]: r
            for r in await self.dtc_live_predispositions(patient_id=pid, provider=provider)
        }
        counts = {c: 0 for c in HISTORY_CHANGES}
        try:
            cursor = await self.db.execute(
                "INSERT INTO genetic_test_snapshots (patient_id, provider, captured_at, "
                "imported_at, content_sha256, result_count, row_uuid, payload_enc, counts_json, "
                "created_by_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)",
                (pid, provider, captured_at, imported_at, content_sha256, len(results), row_uuid,
                 payload_enc, created_by_hash),
            )  # fmt: skip
            snapshot_id = int(cursor.lastrowid)
            seen: set[str] = set()
            for item in results:
                code = item["provider_code"]
                seen.add(code)
                old = live.get(code)
                if old is None:
                    cursor = await self.db.execute(
                        "INSERT INTO genetic_predispositions (patient_id, provider, "
                        "provider_code, category_path, category, title_printed, status_printed, "
                        "status, first_seen_snapshot_id, last_seen_snapshot_id, fhir_id, version) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                        (pid, provider, code, item["category_path"], item["category"],
                         item["title_printed"], item["status_printed"], item["status"],
                         snapshot_id, snapshot_id, str(uuid.uuid4())),
                    )  # fmt: skip
                    await self._dtc_history(pid, snapshot_id, int(cursor.lastrowid), "new", None)
                    counts["new"] += 1
                    continue
                changed = [f for f in COMPARED_FIELDS if old.get(f) != item[f]]
                if changed:
                    await self.db.execute(
                        "UPDATE genetic_predispositions SET category_path = ?, category = ?, "
                        "title_printed = ?, status_printed = ?, status = ?, "
                        f"last_seen_snapshot_id = ?, version = version + 1, updated_at = {_NOW} "
                        "WHERE id = ? AND patient_id = ?",
                        (item["category_path"], item["category"], item["title_printed"],
                         item["status_printed"], item["status"], snapshot_id, old["id"], pid),
                    )  # fmt: skip
                    await self._dtc_history(pid, snapshot_id, old["id"], "changed", changed)
                    counts["changed"] += 1
                else:
                    await self.db.execute(
                        "UPDATE genetic_predispositions SET last_seen_snapshot_id = ? "
                        "WHERE id = ? AND patient_id = ?",
                        (snapshot_id, old["id"], pid),
                    )
                    await self._dtc_history(pid, snapshot_id, old["id"], "unchanged", None)
                    counts["unchanged"] += 1
            for code, old in live.items():
                if code not in seen:
                    await self._dtc_history(pid, snapshot_id, old["id"], "missing", None)
                    counts["missing"] += 1
            await self.db.execute(
                "UPDATE genetic_test_snapshots SET counts_json = ? WHERE id = ? AND patient_id = ?",
                (json.dumps(counts, sort_keys=True), snapshot_id, pid),
            )
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return {"snapshot_id": snapshot_id, **counts}

    async def _dtc_history(
        self,
        pid: str,
        snapshot_id: int,
        predisposition_id: int,
        change: str,
        fields: list[str] | None,
    ) -> None:
        await self.db.execute(
            "INSERT INTO genetic_predisposition_history (patient_id, snapshot_id, "
            "predisposition_id, change, changed_fields_json) VALUES (?, ?, ?, ?, ?)",
            (pid, snapshot_id, predisposition_id, change,
             json.dumps(fields) if fields else None),
        )  # fmt: skip

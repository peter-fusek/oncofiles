"""Care workspace storage (#1496, migrations 138-139): one table per area,
the same helpers for every area.

Only already validated rows move here (``oncofiles.care_workspace`` validates,
``tools/care_workspace.py`` resolves the patient through the ACL gate). Every
helper takes a keyword-only ``patient_id`` and filters on it in SQL; an item of
another patient is simply not found. Table and column names come only from
``care_workspace.AREA_COLUMNS`` (never from the caller). Nothing is ever
deleted (#734): an item is archived. Every write leaves one ``care_events``
row (area, action, actor label, verified agent, the item's version, the NAMES
of the changed fields) in the same transaction.
"""

from __future__ import annotations

import json
from typing import Any

from oncofiles.care_workspace import AREA_COLUMNS, AREA_ORDER, AREA_STATUS, AREAS

from ._base import DatabaseBase
from ._tenant import require_patient_id

_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"


def _table(area: str) -> tuple[str, tuple[str, ...]]:
    if area not in AREAS:
        raise ValueError("unknown care workspace area")
    return area, AREA_COLUMNS[area]  # the area code IS its table name


def _select(area: str) -> str:
    table, columns = _table(area)
    return (
        f"SELECT id, patient_id, {', '.join(columns)}, version, created_at, updated_at, "
        f"updated_by, updated_via FROM {table}"
    )


def _check(area: str, values: dict) -> None:
    if set(values) - set(_table(area)[1]):  # never an identifier from the caller in SQL
        raise ValueError("unknown care workspace column")


def _dump(values: dict) -> dict:
    out = dict(values)
    for key, value in out.items():
        if key.endswith("_json") and isinstance(value, dict | list):
            out[key] = json.dumps(value, sort_keys=True)
    return out


# A content change of a rule always clears its confirmation (see
# care_workspace.finish_rule); the event names the content field, which says it.
_UNLOGGED = frozenset({"confirmed_at", "confirmed_by"})


class CareWorkspaceMixin(DatabaseBase):
    # ── reads ───────────────────────────────────────────────────────────

    async def care_rows(
        self, *, area: str, patient_id: str, statuses: tuple[str, ...] | None = None,
        limit: int = 500,
    ) -> list[dict]:  # fmt: skip
        sql = f"{_select(area)} WHERE patient_id = ?"
        params: list[Any] = [patient_id]
        if statuses:
            sql += f" AND {AREA_STATUS[area]} IN ({','.join('?' * len(statuses))})"
            params += list(statuses)
        sql += f" ORDER BY {AREA_ORDER[area]} LIMIT ?"
        params.append(int(limit))
        async with self.db.execute(sql, params) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def care_by_external(
        self, *, area: str, patient_id: str, external_id: str
    ) -> dict | None:
        async with self.db.execute(
            f"{_select(area)} WHERE patient_id = ? AND external_id = ?", (patient_id, external_id)
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def care_by_id(self, *, area: str, patient_id: str, item_id: int) -> dict | None:
        async with self.db.execute(
            f"{_select(area)} WHERE patient_id = ? AND id = ?", (patient_id, int(item_id))
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def care_external_ids(self, *, area: str, patient_id: str) -> set[str]:
        table, _ = _table(area)
        async with self.db.execute(
            f"SELECT external_id FROM {table} WHERE patient_id = ?", (patient_id,)
        ) as cur:
            return {r["external_id"] for r in await cur.fetchall()}

    async def care_ids_by_external(
        self, *, area: str, patient_id: str, external_ids: list[str]
    ) -> dict[str, int]:
        """external id -> row id of this patient's items of ``area``."""
        table, _ = _table(area)
        out: dict[str, int] = {}
        wanted = sorted(set(external_ids))
        for start in range(0, len(wanted), 500):
            chunk = wanted[start : start + 500]
            async with self.db.execute(
                f"SELECT id, external_id FROM {table} WHERE patient_id = ? "
                f"AND external_id IN ({','.join('?' * len(chunk))})",
                (patient_id, *chunk),
            ) as cur:
                out.update({r["external_id"]: r["id"] for r in await cur.fetchall()})
        return out

    async def care_events(self, *, patient_id: str, area: str, item_id: int) -> list[dict]:
        async with self.db.execute(
            "SELECT id, area, item_id, action, actor, actor_hash, version, fields_json, "
            "created_at FROM care_events WHERE patient_id = ? AND area = ? AND item_id = ? "
            "ORDER BY id",
            (patient_id, area, int(item_id)),
        ) as cur:
            rows = [dict(r) for r in await cur.fetchall()]
        for r in rows:
            r["fields"] = json.loads(r.pop("fields_json") or "[]")
        return rows

    # ── writes ──────────────────────────────────────────────────────────

    async def _care_event(
        self, *, patient_id: str, area: str, item_id: int, action: str, actor: str,
        actor_hash: str, version: int | None, fields: list[str] | tuple = (),
    ) -> None:  # fmt: skip
        _table(area)
        await self.db.execute(
            "INSERT INTO care_events (patient_id, area, item_id, action, actor, actor_hash, "
            "version, fields_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (patient_id, area, item_id, action, actor, actor_hash, version,
             json.dumps(sorted(fields))),
        )  # fmt: skip

    async def _care_insert(
        self, *, area: str, patient_id: str, values: dict, actor: str, actor_hash: str
    ) -> int:
        require_patient_id(patient_id)
        table, _ = _table(area)
        _check(area, values)
        row = _dump(values)
        cols = list(row)
        cur = await self.db.execute(
            f"INSERT INTO {table} (patient_id, {', '.join(cols)}, updated_by, updated_via) "
            f"VALUES (?, {', '.join('?' * len(cols))}, ?, ?)",
            (patient_id, *row.values(), actor_hash, actor),
        )
        item_id = cur.lastrowid
        await self._care_event(
            patient_id=patient_id, area=area, item_id=item_id, action="created", actor=actor,
            actor_hash=actor_hash, version=1, fields=[c for c, v in row.items() if v is not None],
        )  # fmt: skip
        return item_id

    async def care_insert(
        self, *, area: str, patient_id: str, values: dict, actor: str, actor_hash: str
    ) -> int:
        try:
            item_id = await self._care_insert(
                area=area, patient_id=patient_id, values=values, actor=actor,
                actor_hash=actor_hash,
            )  # fmt: skip
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return item_id

    async def care_update(
        self, *, area: str, patient_id: str, item_id: int, expected_version: int, values: dict,
        actor: str, actor_hash: str, action: str = "updated",
    ) -> int | None:  # fmt: skip
        """Apply ``values`` when the stored version is ``expected_version``.
        Returns the new version, or None on a mismatch (nothing written)."""
        require_patient_id(patient_id)
        table, _ = _table(area)
        _check(area, values)
        row = _dump(values)
        sets = [f"{c} = ?" for c in row]
        sets += ["version = version + 1", f"updated_at = {_NOW}", "updated_by = ?",
                 "updated_via = ?"]  # fmt: skip
        params: list[Any] = [*row.values(), actor_hash, actor, patient_id, int(item_id),
                             int(expected_version)]  # fmt: skip
        try:
            cur = await self.db.execute(
                f"UPDATE {table} SET {', '.join(sets)} "
                "WHERE patient_id = ? AND id = ? AND version = ?",
                params,
            )
            if cur.rowcount != 1:
                await self.db.rollback()
                return None
            new_version = int(expected_version) + 1
            await self._care_event(
                patient_id=patient_id, area=area, item_id=int(item_id), action=action,
                actor=actor, actor_hash=actor_hash, version=new_version,
                fields=[c for c in row if c not in _UNLOGGED],
            )  # fmt: skip
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return new_version

    async def care_confirm_rule(
        self, *, patient_id: str, item_id: int, expected_version: int, actor_hash: str
    ) -> bool:
        """A person confirms a proposed agent rule (dashboard only): sets
        ``confirmed_at`` / ``confirmed_by`` when the rule is active, still
        proposed and at ``expected_version``. The version does not change (the
        rule's text did not). False = nothing written."""
        require_patient_id(patient_id)
        try:
            cur = await self.db.execute(
                f"UPDATE agent_rules SET confirmed_at = {_NOW}, confirmed_by = ? "
                "WHERE patient_id = ? AND id = ? AND version = ? AND status = 'active' "
                "AND confirmed_at IS NULL",
                (actor_hash, patient_id, int(item_id), int(expected_version)),
            )
            if cur.rowcount != 1:
                await self.db.rollback()
                return False
            await self._care_event(
                patient_id=patient_id, area="agent_rules", item_id=int(item_id),
                action="updated", actor="dashboard", actor_hash=actor_hash,
                version=int(expected_version), fields=["confirmed_at"],
            )  # fmt: skip
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return True

    async def care_import(
        self, *, area: str, patient_id: str, items: list[dict], actor: str, actor_hash: str
    ) -> list[int]:
        """Insert every item in ONE transaction; any failure rolls all back."""
        ids: list[int] = []
        try:
            for values in items:
                ids.append(await self._care_insert(
                    area=area, patient_id=patient_id, values=values, actor=actor,
                    actor_hash=actor_hash,
                ))  # fmt: skip
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return ids

    async def care_fact_labels(self, *, patient_id: str, fact_ids: list[str]) -> dict[str, dict]:
        """fact id -> its verification, extracted_by and updated_by (live facts of
        THIS patient with a stored stable id), for the verification label of a
        reference (#1496 doctor questions)."""
        wanted = sorted(set(fact_ids))
        out: dict[str, dict] = {}
        for start in range(0, len(wanted), 500):
            chunk = wanted[start : start + 500]
            async with self.db.execute(
                "SELECT fhir_id, verification, extracted_by, updated_by FROM clinical_records "
                f"WHERE patient_id = ? AND deleted_at IS NULL AND fhir_id IN "
                f"({','.join('?' * len(chunk))})",
                (patient_id, *chunk),
            ) as cur:
                for r in await cur.fetchall():
                    out[r["fhir_id"]] = dict(r)
        return out

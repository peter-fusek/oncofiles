"""Care workspace storage (#1496, migration 138): agent rules for now.

Only already validated rows move here (``oncofiles.care_workspace`` validates,
``tools/care_workspace.py`` resolves the patient through the ACL gate). Every
helper takes a keyword-only ``patient_id`` and filters on it in SQL; an item of
another patient is simply not found. Nothing is ever deleted (#734): an item is
archived. Every write leaves one ``care_events`` row (area, action, actor
label, verified agent, the item's version, the NAMES of the changed fields) in
the same transaction.
"""

from __future__ import annotations

import json
from typing import Any

from oncofiles.care_workspace import AREAS, RULE_COLUMNS

from ._base import DatabaseBase
from ._tenant import require_patient_id

_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
_RULE_SELECT = (
    "SELECT id, patient_id, "
    + ", ".join(RULE_COLUMNS)
    + ", version, created_at, updated_at, updated_by, updated_via FROM agent_rules"
)


def _check(values: dict) -> None:
    if set(values) - set(RULE_COLUMNS):  # never an identifier from the caller in SQL
        raise ValueError("unknown agent rule column")


class CareWorkspaceMixin(DatabaseBase):
    # ── reads ───────────────────────────────────────────────────────────

    async def agent_rules_rows(
        self, *, patient_id: str, include_archived: bool = False, limit: int = 500
    ) -> list[dict]:
        sql = f"{_RULE_SELECT} WHERE patient_id = ?"
        if not include_archived:
            sql += " AND status = 'active'"
        sql += " ORDER BY COALESCE(section, ''), COALESCE(sort_order, 0), id LIMIT ?"
        async with self.db.execute(sql, (patient_id, int(limit))) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def agent_rule_by_external(self, *, patient_id: str, external_id: str) -> dict | None:
        async with self.db.execute(
            f"{_RULE_SELECT} WHERE patient_id = ? AND external_id = ?", (patient_id, external_id)
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def agent_rule_external_ids(self, *, patient_id: str) -> set[str]:
        async with self.db.execute(
            "SELECT external_id FROM agent_rules WHERE patient_id = ?", (patient_id,)
        ) as cur:
            return {r["external_id"] for r in await cur.fetchall()}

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
        if area not in AREAS:
            raise ValueError("unknown care workspace area")
        await self.db.execute(
            "INSERT INTO care_events (patient_id, area, item_id, action, actor, actor_hash, "
            "version, fields_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (patient_id, area, item_id, action, actor, actor_hash, version,
             json.dumps(sorted(fields))),
        )  # fmt: skip

    async def _insert_agent_rule(
        self, *, patient_id: str, values: dict, actor: str, actor_hash: str
    ) -> int:
        require_patient_id(patient_id)
        _check(values)
        cols = list(values)
        cur = await self.db.execute(
            f"INSERT INTO agent_rules (patient_id, {', '.join(cols)}, updated_by, updated_via) "
            f"VALUES (?, {', '.join('?' * len(cols))}, ?, ?)",
            (patient_id, *values.values(), actor_hash, actor),
        )
        rule_id = cur.lastrowid
        await self._care_event(
            patient_id=patient_id, area="agent_rules", item_id=rule_id, action="created",
            actor=actor, actor_hash=actor_hash, version=1,
            fields=[c for c, v in values.items() if v is not None],
        )  # fmt: skip
        return rule_id

    async def insert_agent_rule(
        self, *, patient_id: str, values: dict, actor: str, actor_hash: str
    ) -> int:
        try:
            rule_id = await self._insert_agent_rule(
                patient_id=patient_id, values=values, actor=actor, actor_hash=actor_hash
            )
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return rule_id

    async def update_agent_rule(
        self, *, patient_id: str, rule_id: int, expected_version: int, values: dict,
        actor: str, actor_hash: str, action: str = "updated",
    ) -> int | None:  # fmt: skip
        """Apply ``values`` when the stored version is ``expected_version``.
        Returns the new version, or None on a mismatch (nothing written)."""
        require_patient_id(patient_id)
        _check(values)
        sets = [f"{c} = ?" for c in values]
        sets += ["version = version + 1", f"updated_at = {_NOW}", "updated_by = ?",
                 "updated_via = ?"]  # fmt: skip
        params: list[Any] = [*values.values(), actor_hash, actor, patient_id, int(rule_id),
                             int(expected_version)]  # fmt: skip
        try:
            cur = await self.db.execute(
                f"UPDATE agent_rules SET {', '.join(sets)} "
                "WHERE patient_id = ? AND id = ? AND version = ?",
                params,
            )
            if cur.rowcount != 1:
                await self.db.rollback()
                return None
            new_version = int(expected_version) + 1
            await self._care_event(
                patient_id=patient_id, area="agent_rules", item_id=int(rule_id), action=action,
                actor=actor, actor_hash=actor_hash, version=new_version, fields=list(values),
            )  # fmt: skip
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return new_version

    async def import_agent_rules(
        self, *, patient_id: str, rules: list[dict], actor: str, actor_hash: str
    ) -> list[int]:
        """Insert every rule in ONE transaction; any failure rolls all back."""
        ids: list[int] = []
        try:
            for values in rules:
                ids.append(await self._insert_agent_rule(
                    patient_id=patient_id, values=values, actor=actor, actor_hash=actor_hash
                ))  # fmt: skip
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return ids

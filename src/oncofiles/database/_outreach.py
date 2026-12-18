"""Outreach CRM storage (#1175, migration 121).

Only sealed, already validated rows move here (``oncofiles.outreach`` validates,
``tools/outreach.py`` resolves the patient through the ACL gate). Every helper
takes a keyword-only ``patient_id`` and filters on it in SQL; a lead, message
or event of another patient is simply not found. Nothing is ever deleted
(#734): a lead is closed by its stage, messages and events are append-only.
Every write leaves one ``outreach_events`` row (action, actor label, keyed
caller hash, the lead's version, the NAMES of the changed fields) in the same
transaction.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from oncofiles.outreach import LEAD_COLUMNS, MESSAGE_COLUMNS

from ._base import DatabaseBase
from ._tenant import require_patient_id

_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
_LEAD_SELECT = (
    "SELECT id, patient_id, "
    + ", ".join(LEAD_COLUMNS)
    + ", version, created_at, updated_at, updated_via, updated_by FROM outreach_leads"
)
_MESSAGE_SELECT = (
    "SELECT id, lead_id, "
    + ", ".join(MESSAGE_COLUMNS)
    + ", created_at, created_via, created_by FROM outreach_messages"
)


def _dump(values: dict) -> dict:
    out = dict(values)
    if isinstance(out.get("record_refs_json"), dict):
        out["record_refs_json"] = json.dumps(out["record_refs_json"], sort_keys=True)
    return out


def _check_columns(values: dict, allowed: tuple[str, ...]) -> None:
    bad = set(values) - set(allowed) - {"stage_at"}
    if bad:  # never an identifier from the caller in SQL
        raise ValueError("unknown outreach column")


class OutreachMixin(DatabaseBase):
    # ── reads ───────────────────────────────────────────────────────────

    async def outreach_leads(
        self,
        *,
        patient_id: str,
        stage: str | None = None,
        since: str | None = None,
        open_only: bool = False,
        due_until: str | None = None,
        limit: int = 500,
    ) -> list[dict]:
        sql = f"{_LEAD_SELECT} WHERE patient_id = ?"
        params: list[Any] = [patient_id]
        if stage:
            sql += " AND stage = ?"
            params.append(stage)
        if since:
            sql += " AND updated_at >= ?"
            params.append(since)
        if open_only:
            sql += " AND stage != 'closed'"
        if due_until:
            sql += " AND next_step_date IS NOT NULL AND next_step_date <= ?"
            params.append(due_until)
            sql += " ORDER BY next_step_date, id"
        else:
            sql += " ORDER BY id"
        sql += " LIMIT ?"
        params.append(int(limit))
        async with self.db.execute(sql, params) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def outreach_lead(self, *, patient_id: str, lead_id: int) -> dict | None:
        async with self.db.execute(
            f"{_LEAD_SELECT} WHERE patient_id = ? AND id = ?", (patient_id, int(lead_id))
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def outreach_lead_by_external(self, *, patient_id: str, external_id: str) -> dict | None:
        async with self.db.execute(
            f"{_LEAD_SELECT} WHERE patient_id = ? AND external_id = ?", (patient_id, external_id)
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def outreach_messages(self, *, patient_id: str, lead_id: int) -> list[dict]:
        async with self.db.execute(
            f"{_MESSAGE_SELECT} WHERE patient_id = ? AND lead_id = ? ORDER BY message_date, id",
            (patient_id, int(lead_id)),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def outreach_message(self, *, patient_id: str, message_id: int) -> dict | None:
        async with self.db.execute(
            f"{_MESSAGE_SELECT} WHERE patient_id = ? AND id = ?", (patient_id, int(message_id))
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def outreach_message_existing(
        self, *, patient_id: str, gmail_message_id: str | None, external_id: str | None
    ) -> dict | None:
        """The stored message with this Gmail message id, else this external id."""
        for column, value in (("gmail_message_id", gmail_message_id), ("external_id", external_id)):
            if not value:
                continue
            async with self.db.execute(
                f"{_MESSAGE_SELECT} WHERE patient_id = ? AND {column} = ?", (patient_id, value)
            ) as cur:
                row = await cur.fetchone()
            if row:
                return dict(row)
        return None

    async def outreach_messages_by_lead(self, *, patient_id: str) -> dict[int, list[dict]]:
        """lead id -> every message of that lead, oldest first (by date, then id)."""
        async with self.db.execute(
            f"{_MESSAGE_SELECT} WHERE patient_id = ? ORDER BY lead_id, message_date, id",
            (patient_id,),
        ) as cur:
            rows = [dict(r) for r in await cur.fetchall()]
        out: dict[int, list[dict]] = {}
        for r in rows:
            out.setdefault(r["lead_id"], []).append(r)
        return out

    async def outreach_events(self, *, patient_id: str, lead_id: int) -> list[dict]:
        async with self.db.execute(
            "SELECT id, lead_id, message_id, action, actor, actor_hash, version, fields_json, "
            "created_at "
            "FROM outreach_events WHERE patient_id = ? AND lead_id = ? ORDER BY id",
            (patient_id, int(lead_id)),
        ) as cur:
            rows = [dict(r) for r in await cur.fetchall()]
        for r in rows:
            r["fields"] = json.loads(r.pop("fields_json") or "[]")
        return rows

    async def outreach_stage_counts(self, *, patient_id: str) -> dict[str, int]:
        async with self.db.execute(
            "SELECT stage, COUNT(*) AS n FROM outreach_leads WHERE patient_id = ? GROUP BY stage",
            (patient_id,),
        ) as cur:
            return {r["stage"]: r["n"] for r in await cur.fetchall()}

    async def outreach_owned_document_ids(self, *, patient_id: str, ids: list[int]) -> set[int]:
        """Which of ``ids`` are live documents of this patient."""
        if not ids:
            return set()
        marks = ",".join("?" * len(ids))
        async with self.db.execute(
            f"SELECT id FROM documents WHERE patient_id = ? AND deleted_at IS NULL "
            f"AND id IN ({marks})",
            (patient_id, *ids),
        ) as cur:
            return {r["id"] for r in await cur.fetchall()}

    # ── writes ──────────────────────────────────────────────────────────

    async def _outreach_event(
        self,
        *,
        patient_id: str,
        lead_id: int,
        action: str,
        actor: str,
        actor_hash: str,
        version: int | None,
        fields: list[str] | tuple = (),
        message_id: int | None = None,
    ) -> None:
        await self.db.execute(
            "INSERT INTO outreach_events (patient_id, lead_id, message_id, action, actor, "
            "actor_hash, version, fields_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (patient_id, lead_id, message_id, action, actor, actor_hash, version,
             json.dumps(sorted(fields))),
        )  # fmt: skip

    async def _outreach_insert_lead(
        self, *, patient_id: str, values: dict, actor: str, actor_hash: str
    ) -> int:
        require_patient_id(patient_id)
        _check_columns(values, LEAD_COLUMNS)
        row = _dump(values)
        row["stage_at"] = row.get("stage_at") or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        cols = list(row)
        cur = await self.db.execute(
            f"INSERT INTO outreach_leads (patient_id, {', '.join(cols)}, updated_by, updated_via) "
            f"VALUES (?, {', '.join('?' * len(cols))}, ?, ?)",
            (patient_id, *row.values(), actor_hash, actor),
        )
        lead_id = cur.lastrowid
        await self._outreach_event(
            patient_id=patient_id, lead_id=lead_id, action="lead_created", actor=actor,
            actor_hash=actor_hash, version=1, fields=[c for c, v in row.items() if v is not None],
        )  # fmt: skip
        return lead_id

    async def outreach_insert_lead(
        self, *, patient_id: str, values: dict, actor: str, actor_hash: str
    ) -> int:
        try:
            lead_id = await self._outreach_insert_lead(
                patient_id=patient_id, values=values, actor=actor, actor_hash=actor_hash
            )
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return lead_id

    async def outreach_update_lead(
        self,
        *,
        patient_id: str,
        lead_id: int,
        expected_version: int,
        values: dict,
        actor: str,
        actor_hash: str,
        action: str = "lead_updated",
    ) -> int | None:
        """Apply ``values`` when the stored version is ``expected_version``.

        Returns the new version, or None on a version mismatch (nothing written).
        A stage change also sets ``stage_at``.
        """
        require_patient_id(patient_id)
        _check_columns(values, LEAD_COLUMNS)
        row = _dump(values)
        sets = [f"{c} = ?" for c in row]
        if "stage" in row and "stage_at" not in row:
            sets.append(f"stage_at = CASE WHEN stage = ? THEN stage_at ELSE {_NOW} END")
        params: list[Any] = list(row.values())
        if "stage" in row and "stage_at" not in row:
            params.append(row["stage"])
        sets += ["version = version + 1", f"updated_at = {_NOW}", "updated_by = ?",
                 "updated_via = ?"]  # fmt: skip
        params += [actor_hash, actor, patient_id, int(lead_id), int(expected_version)]
        try:
            cur = await self.db.execute(
                f"UPDATE outreach_leads SET {', '.join(sets)} "
                "WHERE patient_id = ? AND id = ? AND version = ?",
                params,
            )
            if cur.rowcount != 1:
                await self.db.rollback()
                return None
            new_version = int(expected_version) + 1
            await self._outreach_event(
                patient_id=patient_id, lead_id=int(lead_id), action=action, actor=actor,
                actor_hash=actor_hash, version=new_version, fields=list(row),
            )  # fmt: skip
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return new_version

    async def _outreach_insert_message(
        self, *, patient_id: str, lead_id: int, values: dict, actor: str, actor_hash: str
    ) -> int:
        require_patient_id(patient_id)
        _check_columns(values, MESSAGE_COLUMNS)
        async with self.db.execute(
            "SELECT version FROM outreach_leads WHERE patient_id = ? AND id = ?",
            (patient_id, int(lead_id)),
        ) as c:
            lead = await c.fetchone()
        if lead is None:
            raise ValueError("lead of another patient or unknown")
        cols = list(values)
        cur = await self.db.execute(
            f"INSERT INTO outreach_messages (patient_id, lead_id, {', '.join(cols)}, created_by, "
            f"created_via) VALUES (?, ?, {', '.join('?' * len(cols))}, ?, ?)",
            (patient_id, int(lead_id), *values.values(), actor_hash, actor),
        )
        message_id = cur.lastrowid
        await self._outreach_event(
            patient_id=patient_id, lead_id=int(lead_id), action="message_added", actor=actor,
            actor_hash=actor_hash, version=lead["version"], message_id=message_id,
            fields=[c for c, v in values.items() if v is not None],
        )  # fmt: skip
        return message_id

    async def outreach_insert_message(
        self, *, patient_id: str, lead_id: int, values: dict, actor: str, actor_hash: str
    ) -> int:
        try:
            message_id = await self._outreach_insert_message(
                patient_id=patient_id, lead_id=lead_id, values=values, actor=actor,
                actor_hash=actor_hash,
            )  # fmt: skip
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return message_id

    async def outreach_import_rows(
        self,
        *,
        patient_id: str,
        leads: list[dict],
        messages: list[tuple[str, dict]],
        actor: str,
        actor_hash: str,
    ) -> tuple[dict[str, int], list[int]]:
        """Insert new leads and messages in ONE transaction.

        ``messages`` are ``(lead external id, values)``; a lead external id
        resolves to a lead inserted here or already stored. Returns
        (external id -> lead id of the inserted leads, inserted message ids).
        Any failure rolls the whole import back.
        """
        inserted: dict[str, int] = {}
        message_ids: list[int] = []
        try:
            for values in leads:
                inserted[values["external_id"]] = await self._outreach_insert_lead(
                    patient_id=patient_id, values=values, actor=actor, actor_hash=actor_hash
                )
            for lead_ext, values in messages:
                lead_id = inserted.get(lead_ext)
                if lead_id is None:
                    stored = await self.outreach_lead_by_external(
                        patient_id=patient_id, external_id=lead_ext
                    )
                    if stored is None:
                        raise ValueError("message for an unknown lead")
                    lead_id = stored["id"]
                message_ids.append(
                    await self._outreach_insert_message(
                        patient_id=patient_id,
                        lead_id=lead_id,
                        values=values,
                        actor=actor,
                        actor_hash=actor_hash,
                    )  # fmt: skip
                )
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return inserted, message_ids

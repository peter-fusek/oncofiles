"""Chat statements (#1558, epic #1552): the storage half of ``chat_store``.

``chat_store`` validates, seals and decides; this mixin only moves rows. Every
helper takes a keyword-only ``patient_id``, filters on it in SQL (a foreign id
is simply not found) and, when it writes, calls ``require_patient_id`` first.

No helper commits: ``chat_store`` runs one call's writes in ONE transaction on
the single DB connection and commits (or rolls back) itself. Nothing is ever
hard-deleted (#734): a derived fact is soft-deleted with an audit row, a
statement is retracted by status.
"""

from __future__ import annotations

import json
import uuid

from oncofiles.database._tenant import require_patient_id

_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
CHAT_FACT_SOURCE = "chat-statement"  # clinical_records.source of a derived fact
CHAT_AUDIT_SOURCE = "chat-store"

# chat_statements columns chat_store fills on insert (everything else defaults)
STATEMENT_COLUMNS = (
    "row_uuid", "statement_uuid", "grant_key_hash", "external_id", "split_of", "unit_source",
    "composite_key", "composite_components", "payload_hash",
    "content_hash", "kind", "code", "value_num", "value_text", "value_comparator",
    "unit_canonical", "effective_date", "date_precision", "date_source", "text_enc",
    "client_kind", "created_by", "status", "duplicate_of_id", "confirmation_state",
    "document_relation", "document_record_id", "seen_count", "last_said_at", "version",
    "created_at",
)  # fmt: skip
# columns chat_store may change on an existing statement
UPDATABLE_COLUMNS = frozenset(
    {
        "status", "retract_reason", "retracted_at", "confirmation_state", "confirmed_at",
        "confirmed_channel", "correction_json", "document_relation", "document_record_id",
    }
)  # fmt: skip
# clinical_records columns of a derived fact
FACT_COLUMNS = (
    "record_type", "code", "occurred_at", "value_num", "value_text", "value_comparator",
    "unit", "value_canonical", "unit_canonical", "effective_start", "effective_end",
    "effective_precision", "result_status", "extracted_by", "verification",
    "metadata_json", "fhir_id",
)  # fmt: skip


# ``confirmations`` of a shared composite = active statements of ANY record with
# its key and components that a person confirmed. Without a WHERE it recounts
# every row (after an erasure, #1618).
RECOUNT_CONFIRMATIONS_SQL = (
    "UPDATE fact_code_composites SET confirmations = ("
    "SELECT COUNT(*) FROM chat_statements s "
    "WHERE s.composite_key = fact_code_composites.name_key "
    "AND s.composite_components = fact_code_composites.components_json "
    "AND s.composite_confirmed_at IS NOT NULL AND s.status = 'active' "
    "AND s.deleted_at IS NULL)"
)


class ChatStatementsMixin:
    """Row moves of ``chat_statements`` and of the facts derived from them."""

    async def _cs_one(self, sql: str, params: tuple) -> dict | None:
        async with self.db.execute(sql, params) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def _cs_all(self, sql: str, params: tuple) -> list[dict]:
        async with self.db.execute(sql, params) as cur:
            return [dict(r) for r in await cur.fetchall()]

    # ── learned composite confirmations (#1582) ──────────────────────

    async def set_composite_confirmation(
        self, *, patient_id: str, statement_id: int, confirmed: bool
    ) -> int | None:
        """A person confirmed (``confirmed``) or took back (not ``confirmed``)
        the fact derived from one statement of ``patient_id`` that a learned
        composite split. Marks the statement (``composite_confirmed_at``) and
        recomputes the shared row's ``confirmations`` = active statements of
        ANY record with this key and these components and a confirmation (one
        per statement = one per fact, so a repeat never counts twice and a
        take-back only removes its own). Returns the new count, or None when
        nothing changed (no such statement, no composite, already in that
        state). No commit: part of the caller's transaction. The channel rule
        (a person only) is the caller's."""
        require_patient_id(patient_id)
        stmt = await self._cs_one(
            "SELECT composite_key, composite_components, composite_confirmed_at "
            "FROM chat_statements WHERE id = ? AND patient_id = ? AND status = 'active' "
            "AND deleted_at IS NULL",
            (statement_id, patient_id),
        )
        if stmt is None or not stmt["composite_key"] or not stmt["composite_components"]:
            return None
        if bool(stmt["composite_confirmed_at"]) == bool(confirmed):
            return None
        await self.db.execute(
            f"UPDATE chat_statements SET composite_confirmed_at = "
            f"{_NOW if confirmed else 'NULL'} WHERE id = ? AND patient_id = ?",
            (statement_id, patient_id),
        )
        await self.db.execute(
            f"{RECOUNT_CONFIRMATIONS_SQL} WHERE name_key = ?",
            (stmt["composite_key"],),
        )
        row = await self._cs_one(
            "SELECT confirmations FROM fact_code_composites WHERE name_key = ?",
            (stmt["composite_key"],),
        )
        return int(row["confirmations"]) if row else 0

    # ── reads ─────────────────────────────────────────────────────────

    async def chat_patient_active(self, *, patient_id: str) -> bool:
        row = await self._cs_one(
            "SELECT is_active FROM patients WHERE patient_id = ?", (patient_id,)
        )
        return bool(row and row["is_active"])

    async def chat_statement_by_uuid(self, *, patient_id: str, statement_uuid: str) -> dict | None:
        return await self._cs_one(
            "SELECT * FROM chat_statements WHERE patient_id = ? AND statement_uuid = ? "
            "AND deleted_at IS NULL",
            (patient_id, statement_uuid),
        )

    async def chat_statement_by_id(self, *, patient_id: str, statement_id: int) -> dict | None:
        return await self._cs_one(
            "SELECT * FROM chat_statements WHERE patient_id = ? AND id = ? AND deleted_at IS NULL",
            (patient_id, statement_id),
        )

    async def chat_statement_by_external(
        self, *, patient_id: str, grant_key_hash: str, external_id: str
    ) -> dict | None:
        return await self._cs_one(
            "SELECT * FROM chat_statements WHERE patient_id = ? AND grant_key_hash = ? "
            "AND external_id = ? AND deleted_at IS NULL",
            (patient_id, grant_key_hash, external_id),
        )

    async def chat_statements_split_of(
        self, *, patient_id: str, grant_key_hash: str, split_of: str
    ) -> list[dict]:
        """The parts this grant saved from one reading (``split_of`` = the
        caller's external_id of the reading, #1582), oldest first."""
        return await self._cs_all(
            "SELECT * FROM chat_statements WHERE patient_id = ? AND grant_key_hash = ? "
            "AND split_of = ? AND deleted_at IS NULL ORDER BY id",
            (patient_id, grant_key_hash, split_of),
        )

    async def chat_statement_by_content(self, *, patient_id: str, content_hash: str) -> dict | None:
        """The ACTIVE statement saying exactly this (content dedupe)."""
        return await self._cs_one(
            "SELECT * FROM chat_statements WHERE patient_id = ? AND content_hash = ? "
            "AND status = 'active' AND deleted_at IS NULL ORDER BY id LIMIT 1",
            (patient_id, content_hash),
        )

    async def chat_statement_counts(self, *, patient_id: str, since: str) -> dict:
        """Rows written since ``since`` (any status) and active statements."""
        row = await self._cs_one(
            "SELECT SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS today, "
            "SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END) AS active "
            "FROM chat_statements WHERE patient_id = ? AND deleted_at IS NULL",
            (since, patient_id),
        )
        return {"today": int((row or {}).get("today") or 0),
                "active": int((row or {}).get("active") or 0)}  # fmt: skip

    async def chat_statements_of_patient(self, *, patient_id: str) -> list[dict]:
        """Every non-superseded statement of the patient, oldest first (rebuild)."""
        return await self._cs_all(
            "SELECT * FROM chat_statements WHERE patient_id = ? AND deleted_at IS NULL "
            "AND status != 'superseded' ORDER BY id",
            (patient_id,),
        )

    async def chat_printed_rows(self, *, patient_id: str, code: str) -> list[dict]:
        """Live values of ``code`` read from a document (the printed side): a
        source document, not unverified (so never a spoken transcript value),
        never an assistant or device row."""
        return await self._cs_all(
            "SELECT id, fhir_id, occurred_at, value_num, value_text, value_comparator, unit, "
            "value_canonical, unit_canonical, metadata_json FROM clinical_records "
            "WHERE patient_id = ? AND code = ? AND deleted_at IS NULL "
            "AND source_document_id IS NOT NULL AND verification != 'unverified' "
            "AND COALESCE(extracted_by, '') NOT LIKE 'assistant:%' "
            "AND COALESCE(extracted_by, '') NOT LIKE 'device:%' ORDER BY occurred_at DESC, id",
            (patient_id, code),
        )

    async def chat_printed_source(self, *, patient_id: str, record_id: int) -> dict | None:
        """The document and page of one printed value (a said value differs from
        it, #1560 receipts and summary; #1562 the confirmation card also shows
        the printed value and unit): this patient's live row."""
        return await self._cs_one(
            "SELECT source_document_id, page_number, value_num, value_text, value_comparator, "
            "unit, value_canonical, unit_canonical FROM clinical_records "
            "WHERE patient_id = ? AND id = ? AND deleted_at IS NULL "
            "AND source_document_id IS NOT NULL",
            (patient_id, record_id),
        )

    async def chat_derived_row(self, *, patient_id: str, statement_id: int) -> dict | None:
        """The live fact derived from one statement (at most one)."""
        return await self._cs_one(
            "SELECT id, fhir_id, version_id, verification, metadata_json FROM clinical_records "
            "WHERE patient_id = ? AND source = ? AND deleted_at IS NULL "
            "AND json_extract(metadata_json, '$.source_statement_id') = ? "
            "ORDER BY version_id DESC, id DESC LIMIT 1",
            (patient_id, CHAT_FACT_SOURCE, statement_id),
        )

    async def chat_fact_statement_id(self, *, patient_id: str, record_id: int) -> int | None:
        """The statement a fact row of ``patient_id`` was derived from, by the
        derive provenance row only ``insert_chat_fact`` writes (#1582), else
        None. A metadata key alone is never trusted: any writer can set one."""
        row = await self._cs_one(
            "SELECT p.source_statement_id FROM provenance p JOIN clinical_records r "
            "ON r.id = p.target_id AND r.patient_id = p.patient_id "
            "WHERE p.patient_id = ? AND p.target_type = 'fact' AND p.target_id = ? "
            "AND p.activity = 'derive' AND p.source_statement_id IS NOT NULL "
            "AND r.source = ? ORDER BY p.id DESC LIMIT 1",
            (patient_id, record_id, CHAT_FACT_SOURCE),
        )
        return int(row["source_statement_id"]) if row else None

    async def chat_fact_id_taken(self, *, patient_id: str, fhir_id: str) -> dict | None:
        return await self._cs_one(
            "SELECT id, metadata_json FROM clinical_records WHERE patient_id = ? AND fhir_id = ? "
            "AND deleted_at IS NULL LIMIT 1",
            (patient_id, fhir_id),
        )

    # ── writes (no commit: chat_store owns the transaction) ───────────

    async def insert_chat_statement(self, *, patient_id: str, row: dict) -> int:
        require_patient_id(patient_id)
        cols = list(STATEMENT_COLUMNS)
        cur = await self.db.execute(
            f"INSERT INTO chat_statements (patient_id, {', '.join(cols)}) "
            f"VALUES (?, {', '.join('?' for _ in cols)})",
            (patient_id, *(row.get(c) for c in cols)),
        )
        return cur.lastrowid

    async def bump_chat_statement_seen(self, *, patient_id: str, statement_id: int) -> None:
        """A repeat of an active statement: ``seen_count + 1``; the effective
        date and the value stay exactly as first said."""
        require_patient_id(patient_id)
        await self.db.execute(
            f"UPDATE chat_statements SET seen_count = seen_count + 1, last_said_at = {_NOW}, "
            f"updated_at = {_NOW} WHERE patient_id = ? AND id = ? AND deleted_at IS NULL",
            (patient_id, statement_id),
        )

    async def update_chat_statement(
        self, *, patient_id: str, statement_id: int, fields: dict, expected_version: int
    ) -> bool:
        """Change allowed columns; ``version + 1``. False when the row is gone
        or another write changed it first (optimistic lock)."""
        require_patient_id(patient_id)
        bad = set(fields) - UPDATABLE_COLUMNS
        if bad:
            raise ValueError(f"column(s) not updatable: {sorted(bad)}")
        sets = ", ".join(f"{c} = ?" for c in fields)
        cur = await self.db.execute(
            f"UPDATE chat_statements SET {sets}, version = version + 1, updated_at = {_NOW} "
            "WHERE patient_id = ? AND id = ? AND version = ? AND deleted_at IS NULL",
            (*fields.values(), patient_id, statement_id, expected_version),
        )
        return cur.rowcount == 1

    async def _cs_audit(
        self, record_id: int, action: str, after: dict | None, reason: str, agent: str
    ) -> None:
        await self.db.execute(
            "INSERT INTO clinical_record_audit (record_id, action, after_json, changed_fields, "
            "reason, source, changed_by) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                record_id, action,
                json.dumps(after, ensure_ascii=False, default=str) if after else None,
                "deleted_at,deleted_by" if action == "delete" else None,
                reason, CHAT_AUDIT_SOURCE, agent,
            ),
        )  # fmt: skip

    async def insert_chat_fact(
        self, *, patient_id: str, row: dict, statement_id: int, agent: str, version: int
    ) -> int:
        """Insert one derived fact with its audit row and ONE provenance row
        (activity derive, agent role enterer, the statement as source)."""
        require_patient_id(patient_id)
        cols = list(FACT_COLUMNS)
        cur = await self.db.execute(
            f"INSERT INTO clinical_records (patient_id, {', '.join(cols)}, version_id, "
            "source, created_by, updated_by, last_updated) "
            f"VALUES (?, {', '.join('?' for _ in cols)}, ?, ?, ?, ?, {_NOW})",
            (patient_id, *(row[c] for c in cols), version, CHAT_FACT_SOURCE, agent, agent),
        )
        new_id = cur.lastrowid
        await self._cs_audit(
            new_id, "create",
            {"fhir_id": row["fhir_id"], "version_id": version, "code": row["code"],
             "source_statement_id": statement_id},
            "chat statement: derived fact stored", agent,
        )  # fmt: skip
        await self.db.execute(
            "INSERT INTO provenance (fhir_id, patient_id, target_type, target_id, "
            "target_version, activity, agent_role, agent_user, reason, source_statement_id) "
            "VALUES (?, ?, 'fact', ?, ?, 'derive', 'enterer', ?, ?, ?)",
            (
                str(uuid.uuid4()), patient_id, new_id, version, agent,
                "said in a conversation; derived from a chat statement", statement_id,
            ),
        )  # fmt: skip
        return new_id

    async def soft_delete_chat_fact(
        self, *, patient_id: str, record_id: int, agent: str, reason: str
    ) -> None:
        require_patient_id(patient_id)
        await self.db.execute(
            f"UPDATE clinical_records SET deleted_at = {_NOW}, deleted_by = ?, "
            f"updated_at = {_NOW}, updated_by = ?, last_updated = {_NOW} "
            "WHERE id = ? AND patient_id = ? AND source = ? AND deleted_at IS NULL",
            (agent, agent, record_id, patient_id, CHAT_FACT_SOURCE),
        )
        await self._cs_audit(record_id, "delete", None, reason, agent)

    async def chat_fact_next_version(self, *, patient_id: str, fhir_id: str) -> int:
        row = await self._cs_one(
            "SELECT MAX(version_id) AS v FROM clinical_records "
            "WHERE patient_id = ? AND fhir_id = ?",
            (patient_id, fhir_id),
        )
        return int((row or {}).get("v") or 0) + 1

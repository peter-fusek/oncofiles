"""Clinical facts model (#603, migration 072): entities, facts, links, views.

Rules enforced here:
* every read takes a ``patient_id`` and filters by it in SQL;
* ``links`` never join two patients (both ends are checked before insert);
* re-extraction soft-deletes machine/unverified facts of a document with an
  audit row, never touches ``verified`` / ``corrected`` ones, and never re-adds
  the extractor's version of them, also after a corrected date (#741);
* aggregates exclude ``unverified`` values unless asked to include them.
"""

from __future__ import annotations

import json
import logging

from oncofiles import fact_identity
from oncofiles.database._calendar_sources import (
    NOT_CANCELLED_SQL,
    TIMELINE_ENCOUNTER_COLUMNS,
    TIMELINE_ENCOUNTER_JOIN,
    calendar_extras,
)

logger = logging.getLogger(__name__)

_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
LOCAL_CODE_SYSTEM_PREFIX = "urn:oncofiles:local:"  # an institution's own lab abbreviations

# entity type → (table, id column) for link ownership checks
_LINK_TABLES = {
    "document": ("documents", "id"),
    "fact": ("clinical_records", "id"),
    "encounter": ("encounters", "id"),
    "treatment_event": ("treatment_events", "id"),
    "conversation": ("conversation_entries", "id"),
}
PROTECTED_VERIFICATION = fact_identity.PROTECTED  # ("verified", "corrected")
# #1388: who last reviewed a fact (``fact_labels.review_channel``), for the
# verification label; fact_series_v has no such column, so it is read per row
_REVIEWED_BY_SQL = (
    "(SELECT c.updated_by FROM clinical_records c "
    "WHERE c.id = s.id AND c.patient_id = s.patient_id) AS updated_by"
)
EXTRACT_SOURCE = "curated-extract"
# extracted_by prefix of the LLM extractor of the non-lab kinds (#726). Its
# biomarker / lesion rows in clinical_records belong to that extractor: the
# rule re-extraction of labs never deletes them, and lab corroboration,
# date-conflict checks and the unverified metric never see them.
LLM_CLINICAL_FAMILY = "llm-clinical"
# extracted_by prefix of the LLM lab writer (#714 phase 2b for labs,
# ``curated/lab_store.py``). Its rows are lab facts, but they belong to that
# writer alone: the rule re-extraction never deletes them (and the lab writer
# never deletes a rule fact), and corroboration, date-conflict checks, re-reads,
# the unverified metric and the shadow comparison never see them.
LLM_LAB_FAMILY = "llm-lab"
LLM_FAMILIES = (LLM_CLINICAL_FAMILY, LLM_LAB_FAMILY)
# extracted_by prefix of device-measured facts (#1304, ``device_store``):
# ``device:<source>``. They have no source document: the rule re-extraction
# never sees them (it works per document), and corroboration, date-conflict
# checks and the unverified metric leave them out like the LLM families.
DEVICE_FAMILY = "device:"
# extracted_by prefix of facts an AI assistant entered through the user tool
# ``add_clinical_record`` (#1387): ``assistant:<client kind>`` (the kind from the
# verified token, ``persistent_oauth.caller_client_kind``). Stored unverified;
# no rule writer owns them, so the rule re-extraction never deletes them and
# corroboration, date-conflict checks and the unverified metric (re-OCR
# selection) never see them.
ASSISTANT_FAMILY = "assistant:"


# timeline_v entity → (table, metadata column, has extracted_by) for
# ``assistant_entity_ids`` (#1554); fixed literals, never caller input
_ASSISTANT_ENTITY_TABLES = {
    "fact": ("clinical_records", "metadata_json", True),
    "encounter": ("encounters", "metadata_json", True),
    "condition": ("conditions", "metadata_json", True),
    "treatment_course": ("treatment_courses", "metadata_json", True),
    "treatment_cycle": ("treatment_cycles", "metadata_json", True),
    "medication_event": ("medication_events", "metadata_json", True),
    "procedure": ("procedures", "metadata_json", True),
    "treatment_event": ("treatment_events", "metadata", False),
}


def not_llm_sql(column: str = "extracted_by") -> str:
    """SQL condition: a row of the rule parsers (or manual / legacy), not of an
    LLM writer family, a device (#1304) nor the assistant (#1387)."""
    return " AND ".join(
        f"COALESCE({column}, '') NOT LIKE '{f}%'"
        for f in (*LLM_FAMILIES, DEVICE_FAMILY, ASSISTANT_FAMILY)
    )


_NOT_LLM = not_llm_sql()
LLM_LAB_SOURCE = "curated-llm-lab"


def is_llm_family(extracted_by: str | None) -> bool:
    return str(extracted_by or "").startswith(LLM_FAMILIES)


_MAX_CORRECTION_CHAIN = 50  # corrections of one fact followed back (#741); a guard, not a limit


def _rows(rows) -> list[dict]:
    return [dict(r) for r in rows]


def _meta(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        out = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return out if isinstance(out, dict) else {}


def _what(code: str | None, label: str | None) -> tuple[str, str]:
    """What a fact measures: its code, else its printed label (as in the fact id)."""
    return ("code", code) if code else ("param", (label or "").strip())


def _extractor_days(row: dict) -> set[str]:
    """Days the extractor gave a stored version: its date, and for a quote that
    corroboration re-dated to its draw, the day it was quoted on."""
    meta = _meta(row.get("metadata_json"))
    days = {(row.get("occurred_at") or "")[:10]}
    if meta.get("date_source") == "corroborated" and meta.get("quoted_on"):
        days.add(str(meta["quoted_on"])[:10])
    return days


def _pair_index(row: dict) -> int | None:
    try:
        meta = json.loads(row.get("metadata_json") or "{}")
    except ValueError:
        return None
    return meta.get("pair_index") if isinstance(meta, dict) else None


def _newest_of_pairs(rows: list[dict]) -> list[dict]:
    """Without the older value of a printed pair ("7,3 .. 6,1" under one
    period, ``metadata.pair_index`` 1) when its newer one (2) of the same code
    and document is among ``rows``: both share the period's end day. An older
    value whose partner is not there (unverified, retracted) stays."""

    def key(r: dict) -> tuple:
        return r.get("code"), r.get("source_document_id")

    newer = {key(r) for r in rows if _pair_index(r) == 2}
    return [r for r in rows if _pair_index(r) != 1 or key(r) not in newer]


class FactsMixin:
    """Entities, facts and the timeline/series views."""

    # ── entities ──────────────────────────────────────────────────────

    async def _one(self, sql: str, params: tuple):
        async with self.db.execute(sql, params) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def upsert_organization(self, code: str, *, name: str | None = None) -> int:
        await self.db.execute(
            "INSERT INTO organizations (code, name) VALUES (?, ?) "
            "ON CONFLICT(code) DO UPDATE SET name = COALESCE(organizations.name, excluded.name)",
            (code, name),
        )
        await self.db.commit()
        return (await self._one("SELECT id FROM organizations WHERE code = ?", (code,)))["id"]

    async def upsert_department(self, organization_id: int, code: str) -> int:
        await self.db.execute(
            "INSERT OR IGNORE INTO departments (organization_id, code) VALUES (?, ?)",
            (organization_id, code),
        )
        await self.db.commit()
        row = await self._one(
            "SELECT id FROM departments WHERE organization_id = ? AND code = ?",
            (organization_id, code),
        )
        return row["id"]

    async def upsert_practitioner(
        self,
        *,
        patient_id: str,
        surname_token: str,
        display_name: str | None = None,
        organization_id: int | None = None,
        department_id: int | None = None,
    ) -> int:
        await self.db.execute(
            "INSERT INTO practitioners (patient_id, surname_token, display_name, "
            "organization_id, department_id) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(patient_id, surname_token) DO UPDATE SET "
            "display_name = COALESCE(excluded.display_name, practitioners.display_name), "
            "organization_id = COALESCE(practitioners.organization_id, excluded.organization_id), "
            "department_id = COALESCE(practitioners.department_id, excluded.department_id)",
            (patient_id, surname_token, display_name, organization_id, department_id),
        )
        await self.db.commit()
        row = await self._one(
            "SELECT id FROM practitioners WHERE patient_id = ? AND surname_token = ?",
            (patient_id, surname_token),
        )
        return row["id"]

    async def upsert_encounter(
        self,
        *,
        patient_id: str,
        natural_key: str,
        start_at: str,
        kind: str,
        title: str | None,
        organization_id: int | None,
        department_id: int | None,
        practitioner_id: int | None,
    ) -> int:
        await self.db.execute(
            "INSERT INTO encounters (patient_id, natural_key, start_at, kind, title, "
            "organization_id, department_id, practitioner_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(patient_id, natural_key) DO UPDATE SET deleted_at = NULL, "
            "practitioner_id = COALESCE(encounters.practitioner_id, excluded.practitioner_id), "
            f"updated_at = {_NOW}",
            (
                patient_id, natural_key, start_at, kind, title,
                organization_id, department_id, practitioner_id,
            ),
        )  # fmt: skip
        await self.db.commit()
        row = await self._one(
            "SELECT id FROM encounters WHERE patient_id = ? AND natural_key = ?",
            (patient_id, natural_key),
        )
        return row["id"]

    async def set_document_entities(
        self,
        doc_id: int,
        *,
        patient_id: str,
        title: str | None,
        source_url: str | None,
        encounter_id: int | None,
        practitioner_id: int | None,
        organization_id: int | None,
        department_id: int | None,
    ) -> None:
        await self.db.execute(
            "UPDATE documents SET title = ?, source_url = ?, encounter_id = ?, "
            "practitioner_id = ?, organization_id = ?, department_id = ? "
            "WHERE id = ? AND patient_id = ?",
            (
                title, source_url, encounter_id, practitioner_id, organization_id,
                department_id, doc_id, patient_id,
            ),
        )  # fmt: skip
        await self.db.commit()

    async def fact_code_vocabulary(self) -> list[dict]:
        async with self.db.execute(
            "SELECT code, category, name_sk, name_en, unit_canonical, aliases, unit_conversions, "
            "plausible_low, plausible_high, loinc "
            "FROM fact_codes"
        ) as cur:
            rows = _rows(await cur.fetchall())
        for r in rows:
            r["aliases"] = json.loads(r["aliases"] or "[]")
            r["unit_conversions"] = json.loads(r["unit_conversions"] or "{}")
        return rows

    async def fact_code_said_aliases(self) -> dict[str, list[str]]:
        """code → the names people SAY for it (#1560, migration 152,
        ``fact_codes.said_aliases_json``). Read only by the chat tidy: never a
        printed-label alias, so no document parser may read it."""
        async with self.db.execute(
            "SELECT code, said_aliases_json FROM fact_codes WHERE said_aliases_json IS NOT NULL"
        ) as cur:
            rows = _rows(await cur.fetchall())
        out: dict[str, list[str]] = {}
        for r in rows:
            try:
                names = json.loads(r["said_aliases_json"] or "[]")
            except ValueError:
                continue
            if isinstance(names, list):
                out[r["code"]] = [n for n in names if isinstance(n, str) and n.strip()]
        return out

    async def fact_code_composites(self, *, patient_id: str) -> list[dict]:
        """Learned composite readings (#1582): the folded name said, its ordered
        component fact codes and the separator ("krvny tlak" → BP_SYS, BP_DIA).
        ``confirmed_here``: a person confirmed a fact of THIS record that was
        split exactly so; only that makes a row trusted for it."""
        async with self.db.execute(
            "SELECT name_key, components_json, separator, source, uses, confirmations, model, "
            "EXISTS (SELECT 1 FROM chat_statements s WHERE s.patient_id = ? "
            "AND s.composite_key = c.name_key AND s.composite_components = c.components_json "
            "AND s.composite_confirmed_at IS NOT NULL AND s.status = 'active' "
            "AND s.deleted_at IS NULL) AS confirmed_here "
            "FROM fact_code_composites c ORDER BY id",
            (patient_id,),
        ) as cur:
            rows = _rows(await cur.fetchall())
        for r in rows:
            r["components"] = json.loads(r.pop("components_json") or "[]")
        return rows

    async def learn_fact_code_composite(
        self, *, name_key: str, components: list[str], separator: str, source: str,
        model: str | None,
    ) -> bool:  # fmt: skip
        """Store a validated composite (#1582). A new name adds a row. An
        existing UNCONFIRMED model row (source llm, confirmations 0) takes the
        newest validated proposal (``uses`` + 1 when it is the same split, else
        reset to 0). A trusted row (source user, or confirmed by a person) is
        never changed. True when a row was added or changed."""
        cur = await self.db.execute(
            "INSERT INTO fact_code_composites (name_key, components_json, separator, source, "
            "model, last_used_at) VALUES (?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%SZ', 'now')) "
            "ON CONFLICT(name_key) DO UPDATE SET "
            "uses = CASE WHEN fact_code_composites.components_json = excluded.components_json "
            "AND fact_code_composites.separator = excluded.separator "
            "THEN fact_code_composites.uses + 1 ELSE 0 END, "
            "components_json = excluded.components_json, separator = excluded.separator, "
            "model = excluded.model, last_used_at = excluded.last_used_at "
            "WHERE fact_code_composites.source = 'llm' "
            "AND fact_code_composites.confirmations = 0",
            (name_key, json.dumps(list(components)), separator, source, model),
        )
        await self.db.commit()
        return (cur.rowcount or 0) > 0

    async def note_fact_code_composite_use(self, *, name_key: str) -> None:
        """A learned composite split again and passed the validation (#1582):
        ``uses`` + 1. Never ``confirmations`` (a person's confirmation only)."""
        await self.db.execute(
            "UPDATE fact_code_composites SET uses = uses + 1, "
            "last_used_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') WHERE name_key = ?",
            (name_key,),
        )
        await self.db.commit()

    # ── facts ─────────────────────────────────────────────────────────

    async def _audit(self, record_id: int, action: str, after: dict | None, reason: str) -> None:
        await self.db.execute(
            "INSERT INTO clinical_record_audit (record_id, action, after_json, reason, source, "
            "changed_by) VALUES (?, ?, ?, ?, ?, ?)",
            (
                record_id, action,
                json.dumps(after, ensure_ascii=False, default=str) if after else None,
                reason, EXTRACT_SOURCE, "oncofiles",
            ),
        )  # fmt: skip

    async def _older_versions(
        self, *, patient_id: str, document_id: int, kept: list[dict]
    ) -> dict[int, list[dict]]:
        """Corrected row id → the versions it replaced, newest first (#741).

        Follows ``metadata.corrected_from`` back (a correction may replace an
        earlier one) over rows of this patient and document only; the older
        versions are soft-deleted, so they are read regardless of ``deleted_at``.
        """
        out: dict[int, list[dict]] = {}
        for r in kept:
            if r["verification"] != "corrected":
                continue
            chain: list[dict] = []
            seen = {r["id"]}
            row = r
            while len(chain) < _MAX_CORRECTION_CHAIN:
                prev = _meta(row.get("metadata_json")).get("corrected_from")
                prev_id = prev.get("fact_id") if isinstance(prev, dict) else None
                if not isinstance(prev_id, int) or prev_id in seen:
                    break
                seen.add(prev_id)
                row = await self._one(
                    "SELECT id, code, param, occurred_at, metadata_json, fhir_id "
                    "FROM clinical_records WHERE id = ? AND patient_id = ? "
                    "AND source_document_id = ?",
                    (prev_id, patient_id, document_id),
                )
                if row is None:
                    break
                chain.append(row)
            if chain:
                out[r["id"]] = chain
        return out

    async def replace_document_facts(
        self,
        *,
        patient_id: str,
        document_id: int,
        facts: list[dict],
        extracted_by: str,
        family: str | None = None,
        journal: list | None = None,
        keep: set[int] | frozenset[int] = frozenset(),
    ) -> dict:
        """Re-extraction of one document: soft-delete its machine facts, insert new ones.

        Facts a person verified or corrected are kept, and a new machine fact
        with the same code and time is not added next to them. A new fact
        dated under a printed range (#726) is not added either when such a
        fact of its code lies inside the range: an older index dated range
        values at the range midpoint, and a person may have set the exact day.

        A kept fact also stands for its own fact id (#741): a new fact whose id,
        computed as if nothing were kept, is the id of a kept row or of one of
        its older versions is that same fact and is not added. This covers a
        corrected DATE, which moves the kept row off the extractor's key, and a
        verified corroborated quote. A date-corrected fact whose id no new fact
        carries (a row stored before stable ids, or the fact moved page) falls
        back to the original date(s) of its older versions
        (``metadata.corrected_from``), with the same range-window rule.

        Every inserted fact gets its stable ``fhir_id`` (#726, ``fact_identity``):
        the same fact extracted again gets the same id and the next
        ``version_id``; the soft-deleted row keeps the id as its older version.
        A kept verified row without an id gets the one readers already saw.

        ``family`` selects whose rows are replaced. ``None`` (the rule parsers)
        replaces every row of the document that no LLM writer family wrote;
        ``LLM_LAB_FAMILY`` (only ``curated/lab_store.py``, #714) replaces only
        that family's rows, salts the fact ids with the family name and returns
        the inserted row ids under ``inserted`` (for provenance). Each side
        never touches the other's rows, and ``extracted_by`` must belong to
        the family (checked here, not trusted).

        ``keep`` (lab writer only): row ids of the family that stay as they
        are because the new run did not read them again; they keep their id.

        Afterwards the document's fact review journal (#1052) is applied
        (``apply_fact_review_journal``): ``journal`` is the sidecar's list as
        the indexer just read it; None reads the one the last index stored.
        So a re-extraction (also from an empty DB) restores the reviews a
        person made, and the result carries the counts under ``journal``.
        """
        from oncofiles.curated.facts_rules import range_window

        if family is None:
            if is_llm_family(extracted_by):
                raise ValueError("an LLM writer family must pass its family")
            mine = _NOT_LLM
        elif family == LLM_LAB_FAMILY:
            if not str(extracted_by or "").startswith(LLM_LAB_FAMILY + "-v"):
                raise ValueError("extracted_by is not in the llm-lab family")
            mine = f"extracted_by LIKE '{LLM_LAB_FAMILY}%'"
        else:
            raise ValueError(f"unknown writer family {family!r}")
        async with self.db.execute(
            "SELECT id, code, param, occurred_at, page_number, evidence, metadata_json, "
            "verification, fhir_id, version_id, value_num, value_text FROM clinical_records "
            "WHERE patient_id = ? AND source_document_id = ? AND deleted_at IS NULL "
            f"AND {mine} ORDER BY id",
            (patient_id, document_id),
        ) as cur:
            existing = _rows(await cur.fetchall())
        current_ids = fact_identity.ids_for_rows(patient_id, document_id, existing, family=family)
        kept = [r for r in existing if r["verification"] in PROTECTED_VERIFICATION]
        protected = {(r["code"], r["occurred_at"]) for r in kept}
        older = await self._older_versions(
            patient_id=patient_id, document_id=document_id, kept=kept
        )
        taken: set[str] = set()
        prev_version: dict[str, int] = {}
        # (natural key, value) → ids the replaced rows had, to count id churn
        before: dict[tuple, set[str]] = {}
        removed = 0
        for r in existing:
            fid = current_ids[r["id"]]
            if r["verification"] in PROTECTED_VERIFICATION or r["id"] in keep:
                taken.add(fid)
                if not r["fhir_id"]:  # freeze the id readers already saw
                    await self.db.execute(
                        "UPDATE clinical_records SET fhir_id = ? "
                        "WHERE id = ? AND patient_id = ? AND fhir_id IS NULL",
                        (fid, r["id"], patient_id),
                    )
                continue
            prev_version[fid] = max(prev_version.get(fid, 0), r["version_id"] or 1)
            same = (fact_identity.row_key(patient_id, document_id, r, family=family),
                    r["value_num"], r["value_text"])  # fmt: skip
            before.setdefault(same, set()).add(fid)
            await self.db.execute(
                f"UPDATE clinical_records SET deleted_at = {_NOW}, deleted_by = ?, "
                "fhir_id = COALESCE(fhir_id, ?) WHERE id = ? AND patient_id = ?",
                ("oncofiles", fid, r["id"], patient_id),
            )
            await self._audit(r["id"], "delete", None, f"re-extraction by {extracted_by}")
            removed += 1
        protected_days: dict = {}
        for code, at in protected:
            protected_days.setdefault(code, []).append((at or "")[:10])

        def _in_window(f: dict, days) -> bool:
            window = range_window(f.get("metadata") or {})
            return bool(window) and any(window[0] <= day <= window[1] for day in days)

        def _kept_by_key(f: dict) -> bool:
            if (f.get("code"), f.get("occurred_at")) in protected:
                return True
            return _in_window(f, protected_days.get(f.get("code"), []))

        # #741: the id each new fact would get if no row were kept (the insert
        # path's helper, nothing taken), and the ids the kept rows stand for.
        natural_ids = fact_identity.ids_for_new_facts(
            patient_id, document_id, facts, set(), family=family
        )
        incoming = set(natural_ids)
        kept_ids = {current_ids[r["id"]] for r in kept}
        original_days: dict[tuple, set[str]] = {}
        for chain in older.values():
            # Only an id stored on an older version names the original fact: a
            # row without one computes its id from the corrected date.
            chain_ids = {v["fhir_id"] for v in chain if v["fhir_id"]}
            kept_ids |= chain_ids
            if not chain_ids & incoming:
                for v in chain:
                    original_days.setdefault(_what(v["code"], v["param"]), set()).update(
                        _extractor_days(v)
                    )

        def _is_original(f: dict) -> bool:
            days = original_days.get(_what(f.get("code"), f.get("label")))
            if not days:
                return False
            return (f.get("occurred_at") or "")[:10] in days or _in_window(f, days)

        to_insert: list[dict] = []
        by_identity = 0
        for f, natural in zip(facts, natural_ids, strict=True):
            if _kept_by_key(f):
                continue
            if natural in kept_ids or _is_original(f):
                by_identity += 1
                continue
            to_insert.append(f)
        new_ids = fact_identity.ids_for_new_facts(
            patient_id, document_id, to_insert, taken, family=family
        )
        source = EXTRACT_SOURCE if family is None else LLM_LAB_SOURCE
        inserted: list[tuple[int, dict]] = []
        added = churn = 0
        for f, fid in zip(to_insert, new_ids, strict=True):
            same = (fact_identity.fact_key(patient_id, document_id, f, family=family),
                    f.get("value_num"), f.get("value_text"))  # fmt: skip
            if same in before and fid not in before[same]:
                churn += 1  # the same fact moved to another ordinal: its id changed
            cur = await self.db.execute(
                "INSERT INTO clinical_records (patient_id, record_type, source_document_id, "
                "occurred_at, param, value_num, value_text, unit, ref_range_low, ref_range_high, "
                "ref_text, code, page_number, evidence, value_canonical, unit_canonical, flag, "
                "encounter_id, practitioner_id, organization_id, department_id, verification, "
                "extracted_by, confidence, source, metadata_json, fhir_id, version_id, "
                f"last_updated) VALUES ({', '.join('?' * 28)}, {_NOW})",
                (
                    patient_id, f.get("category", "lab"), document_id, f.get("occurred_at"),
                    f.get("label"), f.get("value_num"), f.get("value_text"), f.get("unit"),
                    f.get("ref_low"), f.get("ref_high"), f.get("ref_text"), f.get("code"),
                    f.get("page_number"), f.get("evidence"), f.get("value_canonical"),
                    f.get("unit_canonical"), f.get("flag"), f.get("encounter_id"),
                    f.get("practitioner_id"), f.get("organization_id"), f.get("department_id"),
                    f.get("verification", "machine"), extracted_by, f.get("confidence"),
                    source, json.dumps(f.get("metadata") or {}, ensure_ascii=False),
                    fid, prev_version.get(fid, 0) + 1,
                ),
            )  # fmt: skip
            await self._audit(cur.lastrowid, "create", f, f"extracted by {extracted_by}")
            inserted.append((cur.lastrowid, f))
            added += 1
        await self.db.commit()
        if churn:
            logger.info(
                "fact id churn: document_id=%s, %d re-extracted facts got a new id "
                "(ordinal shift within the same natural key)",
                document_id,
                churn,
            )
        if by_identity:
            logger.info(
                "re-extraction: document_id=%s, %d facts not re-added: a verified or "
                "corrected version of the same fact is kept (#741)",
                document_id,
                by_identity,
            )
        out = {"added": added, "removed": removed, "kept_verified": len(protected),
               "id_churn": churn, "skipped_by_identity": by_identity}  # fmt: skip
        out["journal"] = await self.apply_fact_review_journal(
            patient_id=patient_id, document_id=document_id, journal=journal
        )
        if family is not None:
            out["inserted"] = inserted
        return out

    async def fact_verification_rows(self, *, patient_id: str) -> list[dict]:
        """Active facts with what corroboration and the unverified metric need."""
        async with self.db.execute(
            "SELECT id, source_document_id, code, occurred_at, value_canonical, "
            "unit_canonical, verification, metadata_json, page_number FROM clinical_records "
            "WHERE patient_id = ? AND deleted_at IS NULL AND code IS NOT NULL "
            f"AND {_NOT_LLM}",
            (patient_id,),
        ) as cur:
            return _rows(await cur.fetchall())

    async def fact_evidence_rows(
        self, *, patient_id: str, document_ids: list[int]
    ) -> dict[int, dict]:
        """``{fact id: {"evidence", "unit"}}`` of the active rule facts of the
        given documents of this patient (the LLM families excluded, like
        ``fact_verification_rows``). Read only for the in-memory masked
        value-mismatch diagnostics of the lab preview / scorecard."""
        ids = [int(d) for d in document_ids if d is not None]
        if not ids:
            return {}
        marks = ", ".join("?" * len(ids))
        async with self.db.execute(
            "SELECT id, evidence, unit FROM clinical_records "
            f"WHERE patient_id = ? AND deleted_at IS NULL AND code IS NOT NULL AND {_NOT_LLM} "
            f"AND source_document_id IN ({marks})",
            (patient_id, *ids),
        ) as cur:
            return {r["id"]: {"evidence": r["evidence"], "unit": r["unit"]}
                    for r in _rows(await cur.fetchall())}  # fmt: skip

    async def coded_facts_outside_family(
        self, *, patient_id: str, document_id: int, family: str
    ) -> list[dict]:
        """Active coded facts of one document that ``family`` did not write
        (rule facts, other extractors, manual rows): the LLM lab writer never
        stores a value next to one of them (#714). Codes and days only."""
        async with self.db.execute(
            "SELECT code, occurred_at, metadata_json, verification FROM clinical_records "
            "WHERE patient_id = ? AND source_document_id = ? AND deleted_at IS NULL "
            "AND code IS NOT NULL AND COALESCE(extracted_by, '') NOT LIKE ? ORDER BY id",
            (patient_id, document_id, family + "%"),
        ) as cur:
            return _rows(await cur.fetchall())

    async def corroborate_fact(
        self, *, patient_id: str, fact_id: int, occurred_at: str, metadata: dict
    ) -> bool:
        """Date a report-quoted value by the draw it quotes (#659). Only an
        unverified machine-extracted row changes; human-verified rows never."""
        cur = await self.db.execute(
            "UPDATE clinical_records SET occurred_at = ?, verification = 'machine', "
            f"metadata_json = ?, updated_at = {_NOW}, updated_by = 'oncofiles' "
            "WHERE id = ? AND patient_id = ? AND verification = 'unverified' "
            "AND deleted_at IS NULL",
            (occurred_at, json.dumps(metadata, ensure_ascii=False), fact_id, patient_id),
        )
        if cur.rowcount:
            await self._audit(fact_id, "update", metadata, "corroborated by another document")
        await self.db.commit()
        return bool(cur.rowcount)

    async def flag_date_conflict(self, *, patient_id: str, fact_id: int, metadata: dict) -> bool:
        """A machine fact whose header date conflicts with another document's
        identical draw becomes unverified (#672). Never touches human-verified
        or corrected rows."""
        cur = await self.db.execute(
            "UPDATE clinical_records SET verification = 'unverified', "
            f"metadata_json = ?, updated_at = {_NOW}, updated_by = 'oncofiles' "
            "WHERE id = ? AND patient_id = ? AND verification = 'machine' "
            "AND deleted_at IS NULL",
            (json.dumps(metadata, ensure_ascii=False), fact_id, patient_id),
        )
        if cur.rowcount:
            await self._audit(fact_id, "update", metadata, "date conflict with another document")
        await self.db.commit()
        return bool(cur.rowcount)

    # ── verify-only re-reads (#678) ───────────────────────────────────

    async def insert_fact_reread(
        self, *, patient_id: str, document_id: int, sidecar_sha: str, source_md5: str,
        engine: str, result: dict,
    ) -> int:  # fmt: skip
        cur = await self.db.execute(
            "INSERT INTO fact_rereads (patient_id, document_id, sidecar_sha, source_md5, "
            "engine, result_json) VALUES (?, ?, ?, ?, ?, ?)",
            (patient_id, document_id, sidecar_sha, source_md5, engine,
             json.dumps(result, ensure_ascii=False)),
        )  # fmt: skip
        await self.db.commit()
        return cur.lastrowid

    async def valid_fact_rereads(self, *, patient_id: str) -> dict[int, dict]:
        """document id → the newest re-read result still valid for the
        document's current sidecar sha and source md5 (#678)."""
        async with self.db.execute(
            "SELECT r.id, r.document_id, r.sidecar_sha, r.source_md5, r.result_json, "
            "d.structured_metadata FROM fact_rereads r JOIN documents d "
            "ON d.id = r.document_id AND d.patient_id = r.patient_id "
            "WHERE r.patient_id = ? AND d.deleted_at IS NULL ORDER BY r.id",
            (patient_id,),
        ) as cur:
            rows = _rows(await cur.fetchall())
        out: dict[int, dict] = {}
        for r in rows:
            try:
                cur_meta = json.loads(r["structured_metadata"] or "{}").get("curated") or {}
            except ValueError:
                cur_meta = {}
            if (cur_meta.get("sidecar_sha"), cur_meta.get("source_md5")) != (
                r["sidecar_sha"],
                r["source_md5"],
            ) or not r["sidecar_sha"]:
                out.pop(r["document_id"], None)  # void: the text or the source changed
                continue
            try:
                out[r["document_id"]] = {"id": r["id"], **json.loads(r["result_json"])}
            except ValueError:
                continue
        return out

    async def apply_reread_fact(
        self, *, patient_id: str, fact_id: int, verification: str, metadata: dict
    ) -> bool:
        """Drop ``cowork_ocr`` from an unverified fact a re-read confirmed (#678).
        Never touches machine, verified or corrected rows."""
        cur = await self.db.execute(
            f"UPDATE clinical_records SET verification = ?, metadata_json = ?, "
            f"updated_at = {_NOW}, updated_by = 'oncofiles' "
            "WHERE id = ? AND patient_id = ? AND verification = 'unverified' "
            "AND deleted_at IS NULL",
            (verification, json.dumps(metadata, ensure_ascii=False), fact_id, patient_id),
        )
        if cur.rowcount:
            await self._audit(fact_id, "update", metadata, "confirmed by a local re-read")
        await self.db.commit()
        return bool(cur.rowcount)

    # ── links (never across patients) ─────────────────────────────────

    async def _owned(self, entity: str, entity_id: int, patient_id: str) -> bool:
        if entity not in _LINK_TABLES:
            raise ValueError(f"unknown link entity type {entity!r}")
        table, col = _LINK_TABLES[entity]
        row = await self._one(
            f"SELECT 1 AS ok FROM {table} WHERE {col} = ? AND patient_id = ?",
            (entity_id, patient_id),
        )
        return row is not None

    async def add_link(
        self,
        *,
        patient_id: str,
        from_type: str,
        from_id: int,
        to_type: str,
        to_id: int,
        relation: str,
        source: str = "rule",
        confidence: float | None = None,
    ) -> None:
        if not (
            await self._owned(from_type, from_id, patient_id)
            and await self._owned(to_type, to_id, patient_id)
        ):
            raise ValueError("link ends must both belong to the same patient")
        await self.db.execute(
            "INSERT OR IGNORE INTO links (patient_id, from_type, from_id, to_type, to_id, "
            "relation, source, confidence) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (patient_id, from_type, from_id, to_type, to_id, relation, source, confidence),
        )
        await self.db.commit()

    async def links_for(self, *, patient_id: str, entity: str, entity_id: int) -> list[dict]:
        async with self.db.execute(
            "SELECT from_type, from_id, to_type, to_id, relation, source, confidence FROM links "
            "WHERE patient_id = ? AND deleted_at IS NULL AND "
            "((from_type = ? AND from_id = ?) OR (to_type = ? AND to_id = ?))",
            (patient_id, entity, entity_id, entity, entity_id),
        ) as cur:
            return _rows(await cur.fetchall())

    # ── reads for the MCP tools (all patient-scoped) ──────────────────

    async def timeline_rows(
        self,
        *,
        patient_id: str,
        date_from: str | None = None,
        date_to: str | None = None,
        kinds: list[str] | None = None,
        limit: int = 200,
        exclude_entities: tuple[str, ...] = (),
    ) -> list[dict]:
        """``timeline_v`` rows, newest first, each with ``flag_source`` (#929:
        ``printed`` | ``generic`` | None). The view has no metadata column, so a
        flagged fact row reads its fact's metadata through a same-patient join;
        the view itself is unchanged.

        #1317: an ``encounter`` row reads its encounter the same way: a visit
        imported from a chosen Google Calendar gets ``source: "calendar"``,
        ``location`` and ``end_at`` (``calendar_extras``), and a cancelled
        calendar event (kept, marked ``cancelled``) is left out."""
        from oncofiles.fact_labels import flag_source  # fact_labels imports this module

        sql = (
            f"SELECT t.*, cr.metadata_json AS _flag_meta, {TIMELINE_ENCOUNTER_COLUMNS} "
            "FROM timeline_v t "
            "LEFT JOIN clinical_records cr ON t.entity = 'fact' AND t.flag IS NOT NULL "
            "AND cr.id = t.entity_id AND cr.patient_id = t.patient_id "
            f"{TIMELINE_ENCOUNTER_JOIN} "
            f"WHERE t.patient_id = ? AND t.at IS NOT NULL AND {NOT_CANCELLED_SQL}"
        )
        params: list = [patient_id]
        if exclude_entities:
            sql += f" AND t.entity NOT IN ({','.join('?' * len(exclude_entities))})"
            params += list(exclude_entities)
        if date_from:
            sql += " AND t.at >= ?"
            params.append(date_from)
        if date_to:
            sql += " AND t.at <= ?"
            params.append(date_to + "~")  # include the whole end day
        if kinds:
            sql += f" AND t.kind IN ({','.join('?' * len(kinds))})"
            params += kinds
        sql += " ORDER BY t.at DESC LIMIT ?"
        params.append(limit)
        async with self.db.execute(sql, tuple(params)) as cur:
            rows = _rows(await cur.fetchall())
        for r in rows:
            r["flag_source"] = flag_source(r.get("flag"), r.pop("_flag_meta", None))
            calendar_extras(r)
        return rows

    async def assistant_timeline_rows(
        self,
        *,
        patient_id: str,
        date_from: str | None = None,
        date_to: str | None = None,
        kinds: list[str] | None = None,
        limit: int = 50,
    ) -> tuple[list[dict], int]:
        """Facts an assistant entered (#1387 ``assistant:`` family) for the
        ``timeline`` tool's separate ``entered_by_assistant`` section (#1554):
        ``timeline_v`` leaves them out. Newest first, at most ``limit`` rows,
        shaped like ``timeline_v`` fact rows, plus the total count (so the
        caller can say how many were omitted). Patient-scoped in SQL."""
        where = (
            f"s.patient_id = ? AND s.extracted_by LIKE '{ASSISTANT_FAMILY}%' "
            "AND s.effective_at IS NOT NULL"
        )
        params: list = [patient_id]
        if date_from:
            where += " AND s.effective_at >= ?"
            params.append(date_from)
        if date_to:
            where += " AND s.effective_at <= ?"
            params.append(date_to + "~")  # include the whole end day
        if kinds:
            where += f" AND s.category IN ({','.join('?' * len(kinds))})"
            params += kinds
        async with self.db.execute(
            f"SELECT COUNT(*) FROM fact_series_v s WHERE {where}",  # noqa: S608
            tuple(params),
        ) as cur:
            total = int((await cur.fetchone())[0])
        sql = (
            "SELECT s.patient_id, s.effective_at AS at, s.category AS kind, s.name_en AS title, "
            "COALESCE(s.value_text, CAST(s.value_num AS TEXT)) AS value, s.unit, s.flag, "
            "s.verification, s.source_document_id, 'fact' AS entity, s.id AS entity_id, "
            "s.organization_id, s.practitioner_id, s.page_number, NULL AS date_source, "
            "s.label_original AS detail, s.extracted_by, f.updated_by "
            "FROM fact_series_v s JOIN clinical_records f ON f.id = s.id "
            f"AND f.patient_id = s.patient_id WHERE {where} "  # noqa: S608
            "ORDER BY s.effective_at DESC, s.id DESC LIMIT ?"
        )
        async with self.db.execute(sql, (*params, max(0, int(limit)))) as cur:
            rows = _rows(await cur.fetchall())
        return rows, total

    async def assistant_entity_ids(
        self, *, patient_id: str, refs: dict[str, list[int]]
    ) -> set[tuple[str, int]]:
        """``(entity, id)`` of the given ``timeline_v`` rows that belong to the
        assistant family (#1554): ``extracted_by`` starting with ``assistant:``
        or metadata ``authored_by: assistant`` (``add_treatment_event`` marks
        only its metadata). ``timeline_v`` carries no metadata, so the public
        page asks here. Patient-scoped in SQL; unknown entities are ignored."""
        out: set[tuple[str, int]] = set()
        for entity, ids in refs.items():
            spec = _ASSISTANT_ENTITY_TABLES.get(entity)
            clean = sorted({i for i in ids if isinstance(i, int)})
            if not spec or not clean:
                continue
            table, meta_col, has_eb = spec
            authored = (
                f"CASE WHEN json_valid({meta_col}) THEN "
                f"json_extract({meta_col}, '$.authored_by') END = 'assistant'"
            )
            cond = (
                f"(extracted_by LIKE '{ASSISTANT_FAMILY}%' OR {authored})" if has_eb else authored
            )
            for start in range(0, len(clean), 500):
                chunk = clean[start : start + 500]
                async with self.db.execute(
                    f"SELECT id FROM {table} WHERE patient_id = ? "  # noqa: S608
                    f"AND id IN ({','.join('?' * len(chunk))}) AND {cond}",
                    (patient_id, *chunk),
                ) as cur:
                    out |= {(entity, r[0]) for r in await cur.fetchall()}
        return out

    async def imaging_fact_extra_rows(self, *, patient_id: str, ids: list[int]) -> list[dict]:
        """#1095: ``id``, ``code``, ``label_original`` (``param``) and
        ``metadata_json`` of this patient's imaging facts among ``ids`` (the
        timeline's imaging rows), for the optional prior / site / response
        keys. Patient-scoped in SQL; an id of another patient reads nothing."""
        ids = [i for i in ids if isinstance(i, int)][:1000]
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        async with self.db.execute(
            "SELECT id, code, param AS label_original, metadata_json FROM clinical_records "
            f"WHERE patient_id = ? AND record_type = 'imaging' AND id IN ({marks})",
            (patient_id, *ids),
        ) as cur:
            return _rows(await cur.fetchall())

    async def has_timeline_facts(
        self, *, patient_id: str, exclude_entities: tuple[str, ...] = ()
    ) -> bool:
        """True when ``timeline_v`` holds at least one dated row of this patient
        outside ``exclude_entities`` (the legacy-fallback check of #928)."""
        sql = "SELECT 1 FROM timeline_v WHERE patient_id = ? AND at IS NOT NULL"
        params: list = [patient_id]
        if exclude_entities:
            sql += f" AND entity NOT IN ({','.join('?' * len(exclude_entities))})"
            params += list(exclude_entities)
        async with self.db.execute(sql + " LIMIT 1", tuple(params)) as cur:
            return (await cur.fetchone()) is not None

    async def preventive_evidence_rows(self, *, patient_id: str) -> dict[str, list[dict]]:
        """Evidence for ``get_preventive_care_status`` (#928): every active
        procedure (the #815 ``screening`` / ``vaccination`` kinds and any other
        kind, e.g. an endoscopy) and every live document of the preventive
        categories. Dates: the printed date, else the document date
        (``date_source``)."""
        async with self.db.execute(
            "SELECT p.id, p.kind, p.printed_text, p.outcome, "
            "COALESCE(p.performed_at, d.document_date) AS at, "
            "CASE WHEN p.performed_at IS NOT NULL THEN 'printed' "
            "     WHEN d.document_date IS NOT NULL THEN 'document' END AS date_source, "
            "p.source_document_id, p.page_number, p.verification, p.extracted_by "
            "FROM procedures p LEFT JOIN documents d ON d.id = p.source_document_id "
            "AND d.patient_id = p.patient_id AND d.deleted_at IS NULL "
            "WHERE p.patient_id = ? AND p.deleted_at IS NULL ORDER BY at DESC, p.id",
            (patient_id,),
        ) as cur:
            procedures = _rows(await cur.fetchall())
        async with self.db.execute(
            "SELECT id, category, document_date, title, filename FROM documents "
            "WHERE patient_id = ? AND deleted_at IS NULL "
            "AND category IN ('vaccination', 'dental', 'preventive') "
            "ORDER BY document_date DESC, id",
            (patient_id,),
        ) as cur:
            documents = _rows(await cur.fetchall())
        return {"procedures": procedures, "documents": documents}

    async def fact_catalog_rows(self, *, patient_id: str) -> list[dict]:
        async with self.db.execute(
            "SELECT code, MAX(name_en) AS name_en, MAX(name_sk) AS name_sk, "
            "MAX(category) AS category, COUNT(*) AS count, "
            "SUM(CASE WHEN verification = 'unverified' THEN 1 ELSE 0 END) AS unverified, "
            "MIN(effective_at) AS first_at, MAX(effective_at) AS last_at, "
            "MAX(label_original) AS label_example "
            "FROM fact_series_v WHERE patient_id = ? "
            "GROUP BY COALESCE(code, label_original) ORDER BY category, name_en",
            (patient_id,),
        ) as cur:
            return _rows(await cur.fetchall())

    async def fact_series_rows(
        self,
        *,
        patient_id: str,
        codes: list[str],
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> list[dict]:
        sql = (
            "SELECT s.*, d.title AS source_title, d.document_date AS source_date, "
            "d.source_url, COALESCE(o.code, d.institution) AS institution, "
            f"{_REVIEWED_BY_SQL} FROM fact_series_v s "
            "LEFT JOIN documents d ON d.id = s.source_document_id AND d.patient_id = s.patient_id "
            "LEFT JOIN organizations o ON o.id = d.organization_id "
            f"WHERE s.patient_id = ? AND s.code IN ({','.join('?' * len(codes))})"
        )
        params: list = [patient_id, *codes]
        if date_from:
            sql += " AND s.effective_at >= ?"
            params.append(date_from)
        if date_to:
            sql += " AND s.effective_at <= ?"
            params.append(date_to + "~")
        sql += " ORDER BY s.code, s.effective_at"
        async with self.db.execute(sql, tuple(params)) as cur:
            return _rows(await cur.fetchall())

    async def dedupe_fact_rows(self, *, patient_id: str, categories: list[str]) -> list[dict]:
        """Every active coded fact of these categories, as ``fact_series`` reads
        them, for the read-time dedupe of ``timeline`` (#802)."""
        if not categories:
            return []
        async with self.db.execute(
            "SELECT s.* FROM fact_series_v s WHERE s.patient_id = ? AND s.code IS NOT NULL "
            f"AND s.category IN ({','.join('?' * len(categories))}) "
            "ORDER BY s.code, s.effective_at, s.id",
            (patient_id, *categories),
        ) as cur:
            return _rows(await cur.fetchall())

    async def latest_fact_rows(self, *, patient_id: str) -> list[dict]:
        async with self.db.execute(
            "SELECT * FROM latest_fact_v WHERE patient_id = ? ORDER BY category, code",
            (patient_id,),
        ) as cur:
            return _newest_of_pairs(_rows(await cur.fetchall()))

    async def fact_names(
        self, *, patient_id: str, ids: list[int]
    ) -> dict[int, tuple[str, str, str, bool]]:
        """``{fact id: (name_sk, name_en, code, is_number)}`` of this patient's live
        facts; ``is_number``: the value is ``value_num``, not a printed text
        (the vocabulary names, else the printed label, which can hold the
        patient's name: a public page passes it through ``safe_title``).
        Patient-scoped in SQL: an id of another patient simply has no entry."""
        out: dict[int, tuple[str, str, str, bool]] = {}
        wanted = sorted({int(i) for i in ids if isinstance(i, int)})
        for start in range(0, len(wanted), 500):
            chunk = wanted[start : start + 500]
            marks = ",".join("?" * len(chunk))
            async with self.db.execute(
                "SELECT id, name_sk, name_en, code, "  # noqa: S608
                "COALESCE(value_text, '') = '' AND value_num IS NOT NULL FROM fact_series_v "
                f"WHERE patient_id = ? AND id IN ({marks})",
                (patient_id, *chunk),
            ) as cur:
                for row in await cur.fetchall():
                    out[int(row[0])] = (row[1] or "", row[2] or "", row[3] or "", bool(row[4]))
        return out

    async def trusted_fact_codes(
        self, *, patient_id: str, document_ids: list[int]
    ) -> dict[int, set[str]]:
        """Codes of each document's ACTIVE facts a rule parser accepted
        (``machine``) or a person confirmed (``verified`` / ``corrected``),
        by document id (#831). Unverified facts do not count. Patient-scoped
        in SQL: another patient's document simply has no codes."""
        out: dict[int, set[str]] = {int(i): set() for i in document_ids}
        ids = sorted(out)
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            marks = ",".join("?" * len(chunk))
            async with self.db.execute(
                "SELECT source_document_id, code FROM clinical_records "
                "WHERE patient_id = ? AND deleted_at IS NULL AND code IS NOT NULL "
                "AND verification IN ('machine', 'verified', 'corrected') "
                f"AND source_document_id IN ({marks})",
                (patient_id, *chunk),
            ) as cur:
                for row in await cur.fetchall():
                    out[int(row[0])].add(str(row[1]))
        return out

    async def active_fact_counts(
        self, *, patient_id: str, document_ids: list[int]
    ) -> dict[int, dict[str, int]]:
        """Per document the number of ACTIVE facts by verification (#883
        re-OCR compare: the order of the audit). Counts only, any extractor.
        Patient-scoped in SQL: another patient's document has no counts."""
        out: dict[int, dict[str, int]] = {int(i): {} for i in document_ids}
        ids = sorted(out)
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            marks = ",".join("?" * len(chunk))
            async with self.db.execute(
                "SELECT source_document_id, verification, COUNT(*) FROM clinical_records "
                "WHERE patient_id = ? AND deleted_at IS NULL "
                f"AND source_document_id IN ({marks}) "
                "GROUP BY source_document_id, verification",
                (patient_id, *chunk),
            ) as cur:
                for row in await cur.fetchall():
                    out[int(row[0])][str(row[1] or "unknown")] = int(row[2])
        return out

    async def facts_of_document(self, *, patient_id: str, document_id: int) -> list[dict]:
        async with self.db.execute(
            f"SELECT s.*, {_REVIEWED_BY_SQL} FROM fact_series_v s "
            "WHERE s.patient_id = ? AND s.source_document_id = ? ORDER BY s.page_number, s.id",
            (patient_id, document_id),
        ) as cur:
            return _rows(await cur.fetchall())

    async def encounter_row(self, *, patient_id: str, encounter_id: int) -> dict | None:
        return await self._one(
            "SELECT e.*, o.code AS organization_code, o.name AS organization_name, "
            "dp.code AS department_code, p.display_name AS practitioner_name "
            "FROM encounters e LEFT JOIN organizations o ON o.id = e.organization_id "
            "LEFT JOIN departments dp ON dp.id = e.department_id "
            "LEFT JOIN practitioners p ON p.id = e.practitioner_id AND p.patient_id = e.patient_id "
            "WHERE e.id = ? AND e.patient_id = ? AND e.deleted_at IS NULL",
            (encounter_id, patient_id),
        )

    async def encounter_documents(self, *, patient_id: str, encounter_id: int) -> list[dict]:
        async with self.db.execute(
            "SELECT id, title, filename, category, document_date, source_url FROM documents "
            "WHERE patient_id = ? AND encounter_id = ? AND deleted_at IS NULL ORDER BY id",
            (patient_id, encounter_id),
        ) as cur:
            return _rows(await cur.fetchall())

    async def people_and_places_rows(self, *, patient_id: str) -> dict:
        async with self.db.execute(
            "SELECT p.id, p.surname_token, p.display_name, o.code AS organization, "
            "dp.code AS department, COUNT(d.id) AS documents, MIN(d.document_date) AS first_at, "
            "MAX(d.document_date) AS last_at FROM practitioners p "
            "LEFT JOIN organizations o ON o.id = p.organization_id "
            "LEFT JOIN departments dp ON dp.id = p.department_id "
            "LEFT JOIN documents d ON d.practitioner_id = p.id AND d.patient_id = p.patient_id "
            "AND d.deleted_at IS NULL WHERE p.patient_id = ? GROUP BY p.id ORDER BY documents DESC",
            (patient_id,),
        ) as cur:
            people = _rows(await cur.fetchall())
        async with self.db.execute(
            "SELECT o.code, o.name, COUNT(d.id) AS documents, MIN(d.document_date) AS first_at, "
            "MAX(d.document_date) AS last_at FROM documents d "
            "JOIN organizations o ON o.id = d.organization_id "
            "WHERE d.patient_id = ? AND d.deleted_at IS NULL GROUP BY o.id ORDER BY documents DESC",
            (patient_id,),
        ) as cur:
            places = _rows(await cur.fetchall())
        return {"practitioners": people, "organizations": places}

    async def document_institution_counts(self, *, patient_id: str) -> dict[str, int]:
        """``{institution: documents}`` of one patient's active documents (the
        exact stored values, for the chat router's institution intent, #1020)."""
        async with self.db.execute(
            "SELECT institution, COUNT(*) AS n FROM documents "
            "WHERE patient_id = ? AND deleted_at IS NULL AND institution IS NOT NULL "
            "AND TRIM(institution) != '' GROUP BY institution ORDER BY n DESC",
            (patient_id,),
        ) as cur:
            return {r["institution"]: r["n"] for r in _rows(await cur.fetchall())}

    async def page_texts_like(
        self, *, patient_id: str, patterns: tuple[str, ...], limit: int = 50
    ) -> list[str]:
        """Page texts of one patient's active documents matching any SQL LIKE
        pattern (ASCII case-insensitive), at most ``limit``; the chat
        scorecard's data-driven expectations (#1020). Never logged."""
        if not patterns:
            return []
        likes = " OR ".join("dp.extracted_text LIKE ?" for _ in patterns)
        async with self.db.execute(
            "SELECT dp.extracted_text FROM document_pages dp "
            "JOIN documents d ON d.id = dp.document_id "
            f"WHERE d.patient_id = ? AND d.deleted_at IS NULL AND ({likes}) LIMIT ?",  # noqa: S608
            (patient_id, *patterns, limit),
        ) as cur:
            return [r["extracted_text"] or "" for r in _rows(await cur.fetchall())]

    async def document_days(self, *, patient_id: str) -> list[tuple[str, int]]:
        """``(document_date, id)`` of one patient's visible dated documents,
        oldest first (the chat's year inference and the nearest documents of
        a date not-found, #1020)."""
        from oncofiles.database._documents import HOLDING_VISIBLE_SQL

        async with self.db.execute(
            "SELECT document_date, id FROM documents WHERE patient_id = ? "
            f"AND deleted_at IS NULL AND document_date IS NOT NULL AND {HOLDING_VISIBLE_SQL} "
            "ORDER BY document_date, id",
            (patient_id,),
        ) as cur:
            return [(str(r["document_date"])[:10], r["id"]) for r in _rows(await cur.fetchall())]

    async def past_visit_rows(
        self, *, patient_id: str, before: str, limit: int = 200
    ) -> list[dict]:
        """Past ``encounter`` rows of ``timeline_v`` (planned and cancelled ones
        never count) on or before ``before``, newest first, each with the words
        that name its place: ``org_code``, ``org_name``, ``dept_code``,
        ``dept_name`` (same-patient encounter, shared organisation and
        department rows) and ``doc_institution`` (its source document's
        institution) (#1258 follow-up: the last visit of one department)."""
        sql = (
            f"SELECT t.*, {TIMELINE_ENCOUNTER_COLUMNS}, "
            "o.code AS org_code, o.name AS org_name, dp.code AS dept_code, "
            "dp.name AS dept_name, doc.institution AS doc_institution "
            "FROM timeline_v t "
            f"{TIMELINE_ENCOUNTER_JOIN} "
            "LEFT JOIN organizations o ON o.id = enc.organization_id "
            "LEFT JOIN departments dp ON dp.id = enc.department_id "
            "LEFT JOIN documents doc ON doc.id = t.source_document_id "
            "AND doc.patient_id = t.patient_id "
            "WHERE t.patient_id = ? AND t.kind = 'encounter' AND t.at IS NOT NULL "
            f"AND t.at <= ? AND {NOT_CANCELLED_SQL} ORDER BY t.at DESC LIMIT ?"
        )
        async with self.db.execute(sql, (patient_id, before + "~", limit)) as cur:
            rows = _rows(await cur.fetchall())
        for r in rows:
            calendar_extras(r)
        return rows

    async def visit_brief_documents(self, *, patient_id: str, window_start: str) -> list[dict]:
        """Visible documents of one patient dated on or after ``window_start``
        or received (``created_at``) on or after it, newest first (#1258), with
        the columns ``source_refs.build`` reads."""
        from oncofiles.database._documents import HOLDING_VISIBLE_SQL

        async with self.db.execute(
            "SELECT id, title, filename, category, document_date, created_at, gdrive_id, "
            "file_id, structured_metadata, institution FROM documents WHERE patient_id = ? "
            f"AND deleted_at IS NULL AND {HOLDING_VISIBLE_SQL} "
            "AND (document_date >= ? OR created_at >= ?) "
            "ORDER BY COALESCE(document_date, substr(created_at, 1, 10)) DESC, id DESC",
            (patient_id, window_start, window_start),
        ) as cur:
            return _rows(await cur.fetchall())

    async def outreach_signal_documents(self, *, patient_id: str, since: str) -> list[dict]:
        """#1175: visible documents of one patient received or dated after
        ``since`` (ISO day), with the place fields the outreach signals match
        (institution token, title, file name); newest first, bounded."""
        from oncofiles.database._documents import HOLDING_VISIBLE_SQL

        async with self.db.execute(
            "SELECT id, title, filename, institution, category, document_date, created_at "
            "FROM documents WHERE patient_id = ? AND deleted_at IS NULL "
            f"AND {HOLDING_VISIBLE_SQL} AND (document_date > ? OR created_at > ?) "
            "ORDER BY id DESC LIMIT 1000",
            (patient_id, since, since + "~"),
        ) as cur:
            return _rows(await cur.fetchall())

    async def curated_review_documents(self, *, patient_id: str) -> list[dict]:
        """One patient's live curated rows held for a person's review (the
        dashboard's ``review_needed``, decided by ``document_stage``), newest
        first, with the columns ``source_refs.build`` reads (#1258)."""
        from oncofiles import document_stage

        async with self.db.execute(
            "SELECT id, title, filename, category, document_date, gdrive_id, file_id, "
            "structured_metadata FROM documents WHERE patient_id = ? AND deleted_at IS NULL "
            "AND file_id LIKE 'gdrive:%' ORDER BY document_date DESC, id DESC",
            (patient_id,),
        ) as cur:
            rows = _rows(await cur.fetchall())
        return [
            r
            for r in rows
            if document_stage.attention_reason(
                file_id=r["file_id"], structured_metadata=r["structured_metadata"]
            )
            == document_stage.REASON_REVIEW_NEEDED
        ]

    async def timeline_days(self, *, patient_id: str) -> list[str]:
        """The distinct days of one patient's ``timeline_v`` rows (documents,
        visits incl. planned ones, treatments, facts), oldest first: the
        chat's year inference for a day asked without a year (#1020)."""
        async with self.db.execute(
            "SELECT DISTINCT substr(at, 1, 10) AS day FROM timeline_v "
            "WHERE patient_id = ? AND at IS NOT NULL ORDER BY day",
            (patient_id,),
        ) as cur:
            return [r["day"] for r in _rows(await cur.fetchall()) if r["day"]]

    async def document_event_dates(
        self, *, patient_id: str, date_from: str, date_to: str
    ) -> dict[int, list[str]]:
        """``{document id: [days]}``: documents of one patient whose facts were
        sampled (``clinical_records.occurred_at``) or whose non-planned
        encounters took place on a day in ``date_from`` … ``date_to``
        (inclusive, ISO days), whatever their document date (#1020: a lab
        sampled on day D in a report dated D+1). A printed range is dated at
        its end (``occurred_at``)."""
        sql = (
            "SELECT source_document_id AS doc, substr(occurred_at, 1, 10) AS day "
            "FROM clinical_records WHERE patient_id = ? AND deleted_at IS NULL "
            "AND source_document_id IS NOT NULL AND substr(occurred_at, 1, 10) BETWEEN ? AND ? "
            "UNION SELECT e.source_document_id, substr(e.start_at, 1, 10) FROM encounters e "
            "WHERE e.patient_id = ? AND e.deleted_at IS NULL AND e.source_document_id IS NOT NULL "
            "AND COALESCE(e.status, '') != 'planned' "
            "AND substr(e.start_at, 1, 10) BETWEEN ? AND ? "
            "UNION SELECT d.id, substr(e.start_at, 1, 10) FROM documents d "
            "JOIN encounters e ON e.id = d.encounter_id AND e.patient_id = d.patient_id "
            "WHERE d.patient_id = ? AND e.deleted_at IS NULL "
            "AND COALESCE(e.status, '') != 'planned' "
            "AND substr(e.start_at, 1, 10) BETWEEN ? AND ?"
        )
        window = (date_from, date_to)
        params = (patient_id, *window, patient_id, *window, patient_id, *window)
        out: dict[int, list[str]] = {}
        async with self.db.execute(sql, params) as cur:
            for r in _rows(await cur.fetchall()):
                if isinstance(r["doc"], int) and r["day"]:
                    out.setdefault(r["doc"], []).append(r["day"])
        return {k: sorted(set(v)) for k, v in out.items()}

    async def document_category_counts(self, *, patient_id: str) -> dict:
        async with self.db.execute(
            "SELECT category, COUNT(*) AS n, MIN(document_date) AS first_at, "
            "MAX(document_date) AS last_at FROM documents "
            "WHERE patient_id = ? AND deleted_at IS NULL GROUP BY category ORDER BY n DESC",
            (patient_id,),
        ) as cur:
            return {r["category"]: dict(r) for r in _rows(await cur.fetchall())}

    async def document_row(self, *, patient_id: str, document_id: int) -> dict | None:
        return await self._one(
            "SELECT d.id, d.title, d.filename, d.category, d.document_date, d.institution, "
            "d.ai_summary, d.source_url, d.encounter_id, d.mime_type, d.structured_metadata, "
            "o.code AS organization, dp.code AS department, p.display_name AS practitioner "
            "FROM documents d LEFT JOIN organizations o ON o.id = d.organization_id "
            "LEFT JOIN departments dp ON dp.id = d.department_id "
            "LEFT JOIN practitioners p ON p.id = d.practitioner_id AND p.patient_id = d.patient_id "
            "WHERE d.id = ? AND d.patient_id = ? AND d.deleted_at IS NULL",
            (document_id, patient_id),
        )

    async def latest_any_rows(self, *, patient_id: str) -> list[dict]:
        """Newest value per code, whatever its verification (shown with it).

        #1554: a row an assistant entered (``assistant:`` family) is never the
        newest value of a code, confirmed or not: it is left out of the row and
        of the MAX, so a later typed value never hides the newest printed one
        (it stays visible, labelled, in ``fact_series`` and the clinical
        records list)."""
        not_assistant = f"COALESCE({{}}.extracted_by, '') NOT LIKE '{ASSISTANT_FAMILY}%'"
        async with self.db.execute(
            "SELECT s.* FROM fact_series_v s WHERE s.patient_id = ? AND s.code IS NOT NULL "
            f"AND {not_assistant.format('s')} "
            "AND s.effective_at = (SELECT MAX(s2.effective_at) FROM fact_series_v s2 "
            "WHERE s2.patient_id = s.patient_id AND s2.code = s.code "
            f"AND {not_assistant.format('s2')}) "
            "ORDER BY s.category, s.code",
            (patient_id,),
        ) as cur:
            return _newest_of_pairs(_rows(await cur.fetchall()))

    # ── dashboard feed (#726) ─────────────────────────────────────────

    async def feed_fact_rows(
        self, *, patient_id: str, categories: list[str], since_day: str | None = None
    ) -> list[dict]:
        """Active dated facts of the given categories, without evidence.

        A fact whose source document was soft-deleted (the file left the
        patient's folder) is left out, so every fact has its document.
        """
        if not categories:
            return []
        sql = (
            "SELECT s.id, s.code, s.category, s.label_original, s.effective_at, s.value_num, "
            "s.value_text, s.unit, s.value_canonical, s.unit_canonical, s.ref_range_low, "
            "s.ref_range_high, s.flag, s.verification, s.source_document_id, s.page_number, "
            "s.metadata_json, f.fhir_id, f.extracted_by, f.updated_by, "
            "COALESCE(o.code, d.institution) AS institution FROM fact_series_v s "
            "JOIN clinical_records f ON f.id = s.id AND f.patient_id = s.patient_id "
            "LEFT JOIN documents d ON d.id = s.source_document_id AND d.patient_id = s.patient_id "
            "LEFT JOIN organizations o ON o.id = d.organization_id "
            "WHERE s.patient_id = ? AND s.effective_at IS NOT NULL "
            "AND (s.source_document_id IS NULL OR (d.id IS NOT NULL AND d.deleted_at IS NULL)) "
            f"AND s.category IN ({','.join('?' * len(categories))})"
        )
        params: list = [patient_id, *categories]
        if since_day:
            sql += " AND s.effective_at >= ?"
            params.append(since_day)
        async with self.db.execute(sql, tuple(params)) as cur:
            return _rows(await cur.fetchall())

    async def effective_fact_ids(
        self, *, patient_id: str, document_ids: list[int | None], for_lookup: bool = False
    ) -> dict[int, str]:
        """Row id → stable fact id for every active fact of these documents
        (stored ``fhir_id``, else computed as the insert path would).
        ``for_lookup`` leaves out the computed ids that are not safe to find a
        fact by (``fact_identity.rows_with_own_key``)."""
        ids = sorted({d for d in document_ids if d is not None})
        clauses = []
        params: list = [patient_id]
        if ids:
            clauses.append(f"source_document_id IN ({','.join('?' * len(ids))})")
            params += ids
        if None in document_ids:
            clauses.append("source_document_id IS NULL")
        if not clauses:
            return {}
        async with self.db.execute(
            "SELECT id, source_document_id, code, param, occurred_at, page_number, evidence, "
            "metadata_json, verification, fhir_id FROM clinical_records "
            f"WHERE patient_id = ? AND deleted_at IS NULL AND ({' OR '.join(clauses)}) "
            "ORDER BY id",
            tuple(params),
        ) as cur:
            rows = _rows(await cur.fetchall())
        by_doc: dict[int | None, list[dict]] = {}
        for r in rows:
            by_doc.setdefault(r["source_document_id"], []).append(r)
        out: dict[int, str] = {}
        for doc_id, group in by_doc.items():
            ids = fact_identity.ids_for_rows(patient_id, doc_id, group)
            if for_lookup:
                own = fact_identity.rows_with_own_key(patient_id, doc_id, group)
                ids = {r["id"]: ids[r["id"]] for r in group if r["fhir_id"] or r["id"] in own}
            out.update(ids)
        return out

    async def feed_documents(self, *, patient_id: str, document_ids: list[int]) -> list[dict]:
        if not document_ids:
            return []
        async with self.db.execute(
            "SELECT d.id, COALESCE(d.title, d.filename) AS title, d.document_date, d.category, "
            "COALESCE(o.code, d.institution) AS institution, d.gdrive_id, d.source_url, "
            "d.file_id FROM documents d LEFT JOIN organizations o ON o.id = d.organization_id "
            f"WHERE d.patient_id = ? AND d.deleted_at IS NULL "
            f"AND d.id IN ({','.join('?' * len(document_ids))}) ORDER BY d.id",
            (patient_id, *document_ids),
        ) as cur:
            return _rows(await cur.fetchall())

    # ── imaging examinations (#1104) ──────────────────────────────────

    async def imaging_exam_rows(self, *, patient_id: str) -> dict[str, list[dict]]:
        """Every active imaging fact and imaging procedure of one patient that
        names an examination (``metadata.examination_key``, llm-clinical-v13),
        with its document's category and date: the input of the read-time
        ranking (``imaging_exams.rank``). A row of a soft-deleted document is
        left out. The metadata filter is a plain LIKE (a malformed metadata
        text never fails the query); the caller parses it."""
        doc_ok = "(x.source_document_id IS NULL OR (d.id IS NOT NULL AND d.deleted_at IS NULL))"
        async with self.db.execute(
            "SELECT x.id, x.code, x.param AS label_original, x.occurred_at AS effective_at, "
            "x.value_num, x.value_text, COALESCE(x.value_canonical, x.value_num) AS "
            "value_canonical, x.unit, x.verification, x.source_document_id, x.page_number, "
            "x.metadata_json, x.extracted_by, x.fhir_id, d.category AS document_category, "
            "d.document_date FROM clinical_records x "
            "LEFT JOIN documents d ON d.id = x.source_document_id AND d.patient_id = x.patient_id "
            "WHERE x.patient_id = ? AND x.deleted_at IS NULL AND x.record_type = 'imaging' "
            f"AND x.metadata_json LIKE '%\"examination_key\"%' AND {doc_ok} ORDER BY x.id",
            (patient_id,),
        ) as cur:
            facts = _rows(await cur.fetchall())
        async with self.db.execute(
            "SELECT x.id, x.printed_text, x.performed_at AS effective_at, x.verification, "
            "x.source_document_id, x.page_number, x.metadata_json, x.extracted_by, "
            "d.category AS document_category, d.document_date FROM procedures x "
            "LEFT JOIN documents d ON d.id = x.source_document_id AND d.patient_id = x.patient_id "
            "WHERE x.patient_id = ? AND x.deleted_at IS NULL AND x.kind = 'imaging' "
            f"AND x.metadata_json LIKE '%\"examination_key\"%' AND {doc_ok} ORDER BY x.id",
            (patient_id,),
        ) as cur:
            procedures = _rows(await cur.fetchall())
        return {"facts": facts, "procedures": procedures}

    async def imaging_rows_without_examination(self, *, patient_id: str) -> int:
        """How many active imaging facts of one patient name no examination
        (read before llm-clinical-v13, or without a printed examination)."""
        async with self.db.execute(
            "SELECT COUNT(*) FROM clinical_records x "
            "LEFT JOIN documents d ON d.id = x.source_document_id AND d.patient_id = x.patient_id "
            "WHERE x.patient_id = ? AND x.deleted_at IS NULL AND x.record_type = 'imaging' "
            "AND (x.metadata_json IS NULL OR x.metadata_json NOT LIKE '%\"examination_key\"%') "
            "AND (x.source_document_id IS NULL OR (d.id IS NOT NULL AND d.deleted_at IS NULL))",
            (patient_id,),
        ) as cur:
            row = await cur.fetchone()
        return int(row[0] or 0)

    async def imaging_rows_without_examination_breakdown(self, *, patient_id: str) -> dict:
        """Counts only (#1147): the imaging facts without an examination by
        ``code`` and by extractor version (``extracted_by`` before the "/"; the
        model name is left out), so a reader sees whether they are pre-#1104
        rows or rows the extractor could not tie to an examination."""
        by_code: dict[str, int] = {}
        by_extractor: dict[str, int] = {}
        async with self.db.execute(
            "SELECT x.code, x.extracted_by, COUNT(*) FROM clinical_records x "
            "LEFT JOIN documents d ON d.id = x.source_document_id AND d.patient_id = x.patient_id "
            "WHERE x.patient_id = ? AND x.deleted_at IS NULL AND x.record_type = 'imaging' "
            "AND (x.metadata_json IS NULL OR x.metadata_json NOT LIKE '%\"examination_key\"%') "
            "AND (x.source_document_id IS NULL OR (d.id IS NOT NULL AND d.deleted_at IS NULL)) "
            "GROUP BY x.code, x.extracted_by",
            (patient_id,),
        ) as cur:
            for code, extracted_by, n in await cur.fetchall():
                code_key = code or "uncoded"
                version = str(extracted_by or "").split("/", 1)[0] or "unknown"
                by_code[code_key] = by_code.get(code_key, 0) + int(n or 0)
                by_extractor[version] = by_extractor.get(version, 0) + int(n or 0)
        return {
            "by_code": dict(sorted(by_code.items())),
            "by_extractor": dict(sorted(by_extractor.items())),
        }

    # ── source references (#1051) ─────────────────────────────────────

    async def source_document_rows(self, *, patient_id: str, document_ids: list[int]) -> list[dict]:
        """The columns ``source_refs.build`` reads, for THIS patient's live
        documents (a foreign, unknown or soft-deleted id is missing)."""
        ids = sorted({int(d) for d in document_ids if d is not None})
        out: list[dict] = []
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            async with self.db.execute(
                "SELECT id, title, filename, category, document_date, gdrive_id, file_id, "
                "structured_metadata FROM documents WHERE patient_id = ? AND deleted_at IS NULL "
                f"AND id IN ({','.join('?' * len(chunk))}) ORDER BY id",
                (patient_id, *chunk),
            ) as cur:
                out += _rows(await cur.fetchall())
        return out

    async def fact_ids_for_rows(self, *, patient_id: str, row_ids: list[int]) -> dict[int, str]:
        """Row id → stable fact id (stored ``fhir_id``, else computed as the
        insert path would, ``effective_fact_ids``) of THIS patient's active
        facts; a foreign or unknown row id is missing."""
        ids = sorted({int(i) for i in row_ids if isinstance(i, int) and not isinstance(i, bool)})
        stored: dict[int, str] = {}
        missing_docs: set[int | None] = set()
        wanted: set[int] = set()
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            async with self.db.execute(
                "SELECT id, fhir_id, source_document_id FROM clinical_records "
                "WHERE patient_id = ? AND deleted_at IS NULL "
                f"AND id IN ({','.join('?' * len(chunk))})",
                (patient_id, *chunk),
            ) as cur:
                for r in _rows(await cur.fetchall()):
                    if r["fhir_id"]:
                        stored[r["id"]] = r["fhir_id"]
                    else:
                        wanted.add(r["id"])
                        missing_docs.add(r["source_document_id"])
        if wanted:
            computed = await self.effective_fact_ids(
                patient_id=patient_id, document_ids=list(missing_docs)
            )
            stored.update({rid: computed[rid] for rid in wanted if rid in computed})
        return stored

    async def fact_code_local_codes(self) -> dict[str, dict[str, str]]:
        """Our code → {local system: the institution's abbreviation} (shared
        vocabulary in ``codings``, migration 081)."""
        async with self.db.execute(
            "SELECT owner_id, system, code FROM codings WHERE owner_type = 'fact_code' "
            "AND patient_id IS NULL AND deleted_at IS NULL AND system LIKE ? ORDER BY id",
            (LOCAL_CODE_SYSTEM_PREFIX + "%",),
        ) as cur:
            rows = _rows(await cur.fetchall())
        out: dict[str, dict[str, str]] = {}
        for r in rows:
            out.setdefault(r["owner_id"], {}).setdefault(r["system"], r["code"])
        return out

    async def has_coded_facts(self, *, patient_id: str, categories: list[str]) -> bool:
        """Whether the facts model holds coded document values of these
        categories. Device values (#1304) do not count: a patient with only a
        connected scale keeps the legacy lab readers' ``lab_values`` table."""
        row = await self._one(
            "SELECT 1 AS ok FROM clinical_records WHERE patient_id = ? AND deleted_at IS NULL "
            f"AND code IS NOT NULL AND record_type IN ({','.join('?' * len(categories))}) "
            f"AND COALESCE(extracted_by, '') NOT LIKE '{DEVICE_FAMILY}%' LIMIT 1",
            (patient_id, *categories),
        )
        return row is not None

    async def fact_days(self, *, patient_id: str, categories: list[str]) -> list[str]:
        """Distinct days with coded facts of these categories, newest first."""
        async with self.db.execute(
            "SELECT DISTINCT substr(effective_at, 1, 10) AS day FROM fact_series_v "
            "WHERE patient_id = ? AND code IS NOT NULL AND effective_at IS NOT NULL "
            f"AND category IN ({','.join('?' * len(categories))}) ORDER BY day DESC",
            (patient_id, *categories),
        ) as cur:
            return [r["day"] for r in _rows(await cur.fetchall())]

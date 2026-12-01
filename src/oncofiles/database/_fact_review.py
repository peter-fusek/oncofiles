"""Fact review journal: the Drive outbox and the re-index restore (#1052).

* ``fact_review_outbox`` (migration 110) holds one row per review that still
  has to reach (or reached) the curated sidecar. Rows end ``written`` or
  ``failed``; nothing is ever deleted (#734). Every helper takes a
  keyword-only ``patient_id`` and filters on it in SQL.
* :meth:`apply_fact_review_journal` restores a document's journaled reviews
  onto its active facts after a (re-)extraction: the sidecar journal merged
  with the document's pending outbox entries, the newer ``at`` per fact wins.
  It goes through the ordinary review helpers (``verify_fact`` /
  ``unverify_fact`` / ``correct_fact``), so a restore leaves the same audit
  and provenance rows as a person's review (agent ``journal:<by>``). These
  helpers never enqueue anything themselves (only the MCP tools do), so a
  restore never writes Drive.
"""

from __future__ import annotations

import json
import logging

from ._base import DatabaseBase
from ._tenant import require_patient_id

logger = logging.getLogger(__name__)

FACT_REVIEW_OUTBOX_STATES = ("pending", "written", "failed")
# Failed Drive attempts before a row ends ``failed`` (it stays readable; the
# backfill can enqueue the review again).
FACT_REVIEW_MAX_ATTEMPTS = 8
_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
RESTORE_REASON = "restored from the Drive fact review journal (#1052)"


def _rows(rows) -> list[dict]:
    return [dict(r) for r in rows]


def _at(value) -> str:
    """A DB instant comparable with a journal ``at`` (``YYYY-MM-DDTHH:MM:SSZ``)."""
    v = str(value or "").strip().replace(" ", "T")
    return v[:19] + "Z" if len(v) >= 19 else ""


class FactReviewMixin(DatabaseBase):
    # ── outbox ────────────────────────────────────────────────────────

    async def enqueue_fact_review(self, *, patient_id: str, document_id: int, entry: dict) -> int:
        """Queue one journal entry for the sidecar of ``document_id``."""
        require_patient_id(patient_id)
        cur = await self.db.execute(
            "INSERT INTO fact_review_outbox (patient_id, source_document_id, entry_json, state, "
            "attempts) SELECT ?, id, ?, 'pending', 0 FROM documents "
            "WHERE id = ? AND patient_id = ?",
            (patient_id, json.dumps(entry, ensure_ascii=True), document_id, patient_id),
        )
        await self.db.commit()
        if not cur.rowcount:
            raise ValueError("document not found for this patient")
        return cur.lastrowid

    async def pending_fact_reviews(
        self, *, patient_id: str, document_id: int | None = None
    ) -> list[dict]:
        """Pending outbox rows (oldest first), entry decoded under ``entry``."""
        sql = (
            "SELECT id, source_document_id, entry_json, attempts FROM fact_review_outbox "
            "WHERE patient_id = ? AND state = 'pending'"
        )
        params: tuple = (patient_id,)
        if document_id is not None:
            sql += " AND source_document_id = ?"
            params += (document_id,)
        async with self.db.execute(sql + " ORDER BY id", params) as cur:
            rows = _rows(await cur.fetchall())
        for r in rows:
            try:
                r["entry"] = json.loads(r.pop("entry_json") or "{}")
            except ValueError:
                r["entry"] = {}
        return rows

    async def fact_review_entries(
        self, *, patient_id: str, states: tuple[str, ...], document_id: int | None = None
    ) -> list[dict]:
        """``(source_document_id, entry)`` of the patient's outbox rows in ``states``."""
        marks = ", ".join("?" for _ in states)
        sql = (
            "SELECT source_document_id, entry_json FROM fact_review_outbox "
            f"WHERE patient_id = ? AND state IN ({marks})"
        )
        params: tuple = (patient_id, *states)
        if document_id is not None:
            sql += " AND source_document_id = ?"
            params += (document_id,)
        async with self.db.execute(sql + " ORDER BY id", params) as cur:
            rows = _rows(await cur.fetchall())
        out = []
        for r in rows:
            try:
                out.append({"document_id": r["source_document_id"],
                            "entry": json.loads(r["entry_json"] or "{}")})  # fmt: skip
            except ValueError:
                continue
        return out

    async def fact_review_outbox_state(self, row_id: int, *, patient_id: str) -> str | None:
        async with self.db.execute(
            "SELECT state FROM fact_review_outbox WHERE id = ? AND patient_id = ?",
            (row_id, patient_id),
        ) as cur:
            row = await cur.fetchone()
        return row[0] if row else None

    async def mark_fact_reviews_written(self, ids: list[int], *, patient_id: str) -> None:
        for row_id in ids:
            await self.db.execute(
                f"UPDATE fact_review_outbox SET state = 'written', written_at = {_NOW}, "
                f"updated_at = {_NOW}, error = NULL "
                "WHERE id = ? AND patient_id = ? AND state = 'pending'",
                (row_id, patient_id),
            )
        await self.db.commit()

    async def mark_fact_reviews_failed(
        self, ids: list[int], *, patient_id: str, error: str, permanent: bool = False
    ) -> None:
        """One failed attempt (``permanent``: the row can never be written).
        Returns how many rows ended ``failed``; each such end is logged as a
        WARNING with its code (counts and codes only)."""
        for row_id in ids:
            await self.db.execute(
                "UPDATE fact_review_outbox SET attempts = attempts + 1, error = ?, "
                f"updated_at = {_NOW}, state = CASE WHEN ? OR attempts + 1 >= ? "
                "THEN 'failed' ELSE 'pending' END "
                "WHERE id = ? AND patient_id = ? AND state = 'pending'",
                (error[:80], 1 if permanent else 0, FACT_REVIEW_MAX_ATTEMPTS, row_id, patient_id),
            )
        await self.db.commit()
        if not ids:
            return 0
        marks = ", ".join("?" for _ in ids)
        async with self.db.execute(
            f"SELECT COUNT(*) FROM fact_review_outbox WHERE id IN ({marks}) "
            "AND patient_id = ? AND state = 'failed'",
            (*ids, patient_id),
        ) as cur:
            ended = int((await cur.fetchone())[0])
        if ended:
            logger.warning(
                "fact review outbox: %d row(s) of patient %s ended failed (code=%s)",
                ended, patient_id[:8], error[:80],
            )  # fmt: skip
        return ended

    async def patients_with_pending_fact_reviews(self) -> list[str]:
        async with self.db.execute(
            "SELECT DISTINCT patient_id FROM fact_review_outbox WHERE state = 'pending' "
            "ORDER BY patient_id"
        ) as cur:
            return [r[0] for r in await cur.fetchall()]

    async def fact_review_outbox_counts(self, *, patient_id: str) -> dict[str, int]:
        async with self.db.execute(
            "SELECT state, COUNT(*) FROM fact_review_outbox WHERE patient_id = ? GROUP BY state",
            (patient_id,),
        ) as cur:
            return {r[0]: int(r[1]) for r in await cur.fetchall()}

    async def fact_review_outbox_overview(self) -> dict:
        """Operator ``/readiness`` (#1052): counts per state over all patients,
        the age of the oldest pending row, the rows refused because a
        hand-edited journal line is unreadable, and ``not_journalable``: the
        verified / corrected facts on curated text notes, whose review cannot
        be journaled into Drive (#1073 G1). Counts only, never an id."""
        async with self.db.execute(
            "SELECT state, COUNT(*), MIN(created_at) FROM fact_review_outbox GROUP BY state"
        ) as cur:
            rows = await cur.fetchall()
        out: dict = {"pending": 0, "written": 0, "failed": 0, "oldest_pending_age_s": None}
        for state, n, oldest in rows:
            out[state] = int(n)
            if state == "pending" and oldest:
                from datetime import UTC, datetime

                try:
                    t = datetime.fromisoformat(str(oldest).replace("Z", "+00:00"))
                    out["oldest_pending_age_s"] = int((datetime.now(UTC) - t).total_seconds())
                except ValueError:
                    pass
        async with self.db.execute(
            "SELECT COUNT(*) FROM fact_review_outbox WHERE state = 'failed' "
            "AND error = 'journal_unreadable'"
        ) as cur:
            out["journal_unreadable"] = int((await cur.fetchone())[0])
        # #1073 G1: reviewed facts on curated text notes (no sidecar, so the
        # review lives in the DB only; an original is never written)
        async with self.db.execute(
            "SELECT COUNT(*) FROM clinical_records c JOIN documents d "
            "ON d.id = c.source_document_id AND d.patient_id = c.patient_id "
            "WHERE c.deleted_at IS NULL AND c.verification IN ('verified', 'corrected') "
            "AND d.deleted_at IS NULL AND d.file_id LIKE 'gdrive:%' "
            "AND json_valid(d.structured_metadata) "
            "AND json_extract(d.structured_metadata, '$.text_source') = 1"
        ) as cur:
            out["not_journalable"] = int((await cur.fetchone())[0])
        return out

    async def reviewed_curated_facts(self, *, patient_id: str) -> list[dict]:
        """Active verified / corrected facts on the patient's curated mirror rows
        (``gdrive:`` documents), for the backfill. Ids, codes and values only."""
        async with self.db.execute(
            "SELECT c.id, c.fhir_id, c.code, c.occurred_at, c.value_num, c.value_text, c.unit, "
            "c.verification, c.metadata_json, c.updated_at, c.updated_by, c.extracted_by, "
            "c.source_document_id FROM clinical_records c JOIN documents d "
            "ON d.id = c.source_document_id AND d.patient_id = c.patient_id "
            "WHERE c.patient_id = ? AND c.deleted_at IS NULL AND d.deleted_at IS NULL "
            "AND c.verification IN ('verified', 'corrected') AND d.file_id LIKE 'gdrive:%' "
            "ORDER BY c.source_document_id, c.id",
            (patient_id,),
        ) as cur:
            return _rows(await cur.fetchall())

    async def original_fact_day(self, fact: dict, *, patient_id: str) -> str | None:
        """The day of the first version of a (corrected) fact: follows
        ``metadata.corrected_from`` back over this patient's rows."""
        row, seen = fact, set()
        for _ in range(20):
            try:
                prev = json.loads(row.get("metadata_json") or "{}").get("corrected_from")
            except (TypeError, ValueError, AttributeError):
                prev = None
            prev_id = prev.get("fact_id") if isinstance(prev, dict) else None
            if not isinstance(prev_id, int) or prev_id in seen:
                break
            seen.add(prev_id)
            async with self.db.execute(
                "SELECT id, occurred_at, metadata_json FROM clinical_records "
                "WHERE id = ? AND patient_id = ?",
                (prev_id, patient_id),
            ) as cur:
                found = await cur.fetchone()
            if found is None:
                break
            row = dict(found)
        return (row.get("occurred_at") or "")[:10] or None

    # ── restore on (re-)extraction ────────────────────────────────────

    async def stored_fact_review_journal(self, *, patient_id: str, document_id: int) -> list:
        """The journal the last index read from the document's sidecar
        (``structured_metadata.curated.fact_review``), [] when none."""
        async with self.db.execute(
            "SELECT structured_metadata FROM documents WHERE id = ? AND patient_id = ?",
            (document_id, patient_id),
        ) as cur:
            row = await cur.fetchone()
        try:
            meta = json.loads((row[0] if row else None) or "{}")
        except (TypeError, ValueError):
            return []
        curated = meta.get("curated") if isinstance(meta, dict) else None
        out = curated.get("fact_review") if isinstance(curated, dict) else None
        return out if isinstance(out, list) else []

    async def apply_fact_review_journal(
        self, *, patient_id: str, document_id: int, journal: list | None = None
    ) -> dict:
        """Restore journaled reviews onto the document's active facts (#1052).

        ``journal``: the sidecar entries (None = the ones the last index stored
        for the document, which may be older than the outbox). EVERY outbox
        row of the document is merged in (pending, written and failed: each is
        a review the DB made, possibly newer than the stored or sidecar
        journal), and per fact the newest ``at`` wins:

        * the fact is matched by ``fhir_id`` within the entry's writer family,
          else by code + day when exactly one active fact of THAT family has
          them (a fallback never lands on another family's row);
        * a human-reviewed row (verified / corrected) whose last change is
          NEWER than the entry is kept (the DB wins; its own entry is in the
          outbox);
        * ``verified`` on a machine / unverified row → verified, but only when
          the row still holds the value and unit the person checked
          (``fact_review_journal.holds_value``); a changed value (a re-OCR, a
          new parser) is left unverified and counted ``value_changed``;
          ``unverified`` on a verified row → back to its earlier state;
          ``corrected`` → a corrected version with the journaled value, unit
          and date, unless the row already holds exactly that correction.

        Returns counts only. Never writes Drive, never enqueues.
        """
        from oncofiles.curated import fact_review_journal as fj

        if journal is None:
            journal = await self.stored_fact_review_journal(
                patient_id=patient_id, document_id=document_id
            )
        outbox = await self.fact_review_entries(
            patient_id=patient_id, states=FACT_REVIEW_OUTBOX_STATES, document_id=document_id
        )
        queued = [r["entry"] for r in outbox]
        latest = fj.latest_by_fact(list(journal or []) + queued)
        counts = {"verified": 0, "unverified": 0, "corrected": 0, "kept_newer": 0,
                  "unmatched": 0, "unchanged": 0, "value_changed": 0}  # fmt: skip
        if not latest:
            return counts
        async with self.db.execute(
            "SELECT * FROM clinical_records WHERE patient_id = ? AND source_document_id = ? "
            "AND deleted_at IS NULL ORDER BY id",
            (patient_id, document_id),
        ) as cur:
            rows = _rows(await cur.fetchall())
        ids = await self.effective_fact_ids(patient_id=patient_id, document_ids=[document_id])
        by_fid: dict[tuple, dict] = {}
        by_key: dict[tuple, list[dict]] = {}
        for r in rows:
            fam = fj.family_of(r.get("extracted_by"))
            fid = r.get("fhir_id") or ids.get(r["id"])
            if fid:
                by_fid.setdefault((fam, fid), r)
            day = (r.get("occurred_at") or "")[:10]
            by_key.setdefault((fam, r.get("code"), day), []).append(r)
        for e in latest.values():
            fam = e.get("family") or "rule"
            row = by_fid.get((fam, e["fact_id"]))
            if row is None and e.get("code") and e.get("day"):
                cands = by_key.get((fam, e["code"], e["day"])) or []
                row = cands[0] if len(cands) == 1 else None
            if row is None:
                counts["unmatched"] += 1
                continue
            state = row["verification"]
            agent = f"journal:{e['by']}"
            if state in ("verified", "corrected") and _at(row.get("updated_at")) > e["at"]:
                counts["kept_newer"] += 1
                continue
            try:
                if e["action"] == "verified":
                    if state in ("machine", "unverified") and not fj.holds_value(row, e):
                        counts["value_changed"] += 1  # nobody checked this value
                    elif state in ("machine", "unverified"):
                        await self.verify_fact(row["id"], patient_id=patient_id,
                                               agent_user=agent, note=RESTORE_REASON)  # fmt: skip
                        counts["verified"] += 1
                    else:
                        counts["unchanged"] += 1
                elif e["action"] == "unverified":
                    if state == "verified":
                        await self.unverify_fact(row["id"], patient_id=patient_id,
                                                 agent_user=agent, note=RESTORE_REASON)  # fmt: skip
                        counts["unverified"] += 1
                    else:
                        counts["unchanged"] += 1
                elif _holds_correction(row, e):
                    counts["unchanged"] += 1
                else:
                    await self.correct_fact(
                        row["id"], patient_id=patient_id, agent_user=agent,
                        reason=RESTORE_REASON, value_num=e.get("value_num"),
                        value_text=e.get("value_text"), unit=e.get("unit"),
                        occurred_at=e.get("occurred_at"),
                    )  # fmt: skip
                    counts["corrected"] += 1
            except ValueError as exc:  # e.g. an old all-rows fhir index
                logger.warning("fact review journal: document_id=%s restore refused (%s)",
                               document_id, type(exc).__name__)  # fmt: skip
                counts["unchanged"] += 1
        if any(counts[k] for k in ("verified", "unverified", "corrected")):
            logger.info("fact review journal: document_id=%s restored %s", document_id, counts)
        return counts


def _holds_correction(row: dict, e: dict) -> bool:
    """Does an active corrected row already carry exactly the journaled correction?"""
    from oncofiles.curated import fact_review_journal as fj

    if row.get("verification") != "corrected":
        return False
    if ("value_num" in e or "value_text" in e or "unit" in e) and not fj.holds_value(row, e):
        return False
    return not ("occurred_at" in e and row.get("occurred_at") != e["occurred_at"])

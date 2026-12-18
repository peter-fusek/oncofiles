"""A person's decisions on lesion links across imaging examinations (#1102).

The links are computed at read time (``oncofiles.lesion_links``); this table
(migration 114) keeps the confirm / reject decision per link with the two
lesions' printed identity keys, so a confirmed link can be rebuilt while both
lesions exist. A new decision soft-deletes the earlier decisions on the same
link; nothing is ever deleted (#734). Every helper takes a keyword-only
``patient_id`` and filters on it in SQL; a decision is recorded only when
both source documents belong to that patient.
"""

from __future__ import annotations

import json
import logging

from oncofiles.lesion_links import DECISIONS as LESION_LINK_DECISIONS
from oncofiles.lesion_links import RULES as LESION_LINK_RULES

from ._base import DatabaseBase

_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
logger = logging.getLogger(__name__)


class LesionLinksMixin(DatabaseBase):
    async def lesion_link_reviews(self, *, patient_id: str) -> list[dict]:
        """Active decisions of one patient, oldest first."""
        async with self.db.execute(
            "SELECT id, link_uuid, earlier_key, later_key, earlier_fact_uuid, later_fact_uuid, "
            "earlier_document_id, later_document_id, decision, proposed_as, match_reason, "
            "decided_by, created_at FROM lesion_link_reviews WHERE patient_id = ? "
            "AND deleted_at IS NULL "
            "ORDER BY id",
            (patient_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def record_lesion_link_review(
        self,
        *,
        patient_id: str,
        link_uuid: str,
        earlier_key: str,
        later_key: str,
        earlier_fact_uuid: str | None,
        later_fact_uuid: str | None,
        earlier_document_id: int,
        later_document_id: int,
        decision: str,
        proposed_as: str,
        match_reason: str | None,
        decided_by: str,
        supersede_ids: list[int] | tuple = (),
    ) -> int:
        """Store one decision. The earlier active decisions of this link (same
        ``link_uuid``, plus ``supersede_ids``: decisions the read side applied
        to it under another id) are soft-deleted in the same transaction.
        Raises ``ValueError`` for an unknown code, a missing key or a document
        that is not this patient's."""
        if decision not in LESION_LINK_DECISIONS or proposed_as not in LESION_LINK_RULES:
            raise ValueError("unknown lesion link decision or rule")
        if not patient_id or not link_uuid or not earlier_key or not later_key:
            raise ValueError("patient_id, link_uuid and both lesion keys are required")
        async with self.db.execute(
            "SELECT COUNT(*) FROM documents WHERE patient_id = ? AND id IN (?, ?)",
            (patient_id, earlier_document_id, later_document_id),
        ) as cur:
            (owned,) = await cur.fetchone()
        if owned != len({earlier_document_id, later_document_id}):
            raise ValueError("link ends must both belong to the same patient")
        ids = [int(i) for i in supersede_ids if isinstance(i, int)]
        try:
            await self.db.execute(
                f"UPDATE lesion_link_reviews SET deleted_at = {_NOW}, deleted_by = ? "
                "WHERE patient_id = ? AND deleted_at IS NULL AND (link_uuid = ? "
                f"OR id IN ({','.join('?' * len(ids)) or 'NULL'}))",
                (decided_by, patient_id, link_uuid, *ids),
            )
            cur = await self.db.execute(
                "INSERT INTO lesion_link_reviews (patient_id, link_uuid, earlier_key, later_key, "
                "earlier_fact_uuid, later_fact_uuid, earlier_document_id, later_document_id, "
                "decision, proposed_as, match_reason, decided_by) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (patient_id, link_uuid, earlier_key, later_key, earlier_fact_uuid,
                 later_fact_uuid, earlier_document_id, later_document_id, decision,
                 proposed_as, match_reason, decided_by),
            )  # fmt: skip
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return cur.lastrowid

    async def lesion_link_review_row(self, review_id: int, *, patient_id: str) -> dict | None:
        """One decision row of this patient (any state), or None."""
        async with self.db.execute(
            "SELECT id, link_uuid, earlier_key, later_key, decision, proposed_as, match_reason, "
            "later_document_id, created_at FROM lesion_link_reviews "
            "WHERE id = ? AND patient_id = ?",
            (review_id, patient_id),
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def stored_lesion_link_journals(self, *, patient_id: str) -> list[tuple[int, list]]:
        """``(document id, entries)`` of the journals the last index read from
        the patient's sidecars (``structured_metadata.curated.lesion_link_review``)."""
        async with self.db.execute(
            "SELECT id, structured_metadata FROM documents WHERE patient_id = ? "
            "AND deleted_at IS NULL AND structured_metadata LIKE '%lesion_link_review%' "
            "ORDER BY id",
            (patient_id,),
        ) as cur:
            rows = [dict(r) for r in await cur.fetchall()]
        out = []
        for r in rows:
            try:
                meta = json.loads(r["structured_metadata"] or "{}")
            except (TypeError, ValueError):
                continue
            curated = meta.get("curated") if isinstance(meta, dict) else None
            entries = curated.get("lesion_link_review") if isinstance(curated, dict) else None
            if isinstance(entries, list) and entries:
                out.append((r["id"], entries))
        return out

    async def apply_lesion_link_journal(self, *, patient_id: str) -> dict:
        """Restore journaled lesion link decisions into ``lesion_link_reviews``
        (#1108): the sidecar journals the last index stored, merged with every
        lesion entry of the outbox (pending, written, failed: each is a
        decision the DB made), newest ``at`` per link.

        * a decision whose link already has an active row created at or after
          the entry's ``at`` is kept (the DB wins when newer; equal decision =
          ``unchanged``);
        * otherwise both lesions are looked up by their printed keys over every
          ``LESION_SIZE`` row of the patient (``lesion_links.documents_by_key``);
          each key must name exactly one document (the later one may also be
          the journaling document), else ``unresolved`` (the journal stays and a
          later index or clinical extraction tries again: the lesions may not be
          extracted yet);
        * the decision is stored through :meth:`record_lesion_link_review`
          (``decided_by`` = ``journal:<by>``), which supersedes the older row.

        Counts only; never writes Drive, never enqueues."""
        from oncofiles import imaging_exams, lesion_links
        from oncofiles.curated import fact_review_journal as fj

        counts = {"restored": 0, "unchanged": 0, "kept_newer": 0, "unresolved": 0}
        sources: dict[str, int] = {}
        entries: list[dict] = []
        for doc_id, journal in await self.stored_lesion_link_journals(patient_id=patient_id):
            for raw in journal:
                if (e := fj.clean_lesion_entry(raw)) is not None:
                    entries.append(e)
                    sources.setdefault(e["link_id"], doc_id)
        for row in await self.fact_review_entries(
            patient_id=patient_id, states=("pending", "written", "failed")
        ):
            if (e := fj.clean_lesion_entry(row["entry"])) is not None:
                entries.append(e)
                sources.setdefault(e["link_id"], row["document_id"])
        latest = fj.latest_by_link(entries)
        if not latest:
            return counts
        active = {r["link_uuid"]: r for r in await self.lesion_link_reviews(patient_id=patient_id)}
        docs_of_key: dict[str, set[int]] | None = None
        for e in latest.values():
            row = active.get(e["link_id"])
            if row is not None and _at(row.get("created_at")) >= e["at"]:
                counts["unchanged" if row["decision"] == e["decision"] else "kept_newer"] += 1
                continue
            if row is not None and row["decision"] == e["decision"]:
                counts["unchanged"] += 1
                continue
            if docs_of_key is None:
                rows = await self.imaging_exam_rows(patient_id=patient_id)
                ranking = imaging_exams.rank(patient_id, rows["facts"], rows["procedures"])
                docs_of_key = lesion_links.documents_by_key(ranking)
            earlier = docs_of_key.get(e["earlier_key"]) or set()
            later = docs_of_key.get(e["later_key"]) or set()
            if len(later) > 1 and sources.get(e["link_id"]) in later:
                later = {sources[e["link_id"]]}
            if len(earlier) != 1 or len(later) != 1:
                counts["unresolved"] += 1
                continue
            try:
                await self.record_lesion_link_review(
                    patient_id=patient_id, link_uuid=e["link_id"], earlier_key=e["earlier_key"],
                    later_key=e["later_key"], earlier_fact_uuid=None, later_fact_uuid=None,
                    earlier_document_id=next(iter(earlier)), later_document_id=next(iter(later)),
                    decision=e["decision"], proposed_as=e["proposed_as"],
                    match_reason=e.get("match_reason"), decided_by=f"journal:{e['by']}",
                )  # fmt: skip
            except ValueError as exc:
                logger.warning("lesion link journal: restore refused (%s)", type(exc).__name__)
                counts["unresolved"] += 1
                continue
            counts["restored"] += 1
        if counts["restored"]:
            logger.info("lesion link journal: %s", counts)
        return counts


def _at(value) -> str:
    """A DB instant comparable with a journal ``at`` (``YYYY-MM-DDTHH:MM:SSZ``)."""
    v = str(value or "").strip().replace(" ", "T")
    return v[:19] + "Z" if len(v) >= 19 else ""

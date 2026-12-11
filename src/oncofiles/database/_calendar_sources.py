"""Chosen calendars and the calendar visits in ``encounters`` (#1317, migration 128).

``calendar_sources`` holds, per patient, the Google calendars a caregiver chose
and the sync state of each (Calendar API ``nextSyncToken``, last full listing,
last result code). Nothing is read from Calendar without a chosen row.

A calendar event is ONE ``encounters`` row, natural key ``calendar|<event id>``
(the patient + the Calendar API event id): ``source = 'calendar'``,
``extracted_by = 'calendar'``, ``verification = 'unverified'``, ``kind =
'visit'``, ``status`` planned | occurred | cancelled. ``metadata_json`` keeps
the location as typed, ``all_day``, the event's Google status, and
``calendar_keys``: short digests of the chosen calendars that hold the event
(an invitation can sit in two chosen calendars under one event id), never a
calendar id. A cancelled event is MARKED (``status = 'cancelled'``), never
deleted; the read side leaves it out.

Rules: keyword-only ``patient_id`` filtered in SQL; a calendar write never
touches a row another writer made (the ``calendar|`` key prefix and the
``source`` check), a soft-deleted row or a row a person verified / corrected.
"""

from __future__ import annotations

import json

from oncofiles.database._tenant import require_patient_id

_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"

CALENDAR_SOURCE = "calendar"  # encounters.source of a calendar visit
CALENDAR_EXTRACTED_BY = "calendar"  # encounters.extracted_by (fact_labels method)
CALENDAR_KEY_PREFIX = "calendar|"
STATUS_PLANNED, STATUS_OCCURRED, STATUS_CANCELLED = "planned", "occurred", "cancelled"
CALENDAR_ENCOUNTER_STATUSES = (STATUS_PLANNED, STATUS_OCCURRED, STATUS_CANCELLED)
# calendar_sources.last_result (vocab calendar_sync_result)
SYNC_RESULTS = ("ok", "not_found", "forbidden", "failed")
_PROTECTED = ("verified", "corrected")


def calendar_natural_key(event_id: str) -> str:
    return CALENDAR_KEY_PREFIX + event_id


def _rows(rows) -> list[dict]:
    return [dict(r) for r in rows]


def encounter_meta(row: dict | None) -> dict:
    try:
        meta = json.loads((row or {}).get("metadata_json") or "{}")
    except (TypeError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def calendar_extras(row: dict) -> dict:
    """Pop the joined ``_enc_*`` columns of a ``timeline_v`` row; a calendar
    visit gets ``source: "calendar"``, ``location`` (as typed) and ``end_at``.
    Every other row is returned without new keys."""
    source = row.pop("_enc_source", None)
    end_at = row.pop("_enc_end", None)
    meta_json = row.pop("_enc_meta", None)
    if source == CALENDAR_SOURCE and row.get("entity") == "encounter":
        row["source"] = CALENDAR_SOURCE
        row["location"] = encounter_meta({"metadata_json": meta_json}).get("location")
        row["end_at"] = end_at
    return row


# SQL fragments for the timeline readers (``timeline_rows``, ``planned_rows``):
# the encounter behind an ``encounter`` row, and the cancelled-calendar filter.
TIMELINE_ENCOUNTER_JOIN = (
    "LEFT JOIN encounters enc ON t.entity = 'encounter' AND enc.id = t.entity_id "
    "AND enc.patient_id = t.patient_id"
)
TIMELINE_ENCOUNTER_COLUMNS = (
    "enc.source AS _enc_source, enc.end_at AS _enc_end, enc.metadata_json AS _enc_meta"
)
NOT_CANCELLED_SQL = "COALESCE(enc.status, '') != 'cancelled'"


class CalendarSourcesMixin:
    """The caregiver's calendar choice, its sync state and the calendar visits."""

    # ── chosen calendars ──────────────────────────────────────────────

    async def calendar_selection(self, *, patient_id: str) -> list[dict]:
        """The chosen (not deselected) calendars of one patient, oldest first."""
        async with self.db.execute(
            "SELECT id, google_calendar_id, selected_at, sync_token, last_full_sync_at, "
            "last_sync_at, last_result FROM calendar_sources "
            "WHERE patient_id = ? AND deselected_at IS NULL ORDER BY id",
            (patient_id,),
        ) as cur:
            return _rows(await cur.fetchall())

    async def set_calendar_selection(
        self, *, patient_id: str, calendar_ids: list[str]
    ) -> dict[str, int]:
        """Make ``calendar_ids`` the patient's chosen calendars.

        A newly chosen (or re-chosen) calendar starts without a sync token, so
        its first pass lists the whole window. A calendar no longer chosen
        keeps its row (``deselected_at``) and every visit already imported;
        only its sync token is dropped. Returns counts."""
        require_patient_id(patient_id)
        wanted = list(dict.fromkeys(calendar_ids))
        current = {r["google_calendar_id"] for r in await self.calendar_selection(
            patient_id=patient_id)}  # fmt: skip
        added = 0
        for cid in wanted:
            if cid in current:
                continue
            await self.db.execute(
                "INSERT INTO calendar_sources (patient_id, google_calendar_id) VALUES (?, ?) "
                f"ON CONFLICT(patient_id, google_calendar_id) DO UPDATE SET "
                f"deselected_at = NULL, selected_at = {_NOW}, sync_token = NULL, "
                f"last_result = NULL, updated_at = {_NOW}",
                (patient_id, cid),
            )
            added += 1
        removed = 0
        for cid in current - set(wanted):
            cur = await self.db.execute(
                f"UPDATE calendar_sources SET deselected_at = {_NOW}, sync_token = NULL, "
                f"updated_at = {_NOW} WHERE patient_id = ? AND google_calendar_id = ? "
                "AND deselected_at IS NULL",
                (patient_id, cid),
            )
            removed += cur.rowcount or 0
        await self.db.commit()
        return {"chosen": len(wanted), "added": added, "removed": removed}

    async def calendar_patients(self) -> list[str]:
        """Active patients with at least one chosen calendar (the loop's work list)."""
        async with self.db.execute(
            "SELECT DISTINCT s.patient_id FROM calendar_sources s "
            "JOIN patients p ON p.patient_id = s.patient_id "
            "WHERE s.deselected_at IS NULL AND p.is_active = 1 ORDER BY s.patient_id"
        ) as cur:
            return [r["patient_id"] for r in await cur.fetchall()]

    async def save_calendar_sync(
        self,
        *,
        patient_id: str,
        google_calendar_id: str,
        result: str,
        sync_token: str | None = None,
        full: bool = False,
        at: str | None = None,
    ) -> bool:
        """Record one calendar's pass. ``result`` ``ok`` stores ``sync_token``
        (None = list the window again next time) and the pass instant ``at``
        (UTC ISO; default now) as ``last_sync_at`` (+ ``last_full_sync_at`` for
        a full listing); any other result drops the token. Only while the
        calendar is still chosen (a deselection during the pass wins). False
        when nothing was written."""
        if result not in SYNC_RESULTS:
            raise ValueError(f"calendar sync result {result!r} is not allowed")
        ok = result == "ok"
        sets = ["sync_token = ?", "last_result = ?", f"updated_at = {_NOW}"]
        params: list = [sync_token if ok else None, result]
        if ok:
            sets.append(f"last_sync_at = COALESCE(?, {_NOW})")
            params.append(at)
            if full:
                sets.append(f"last_full_sync_at = COALESCE(?, {_NOW})")
                params.append(at)
        params += [patient_id, google_calendar_id]
        cur = await self.db.execute(
            f"UPDATE calendar_sources SET {', '.join(sets)} "  # noqa: S608 - fixed fragments
            "WHERE patient_id = ? AND google_calendar_id = ? AND deselected_at IS NULL",
            tuple(params),
        )
        await self.db.commit()
        return bool(cur.rowcount)

    # ── calendar visits (encounters rows) ─────────────────────────────

    async def calendar_encounter(self, *, patient_id: str, event_id: str) -> dict | None:
        """The encounter of one calendar event (any state, soft-deleted too)."""
        async with self.db.execute(
            "SELECT * FROM encounters WHERE patient_id = ? AND natural_key = ?",
            (patient_id, calendar_natural_key(event_id)),
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def upsert_calendar_encounter(
        self,
        *,
        patient_id: str,
        event_id: str,
        start_at: str,
        end_at: str | None,
        title: str | None,
        status: str,
        organization_id: int | None,
        practitioner_id: int | None,
        metadata: dict,
    ) -> int | None:
        """Insert the event's visit, or update it in place. Never touches a row
        that is not a calendar row, is soft-deleted or was verified / corrected
        by a person (returns None for those)."""
        require_patient_id(patient_id)
        if status not in CALENDAR_ENCOUNTER_STATUSES:
            raise ValueError(f"calendar encounter status {status!r} is not allowed")
        key = calendar_natural_key(event_id)
        meta = json.dumps(metadata, ensure_ascii=False, sort_keys=True)
        await self.db.execute(
            "INSERT INTO encounters (patient_id, natural_key, start_at, end_at, kind, title, "
            "organization_id, practitioner_id, source, status, verification, extracted_by, "
            "metadata_json) VALUES (?, ?, ?, ?, 'visit', ?, ?, ?, ?, ?, 'unverified', ?, ?) "
            "ON CONFLICT(patient_id, natural_key) DO UPDATE SET "
            "start_at = excluded.start_at, end_at = excluded.end_at, title = excluded.title, "
            "organization_id = excluded.organization_id, "
            "practitioner_id = excluded.practitioner_id, status = excluded.status, "
            f"metadata_json = excluded.metadata_json, updated_at = {_NOW} "
            "WHERE encounters.source = excluded.source AND encounters.deleted_at IS NULL "
            "AND COALESCE(encounters.verification, '') NOT IN ('verified', 'corrected')",
            (
                patient_id, key, start_at, end_at, title, organization_id, practitioner_id,
                CALENDAR_SOURCE, status, CALENDAR_EXTRACTED_BY, meta,
            ),
        )  # fmt: skip
        await self.db.commit()
        row = await self.calendar_encounter(patient_id=patient_id, event_id=event_id)
        if (
            row is None
            or row.get("source") != CALENDAR_SOURCE
            or row.get("deleted_at")
            or row.get("verification") in _PROTECTED
        ):
            return None
        return row["id"]

    async def set_calendar_encounter_state(
        self, *, patient_id: str, encounter_id: int, status: str, metadata: dict
    ) -> bool:
        """Change the status and metadata of one calendar visit (a cancellation,
        a calendar detached, planned → occurred). Same guards as the upsert."""
        if status not in CALENDAR_ENCOUNTER_STATUSES:
            raise ValueError(f"calendar encounter status {status!r} is not allowed")
        cur = await self.db.execute(
            f"UPDATE encounters SET status = ?, metadata_json = ?, updated_at = {_NOW} "
            "WHERE id = ? AND patient_id = ? AND source = ? AND deleted_at IS NULL "
            "AND COALESCE(verification, '') NOT IN ('verified', 'corrected')",
            (
                status,
                json.dumps(metadata, ensure_ascii=False, sort_keys=True),
                encounter_id,
                patient_id,
                CALENDAR_SOURCE,
            ),
        )
        await self.db.commit()
        return bool(cur.rowcount)

    async def planned_calendar_encounters(self, *, patient_id: str) -> list[dict]:
        """Live calendar visits of one patient still marked planned."""
        async with self.db.execute(
            "SELECT id, natural_key, start_at, end_at, status, verification, metadata_json "
            "FROM encounters WHERE patient_id = ? AND source = ? AND status = ? "
            "AND deleted_at IS NULL ORDER BY start_at",
            (patient_id, CALENDAR_SOURCE, STATUS_PLANNED),
        ) as cur:
            return _rows(await cur.fetchall())

    async def calendar_vocabulary(self, *, patient_id: str) -> dict[str, list[dict]]:
        """The patient's own institutions and doctors, for an exact match on an
        event's title or location: organisations of the patient's documents
        and non-calendar visits (their codes are the README §3 Institution
        tokens the curated indexer filed), and the patient's practitioners
        (the Doctor tokens). Shared organisations of other patients are never
        offered."""
        async with self.db.execute(
            "SELECT o.id, o.code, o.name FROM organizations o WHERE o.id IN ("
            " SELECT organization_id FROM documents WHERE patient_id = ? "
            "  AND deleted_at IS NULL AND organization_id IS NOT NULL "
            " UNION SELECT organization_id FROM encounters WHERE patient_id = ? "
            "  AND deleted_at IS NULL AND organization_id IS NOT NULL "
            "  AND COALESCE(source, '') != ? "
            " UNION SELECT organization_id FROM practitioners WHERE patient_id = ? "
            "  AND organization_id IS NOT NULL) ORDER BY o.id",
            (patient_id, patient_id, CALENDAR_SOURCE, patient_id),
        ) as cur:
            orgs = _rows(await cur.fetchall())
        async with self.db.execute(
            "SELECT id, surname_token, display_name FROM practitioners WHERE patient_id = ? "
            "ORDER BY id",
            (patient_id,),
        ) as cur:
            doctors = _rows(await cur.fetchall())
        return {"organizations": orgs, "practitioners": doctors}

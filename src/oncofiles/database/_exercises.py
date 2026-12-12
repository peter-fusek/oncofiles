"""Exercise programs (#1353, migration 130): the store.

Rules (``oncofiles.exercises`` holds the checks, this module the SQL):

* every helper takes a keyword-only ``patient_id``, passes it through
  ``require_patient_id`` (#791) and filters on it in SQL, so a foreign id is
  simply not found (no existence oracle). A read with the no-access sentinel
  matches nothing;
* a source document (of a prescription or of a link) must be a live document
  of the same patient, else ``ExerciseError("source_not_found")`` before
  anything is written; a link's role must match the document's category
  (``transcript`` / ``video``);
* an item read from a visit transcript or a video is never ``machine``
  (``exercises.check_prescription``);
* a person's review (``set_exercise_verification``) bumps ``version``, keeps
  what a correction replaced in ``metadata.corrected_from`` and appends one
  ``provenance`` row (target type ``exercise_prescription``), all in one commit;
* deletion is soft (``deleted_at`` / ``deleted_by``); deleting a prescription
  also soft-deletes its live links. Nothing here runs a ``DELETE`` (#734).

Rows come back as plain dicts with the JSON columns decoded
(``instructions``, ``mistakes``, ``metadata``, ``unverified_reasons``) and the
exercise code joined in (``exercise_code``, ``exercise_name_sk``,
``exercise_name_en``, ``exercise_default_body_regions``).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from typing import Any

from oncofiles import exercises
from oncofiles.constants import NO_PATIENT_ACCESS_SENTINEL
from oncofiles.exercises import ExerciseError

from ._tenant import require_patient_id

_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
PROVENANCE_TARGET = "exercise_prescription"
_JSON_COLUMNS = {"instructions_json": "instructions", "mistakes_json": "mistakes"}
_SELECT = (
    "SELECT p.*, c.code AS exercise_code, c.name_sk AS exercise_name_sk, "
    "c.name_en AS exercise_name_en, "
    "c.default_body_regions_json AS exercise_default_body_regions_json "
    "FROM exercise_prescriptions p LEFT JOIN exercise_codes c ON c.id = p.exercise_code_id"
)
# columns a correction writes (the code is resolved to its FK first)
_COLUMN_OF = {
    **{f: f for f in exercises.CORRECTABLE_FIELDS - {"exercise_code", *exercises.QUOTE_FIELDS}},
    "exercise_code": "exercise_code_id",
    "instructions": "instructions_json",
    "mistakes": "mistakes_json",
}


def _loads(raw: Any, default: Any) -> Any:
    if not isinstance(raw, str) or not raw:
        return default
    try:
        value = json.loads(raw)
    except ValueError:
        return default
    return value if isinstance(value, type(default)) else default


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _decode(row: Mapping[str, Any]) -> dict:
    out = dict(row)
    for column, key in _JSON_COLUMNS.items():
        out[key] = _loads(out.pop(column, None), [])
    out["metadata"] = _loads(out.pop("metadata_json", None), {})
    reasons = out["metadata"].get("unverified_reasons")
    out["unverified_reasons"] = list(reasons) if isinstance(reasons, list) else []
    out["exercise_default_body_regions"] = _loads(
        out.pop("exercise_default_body_regions_json", None), []
    )
    return out


def _code_row(row: Mapping[str, Any]) -> dict:
    out = dict(row)
    out["aliases"] = _loads(out.pop("aliases_json", None), [])
    out["default_body_regions"] = _loads(out.pop("default_body_regions_json", None), [])
    return out


def _read_scope(patient_id: Any) -> str:
    """Reads: the sentinel matches nothing in SQL; anything else must name a tenant."""
    if patient_id == NO_PATIENT_ACCESS_SENTINEL:
        return patient_id
    return require_patient_id(patient_id)


class ExercisesMixin:
    """exercise_codes (shared), exercise_prescriptions, exercise_sources."""

    # ── internals ─────────────────────────────────────────────────────

    async def _ex_one(self, sql: str, params: tuple) -> dict | None:
        async with self.db.execute(sql, params) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def _ex_all(self, sql: str, params: tuple) -> list[dict]:
        async with self.db.execute(sql, params) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def _ex_document(self, document_id: Any, patient_id: str, field: str) -> dict:
        """A live document of THIS patient (id, category), else ExerciseError."""
        if isinstance(document_id, bool) or not isinstance(document_id, int):
            raise ExerciseError("source_not_found", field)
        row = await self._ex_one(
            "SELECT id, category FROM documents WHERE id = ? AND patient_id = ? "
            "AND deleted_at IS NULL",
            (document_id, patient_id),
        )
        if row is None:
            raise ExerciseError("source_not_found", field)
        return row

    async def _ex_code_id(self, code: str | None) -> int | None:
        if code is None:
            return None
        row = await self._ex_one("SELECT id FROM exercise_codes WHERE code = ?", (code,))
        if row is None:
            raise ExerciseError("unknown_exercise_code", "exercise_code")
        return row["id"]

    # ── shared vocabulary (not patient data) ──────────────────────────

    async def list_exercise_codes(self) -> list[dict]:
        """Every exercise code: ``code``, ``name_sk``, ``name_en``, ``aliases``,
        ``default_body_regions``."""
        rows = await self._ex_all(
            "SELECT id, code, name_sk, name_en, aliases_json, default_body_regions_json "
            "FROM exercise_codes ORDER BY code",
            (),
        )
        return [_code_row(r) for r in rows]

    async def match_exercise_code(self, name: str) -> str | None:
        """The one code whose name or alias equals ``name`` after folding (case,
        diacritics, punctuation); None for no match or an ambiguous one."""
        return exercises.match_code(name, await self.list_exercise_codes())

    # ── prescriptions ─────────────────────────────────────────────────

    async def insert_exercise_prescription(self, item: Any, *, patient_id: str) -> dict:
        """Store one prescribed exercise; returns the stored row (decoded).

        ``item`` is an ``oncofiles.models.ExercisePrescription`` or a mapping of
        the same fields (an unknown key is refused). Writers store ``machine`` or
        ``unverified`` only; an item whose source document is a visit transcript
        or a video must be ``unverified`` and gets ``spoken_transcript`` /
        ``video_frames`` in its reasons. Raises ``ExerciseError`` (a
        ``ValueError``; ``code`` + ``field``, never a value) before any write.
        """
        pid = require_patient_id(patient_id)
        data = item.model_dump() if hasattr(item, "model_dump") else dict(item)
        source_id = data.get("source_document_id")
        category = None
        if source_id is not None:
            category = (await self._ex_document(source_id, pid, "source_document_id"))["category"]
        checked = exercises.check_prescription(data, source_category=category)
        code_id = await self._ex_code_id(checked["exercise_code"])
        metadata = {**checked["metadata"]}
        if checked["unverified_reasons"]:
            metadata["unverified_reasons"] = checked["unverified_reasons"]
        row = {
            "patient_id": pid,
            "fhir_id": str(uuid.uuid4()),
            "exercise_code_id": code_id,
            **{k: checked[k] for k in exercises.TEXT_FIELDS},
            "body_region": checked["body_region"],
            "side": checked["side"],
            **{k: checked[k] for k in exercises.INT_BOUNDS},
            **{k: checked[k] for k in exercises.SECONDS_BOUNDS},
            "frequency_per_week": checked["frequency_per_week"],
            "instructions_json": _dumps(checked["instructions"]),
            "mistakes_json": _dumps(checked["mistakes"]),
            "prescribed_date": checked["prescribed_date"],
            "source_document_id": source_id,
            "page_number": checked["page_number"],
            "source_offset_s": checked["source_offset_s"],
            "evidence": checked["evidence"],
            "extracted_by": checked["extracted_by"],
            "verification": checked["verification"],
            "metadata_json": _dumps(metadata),
        }
        cols = list(row)
        cur = await self.db.execute(
            f"INSERT INTO exercise_prescriptions ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' for _ in cols)})",
            tuple(row[c] for c in cols),
        )
        await self.db.commit()
        return await self.get_exercise_prescription(cur.lastrowid, patient_id=pid)

    async def get_exercise_prescription(
        self, prescription_id: int, *, patient_id: str, include_deleted: bool = False
    ) -> dict | None:
        """One prescription of THIS patient (decoded), else None."""
        pid = _read_scope(patient_id)
        sql = f"{_SELECT} WHERE p.id = ? AND p.patient_id = ?"
        if not include_deleted:
            sql += " AND p.deleted_at IS NULL"
        row = await self._ex_one(sql, (prescription_id, pid))
        return _decode(row) if row else None

    async def list_exercise_prescriptions(
        self,
        *,
        patient_id: str,
        include_deleted: bool = False,
        source_document_id: int | None = None,
        limit: int = 500,
    ) -> list[dict]:
        """THIS patient's prescriptions (decoded), newest prescription first."""
        pid = _read_scope(patient_id)
        clauses, params = ["p.patient_id = ?"], [pid]
        if source_document_id is not None:
            clauses.append("p.source_document_id = ?")
            params.append(source_document_id)
        if not include_deleted:
            clauses.append("p.deleted_at IS NULL")
        rows = await self._ex_all(
            f"{_SELECT} WHERE {' AND '.join(clauses)} "
            "ORDER BY p.prescribed_date IS NULL, p.prescribed_date DESC, "
            "p.source_offset_s IS NULL, p.source_offset_s, p.id LIMIT ?",
            (*params, max(1, min(int(limit), 5000))),
        )
        return [_decode(r) for r in rows]

    async def soft_delete_exercise_prescription(
        self, prescription_id: int, *, patient_id: str, deleted_by: str
    ) -> bool:
        """Soft-delete one prescription and its live links. False when nothing matched."""
        pid = require_patient_id(patient_id)
        if not deleted_by:
            raise ValueError("deleted_by is required")
        cur = await self.db.execute(
            f"UPDATE exercise_prescriptions SET deleted_at = {_NOW}, deleted_by = ?, "
            f"updated_at = {_NOW}, version = version + 1 "
            "WHERE id = ? AND patient_id = ? AND deleted_at IS NULL",
            (deleted_by, prescription_id, pid),
        )
        if cur.rowcount:
            await self.db.execute(
                f"UPDATE exercise_sources SET deleted_at = {_NOW}, deleted_by = ?, "
                f"updated_at = {_NOW} WHERE exercise_prescription_id = ? AND patient_id = ? "
                "AND deleted_at IS NULL",
                (deleted_by, prescription_id, pid),
            )
        await self.db.commit()
        return cur.rowcount > 0

    async def set_exercise_verification(
        self,
        prescription_id: int,
        *,
        patient_id: str,
        verification: str,
        agent_user: str,
        corrections: Mapping[str, Any] | None = None,
        note: str | None = None,
        expected_version: int | None = None,
    ) -> dict:
        """A person's review of one prescription.

        ``verification``:
          * ``verified``: confirm as stored (from machine / unverified);
          * ``corrected``: apply ``corrections`` (only ``CORRECTABLE_FIELDS``,
            checked like an insert); the replaced values go to
            ``metadata.corrected_from`` (a list, newest last, field values only);
          * ``unverified``: undo a ``verified`` (back to the state before it).

        Returns ``{"status": ..., "prescription": row?, "provenance_id": int?}``
        with status ``not_found`` | ``verified`` | ``already_verified`` |
        ``corrected`` | ``no_change`` | ``unverified`` | ``not_verified`` (a
        ``corrected`` row is not verified again: correct it again instead).
        Each change bumps ``version`` and appends one provenance row
        (``verify`` / ``correct`` / ``manual``, agent role ``verifier``).

        ``expected_version`` (optimistic locking, the dashboard card): when
        given and the stored row has another version, nothing is written and
        the status is ``conflict`` with ``current_version``.
        """
        pid = require_patient_id(patient_id)
        if not agent_user:
            raise ValueError("agent_user is required")
        if verification not in exercises.REVIEW_TARGETS:
            raise ExerciseError("unknown_code", "verification")
        current = await self.get_exercise_prescription(prescription_id, patient_id=pid)
        if current is None:
            return {"status": "not_found"}
        if expected_version is not None and (
            isinstance(expected_version, bool)
            or not isinstance(expected_version, int)
            or expected_version != current["version"]
        ):
            return {"status": "conflict", "current_version": current["version"]}
        state = current["verification"]
        metadata = dict(current["metadata"])
        sets: dict[str, Any] = {}
        if verification == "verified":
            if state == "verified":
                return {"status": "already_verified", "prescription": current}
            if state == "corrected":
                return {"status": "corrected", "prescription": current}
            metadata["verified_from"] = state
            sets["verification"] = "verified"
            activity = reason = "verify"
        elif verification == "unverified":
            if state != "verified":
                return {"status": "not_verified", "prescription": current}
            previous = metadata.pop("verified_from", "unverified")
            if previous not in exercises.WRITE_VERIFICATIONS:
                previous = "unverified"
            sets["verification"] = previous
            activity, reason = "manual", "unverify"
        else:
            checked = exercises.check_corrections(corrections)
            old_values = {
                "exercise_code": current["exercise_code"],
                "instructions": current["instructions"],
                "mistakes": current["mistakes"],
                **{k: current.get(k) for k in checked if k not in _JSON_COLUMNS.values()},
            }
            changed = {k: v for k, v in checked.items() if old_values.get(k) != v}
            if not changed:
                return {"status": "no_change", "prescription": current}
            after = {**old_values, "name_as_spoken": current["name_as_spoken"], **changed}
            if not after.get("name_as_spoken") and not after.get("exercise_code"):
                raise ExerciseError("name_or_code_required", "name_as_spoken")
            if "exercise_code" in changed:
                sets["exercise_code_id"] = await self._ex_code_id(changed["exercise_code"])
            for key, value in changed.items():
                if key == "exercise_code":
                    continue
                sets[_COLUMN_OF[key]] = _dumps(value) if key in exercises.QUOTE_FIELDS else value
            history = list(metadata.get("corrected_from") or [])
            history.append({"fields": {k: old_values.get(k) for k in sorted(changed)}})
            metadata["corrected_from"] = history
            sets["verification"] = "corrected"
            activity, reason = "correct", "correct: " + ",".join(sorted(changed))
        sets["metadata_json"] = _dumps(metadata)
        assignments = ", ".join(f"{col} = ?" for col in sets)
        cur = await self.db.execute(
            f"UPDATE exercise_prescriptions SET {assignments}, version = version + 1, "
            f"updated_at = {_NOW} WHERE id = ? AND patient_id = ? AND deleted_at IS NULL "
            "AND version = ?",
            (*sets.values(), prescription_id, pid, current["version"]),
        )
        if cur.rowcount != 1:  # changed since it was read: write nothing more
            await self.db.rollback()
            fresh = await self.get_exercise_prescription(prescription_id, patient_id=pid)
            if fresh is None:
                return {"status": "not_found"}
            return {"status": "conflict", "current_version": fresh["version"]}
        if note:
            reason = f"{reason}: {' '.join(str(note).split())[:200]}"
        cur = await self.db.execute(
            "INSERT INTO provenance (fhir_id, patient_id, target_type, target_id, target_version, "
            "activity, agent_role, agent_user, source_document_id, page_number, quote, reason) "
            "VALUES (?, ?, ?, ?, ?, ?, 'verifier', ?, ?, ?, ?, ?)",
            (
                str(uuid.uuid4()), pid, PROVENANCE_TARGET, prescription_id,
                current["version"] + 1, activity, agent_user, current["source_document_id"],
                current["page_number"], current["evidence"], reason,
            ),
        )  # fmt: skip
        await self.db.commit()
        updated = await self.get_exercise_prescription(prescription_id, patient_id=pid)
        status = {"verify": "verified", "manual": "unverified", "correct": "corrected"}[activity]
        return {"status": status, "prescription": updated, "provenance_id": cur.lastrowid}

    # ── sources: further documents of an exercise (demo video, transcript) ──

    async def link_exercise_source(
        self,
        prescription_id: int,
        document_id: int,
        *,
        patient_id: str,
        role: str,
        offset_start_s: float | None = None,
        offset_end_s: float | None = None,
        is_confirmed: bool = False,
        created_by: str | None = None,
    ) -> dict:
        """Link a document (``role`` transcript | video, matching its category)
        to a live prescription of the same patient, with the time range in it.

        One live link per (prescription, document, role): linking again updates
        the offsets that are given, and ``is_confirmed=True`` confirms it (a
        confirmed link is never un-confirmed here). Returns the link row.
        """
        pid = require_patient_id(patient_id)
        role, start, end = exercises.check_source_link(role, offset_start_s, offset_end_s)
        if await self.get_exercise_prescription(prescription_id, patient_id=pid) is None:
            raise ExerciseError("prescription_not_found", "exercise_prescription_id")
        doc = await self._ex_document(document_id, pid, "document_id")
        if doc["category"] != exercises.ROLE_CATEGORY[role]:
            raise ExerciseError("role_does_not_match_document", "role")
        tag = None if created_by is None else " ".join(str(created_by).split())[:200] or None
        existing = await self._ex_one(
            "SELECT * FROM exercise_sources WHERE exercise_prescription_id = ? "
            "AND document_id = ? AND role = ? AND patient_id = ? AND deleted_at IS NULL",
            (prescription_id, document_id, role, pid),
        )
        if existing is None:
            cur = await self.db.execute(
                "INSERT INTO exercise_sources (patient_id, exercise_prescription_id, "
                "document_id, role, offset_start_s, offset_end_s, is_confirmed, created_by) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (pid, prescription_id, document_id, role, start, end, int(bool(is_confirmed)),
                 tag),
            )  # fmt: skip
            link_id = cur.lastrowid
        else:
            link_id = existing["id"]
            new_start = existing["offset_start_s"] if start is None else start
            new_end = existing["offset_end_s"] if end is None else end
            exercises.check_source_link(role, new_start, new_end)
            await self.db.execute(
                f"UPDATE exercise_sources SET offset_start_s = ?, offset_end_s = ?, "
                f"is_confirmed = MAX(is_confirmed, ?), updated_at = {_NOW} "
                "WHERE id = ? AND patient_id = ?",
                (new_start, new_end, int(bool(is_confirmed)), link_id, pid),
            )
        await self.db.commit()
        return await self._ex_one(
            "SELECT * FROM exercise_sources WHERE id = ? AND patient_id = ?", (link_id, pid)
        )

    async def list_exercise_sources(
        self,
        *,
        patient_id: str,
        prescription_ids: list[int] | None = None,
        role: str | None = None,
        include_deleted: bool = False,
    ) -> list[dict]:
        """THIS patient's links (of the given prescriptions), in time order per document."""
        pid = _read_scope(patient_id)
        clauses, params = ["patient_id = ?"], [pid]
        if prescription_ids is not None:
            ids = sorted({int(i) for i in prescription_ids})
            if not ids:
                return []
            clauses.append(f"exercise_prescription_id IN ({','.join('?' * len(ids))})")
            params += ids
        if role is not None:
            clauses.append("role = ?")
            params.append(role)
        if not include_deleted:
            clauses.append("deleted_at IS NULL")
        return await self._ex_all(
            f"SELECT * FROM exercise_sources WHERE {' AND '.join(clauses)} "
            "ORDER BY exercise_prescription_id, role, offset_start_s IS NULL, offset_start_s, id",
            tuple(params),
        )

    async def unlink_exercise_source(
        self, source_id: int, *, patient_id: str, deleted_by: str
    ) -> bool:
        """Soft-delete one link. False when nothing matched (also a foreign id)."""
        pid = require_patient_id(patient_id)
        if not deleted_by:
            raise ValueError("deleted_by is required")
        cur = await self.db.execute(
            f"UPDATE exercise_sources SET deleted_at = {_NOW}, deleted_by = ?, "
            f"updated_at = {_NOW} WHERE id = ? AND patient_id = ? AND deleted_at IS NULL",
            (deleted_by, source_id, pid),
        )
        await self.db.commit()
        return cur.rowcount > 0

    # ── videos of the patient (exercise_video_links, #1353) ───────────

    async def list_exercise_video_texts(self, *, patient_id: str, limit: int = 500) -> list[dict]:
        """THIS patient's live video documents (category ``video``), newest
        first: ``id``, ``filename``, ``document_date`` and ``text`` (the stored
        sidecar page text joined in page order, ``""`` when none)."""
        pid = _read_scope(patient_id)
        docs = await self._ex_all(
            "SELECT id, filename, document_date FROM documents WHERE patient_id = ? "
            "AND category = 'video' AND deleted_at IS NULL "
            "ORDER BY document_date DESC, id DESC LIMIT ?",
            (pid, int(limit)),
        )
        for doc in docs:
            pages = await self._ex_all(
                "SELECT dp.extracted_text FROM document_pages dp JOIN documents d "
                "ON d.id = dp.document_id WHERE dp.document_id = ? AND d.patient_id = ? "
                "ORDER BY dp.page_number",
                (doc["id"], pid),
            )
            doc["text"] = "\n".join(p["extracted_text"] or "" for p in pages)
        return docs

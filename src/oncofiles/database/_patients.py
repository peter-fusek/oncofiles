"""Patient management mixin — CRUD for patients and token-to-patient resolution."""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import UTC, datetime
from typing import Any

from oncofiles.models import Patient

logger = logging.getLogger(__name__)


def _row_to_patient(row: Any) -> Patient:
    """Convert a database row to a Patient model."""
    d = dict(row)

    def _dt(val):
        return datetime.fromisoformat(val) if val else None

    return Patient(
        patient_id=row["patient_id"],
        slug=d.get("slug", ""),
        display_name=row["display_name"],
        caregiver_email=row["caregiver_email"],
        diagnosis_summary=row["diagnosis_summary"],
        is_active=bool(row["is_active"]),
        preferred_lang=row["preferred_lang"] or "sk",
        tier=d.get("tier") or "free_onboarding",
        onboarding_ends_at=_dt(d.get("onboarding_ends_at")),
        upgraded_at=_dt(d.get("upgraded_at")),
        tier_notes=d.get("tier_notes"),
        subject_kind=d.get("subject_kind") or "unknown",
        public_ref=d.get("public_ref"),
        record_label=d.get("record_label"),
        created_at=_dt(row["created_at"]),
        updated_at=_dt(row["updated_at"]),
    )


def _hash_token(token: str) -> str:
    """SHA-256 hash of a bearer token. Never store tokens in plaintext."""
    return hashlib.sha256(token.encode()).hexdigest()


class PatientsMixin:
    """Database mixin for patient management and token resolution."""

    async def get_patient(self, patient_id: str) -> Patient | None:
        """Get a patient by ID."""
        async with self.db.execute(
            "SELECT * FROM patients WHERE patient_id = ?", (patient_id,)
        ) as cursor:
            row = await cursor.fetchone()
            return _row_to_patient(row) if row else None

    async def list_patients(self, active_only: bool = True) -> list[Patient]:
        """List all patients, optionally filtered to active only."""
        sql = "SELECT * FROM patients"
        if active_only:
            sql += " WHERE is_active = 1"
        sql += " ORDER BY created_at"
        async with self.db.execute(sql) as cursor:
            return [_row_to_patient(r) for r in await cursor.fetchall()]

    async def get_patient_by_slug(self, slug: str, *, active_only: bool = True) -> Patient | None:
        """Get a patient by human-readable slug (e.g. 'jana-testova').

        Defaults to active patients only (#509). Archived/deactivated patients
        used to be reachable through every MCP `patient_slug` flow because the
        resolver short-circuited on slug-only lookup. The default here flipped
        from "always return" to "only active" so any caller that needs to
        target an archived patient (admin recovery, audit) must opt in
        explicitly with `active_only=False`.
        """
        if active_only:
            sql = "SELECT * FROM patients WHERE slug = ? AND is_active = 1"
        else:
            sql = "SELECT * FROM patients WHERE slug = ?"
        async with self.db.execute(sql, (slug,)) as cursor:
            row = await cursor.fetchone()
            return _row_to_patient(row) if row else None

    async def resolve_patient_id(self, value: str, *, active_only: bool = True) -> str | None:
        """Resolve a patient identifier (UUID or slug) to a UUID patient_id.

        If *value* looks like a UUID (36 chars with hyphens), look up by patient_id.
        Otherwise, treat it as a slug. Returns the UUID string or None.

        `active_only` (#509) — defaults to True, propagated to the slug lookup
        so MCP and dashboard callers don't accidentally re-target an archived
        patient. UUID lookups still go through `get_patient(...)` which has no
        active filter; if needed, callers can check `Patient.is_active` after.
        """
        import re as _re

        _uuid_re = _re.compile(
            r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", _re.I
        )
        if _uuid_re.match(value):
            p = await self.get_patient(value)
            if p and active_only and not p.is_active:
                return None
            return p.patient_id if p else None
        p = await self.get_patient_by_slug(value, active_only=active_only)
        return p.patient_id if p else None

    async def resolve_default_patient(self) -> str:
        """Return the UUID of the first active patient (fallback for tokenless sessions)."""
        patients = await self.list_patients(active_only=True)
        return patients[0].patient_id if patients else ""

    async def insert_patient(
        self,
        patient: Patient,
        *,
        consent_version: str | None = None,
        consent_caller_hash: str | None = None,
        consent_by_admin: bool = False,
        consent_kind: str = "wizard",
        trial: dict[str, str] | None = None,
        signup_limit: int | None = None,
    ) -> Patient:
        """Create a new patient.

        If patient_id is not a UUID, it is treated as a slug and a UUID is generated.
        If slug is empty, the original patient_id value is used as the slug.

        With ``consent_version`` (#857) a ``patient_consents`` row is written in
        the same transaction, so a patient created through ``POST /api/patients``
        never exists without its consent record. ``consent_caller_hash`` is the
        keyed hash from ``secrets_keys.caller_email_hash``, never an e-mail.

        ``consent_kind`` (migration 097): ``wizard`` (default) or ``by_sending``
        (#950 phase 2). ``trial`` (``sender_hash``, ``source``,
        ``trial_ends_at``) also writes the ``trial_accounts`` row in the same
        transaction, so a welcome@ trial patient never exists without it.

        ``signup_limit`` (#1555, from ``capacity_limits.signup_limit``): the
        patient row is inserted only while fewer than that many patients were
        created in the rolling 24 hours, in ONE conditional statement (so two
        containers cannot both take the last slot); otherwise nothing is
        written and ``capacity_limits.SignupCapacityError`` is raised. None =
        no cap (the default).
        """
        from oncofiles import capacity_limits
        from oncofiles.patient_consent import CONSENT_KINDS

        if consent_kind not in CONSENT_KINDS:
            raise ValueError("unknown consent kind")
        import re as _re
        import uuid as _uuid

        _uuid_re = _re.compile(
            r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", _re.I
        )
        pid = patient.patient_id
        slug = patient.slug

        if not _uuid_re.match(pid):
            # Old-style slug passed as patient_id — generate a UUID
            if not slug:
                slug = pid
            pid = str(_uuid.uuid4())
        elif not slug:
            slug = pid  # fallback: use UUID as slug (not ideal but safe)

        # `patients.profile` (migration 039) is deliberately not written: it is a
        # legacy, unused column (#824). The patient type lives only in
        # `patient_context.patient_type`.
        values = (
            pid,
            slug,
            patient.display_name,
            patient.caregiver_email,
            patient.diagnosis_summary,
            int(patient.is_active),
            patient.preferred_lang,
        )
        columns = """INSERT INTO patients
               (patient_id, slug, display_name, caregiver_email, diagnosis_summary,
                is_active, preferred_lang)"""
        if signup_limit is None:
            async with self.db.execute(f"{columns} VALUES (?, ?, ?, ?, ?, ?, ?)", values):
                pass
        else:
            since = capacity_limits.window_start()
            async with self.db.execute(
                f"""{columns} SELECT ?, ?, ?, ?, ?, ?, ?
                   WHERE (SELECT COUNT(*) FROM patients WHERE created_at >= ?) < ?""",
                (*values, since, int(signup_limit)),
            ) as cursor:
                inserted = cursor.rowcount
            if not inserted:  # nothing was written
                capacity_limits.note_refused("signup")
                raise capacity_limits.SignupCapacityError()
        if consent_version:
            try:
                await self.db.execute(
                    """INSERT INTO patient_consents
                       (patient_id, consent_version, caller_email_hash, is_admin, kind)
                       VALUES (?, ?, ?, ?, ?)""",
                    (
                        pid,
                        consent_version,
                        consent_caller_hash,
                        int(bool(consent_by_admin)),
                        consent_kind,
                    ),
                )
            except Exception:
                await self.db.rollback()  # no patient without its consent record
                raise
        if trial is not None:
            try:
                await self.db.execute(
                    """INSERT INTO trial_accounts
                       (patient_id, sender_hash, source, trial_ends_at)
                       VALUES (?, ?, ?, ?)""",
                    (pid, trial["sender_hash"], trial["source"], trial["trial_ends_at"]),
                )
            except Exception:
                await self.db.rollback()  # no trial patient without its trial row
                raise
        await self.db.commit()
        if signup_limit is not None:
            try:
                count = await self.count_patients_created_since(capacity_limits.window_start())
                capacity_limits.note_count("signup", count, capacity_limits.signup_daily_max())
            except Exception:
                capacity_limits.note_count_failed("signup")
        return (await self.get_patient(pid)) or patient

    async def count_patients_created_since(self, since: str) -> int:
        """Patient rows created at or after ``since`` (``created_at`` text), any
        state: the #1555 sign-up budget's window."""
        async with self.db.execute(
            "SELECT COUNT(*) FROM patients WHERE created_at >= ?", (since,)
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0] or 0)

    async def count_patients_created_by(self, *, caller_hash: str, since: str | None = None) -> int:
        """Patients whose creation consent was given by this keyed caller hash
        (security review 2026-12-15: a per-account creation cap). ``since`` is
        an ISO instant; None counts all of them, archived included."""
        if not caller_hash:
            return 0
        sql = (
            "SELECT COUNT(DISTINCT patient_id) FROM patient_consents "
            "WHERE caller_email_hash = ? AND is_admin = 0"
        )
        params: list[Any] = [caller_hash]
        if since is not None:
            sql += " AND consented_at >= ?"
            params.append(since)
        async with self.db.execute(sql, tuple(params)) as cursor:
            row = await cursor.fetchone()
        return int(row[0] or 0)

    async def get_patient_consents(self, *, patient_id: str) -> list[dict[str, Any]]:
        """Consent rows of one patient, oldest first (#857). Never holds an e-mail."""
        async with self.db.execute(
            """SELECT id, patient_id, consent_version, consented_at, caller_email_hash, is_admin,
                      kind
               FROM patient_consents WHERE patient_id = ? ORDER BY id""",
            (patient_id,),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def update_patient(
        self,
        patient_id: str,
        *,
        display_name: str | None = None,
        caregiver_email: str | None = None,
        diagnosis_summary: str | None = None,
        is_active: bool | None = None,
        preferred_lang: str | None = None,
    ) -> Patient | None:
        """Update patient fields. Only non-None values are updated."""
        updates: list[str] = []
        params: list[Any] = []
        if display_name is not None:
            updates.append("display_name = ?")
            params.append(display_name)
        if caregiver_email is not None:
            # #1136 security review: a crafted address is never stored
            from oncofiles.lifecycle_mail import caregiver_email_error

            if caregiver_email.strip() and caregiver_email_error(caregiver_email):
                raise ValueError("caregiver_email holds an invalid e-mail address")
            updates.append("caregiver_email = ?")
            params.append(caregiver_email)
        if diagnosis_summary is not None:
            updates.append("diagnosis_summary = ?")
            params.append(diagnosis_summary)
        if is_active is not None:
            updates.append("is_active = ?")
            params.append(int(is_active))
        if preferred_lang is not None:
            updates.append("preferred_lang = ?")
            params.append(preferred_lang)
        if not updates:
            return await self.get_patient(patient_id)
        caregiver_changed = False
        if caregiver_email is not None:
            before = await self.get_patient(patient_id)
            old = (getattr(before, "caregiver_email", None) or "") if before else ""
            caregiver_changed = old.strip().lower() != caregiver_email.strip().lower()
        updates.append("updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')")
        params.append(patient_id)
        sql = f"UPDATE patients SET {', '.join(updates)} WHERE patient_id = ?"
        async with self.db.execute(sql, params):
            await self.db.commit()
        if caregiver_changed:
            # #950 quarantine: action links sent to the old caregiver address
            # stop working (resolve_link also re-checks the recipient).
            await self.void_quarantine_tokens(
                patient_id=patient_id,
                at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            )
        return await self.get_patient(patient_id)

    # ── Record targeting (#1557, migration 147) ─────────────────────────

    async def ensure_public_ref(self, patient_id: str) -> str | None:
        """The patient's ``public_ref``, generated on first read (never in bulk).

        A conditional UPDATE (``public_ref IS NULL``) so two readers never
        overwrite each other; a UNIQUE collision retries with a new value.
        None for an unknown patient.
        """
        import sqlite3

        from oncofiles.record_target import new_public_ref

        for _ in range(5):
            async with self.db.execute(
                "SELECT public_ref FROM patients WHERE patient_id = ?", (patient_id,)
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                return None
            if row["public_ref"]:
                return row["public_ref"]
            try:
                async with self.db.execute(
                    "UPDATE patients SET public_ref = ? "
                    "WHERE patient_id = ? AND public_ref IS NULL",
                    (new_public_ref(), patient_id),
                ):
                    pass
                await self.db.commit()
            except sqlite3.IntegrityError:
                await self.db.rollback()
        raise RuntimeError("public_ref could not be generated")

    async def set_patient_subject(
        self, patient_id: str, *, subject_kind: str, record_label: str | None = None
    ) -> Patient | None:
        """Set ``subject_kind`` and (when not None) ``record_label`` ('' clears it).

        Owner action from the dashboard only; callers validate the values
        (``record_target.subject_kind_error`` / ``clean_record_label``).
        """
        from oncofiles.record_target import SUBJECT_KINDS

        if subject_kind not in SUBJECT_KINDS:
            raise ValueError("subject_kind must be one of the vocabulary codes")
        sets = ["subject_kind = ?"]
        params: list[Any] = [subject_kind]
        if record_label is not None:
            sets.append("record_label = ?")
            params.append(record_label or None)
        sets.append("updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')")
        params.append(patient_id)
        async with self.db.execute(
            f"UPDATE patients SET {', '.join(sets)} WHERE patient_id = ?", params
        ):
            await self.db.commit()
        return await self.get_patient(patient_id)

    # ── Token management ─────────────────────────────────────────────────

    async def resolve_patient_from_token(self, token: str) -> str | None:
        """Resolve a bearer token to a patient_id via SHA-256 hash lookup.

        Returns patient_id if found and active, None otherwise.
        """
        token_hash = _hash_token(token)
        async with self.db.execute(
            """SELECT pt.patient_id FROM patient_tokens pt
               JOIN patients p ON p.patient_id = pt.patient_id
               WHERE pt.token_hash = ? AND pt.key_id IS NULL
                 AND pt.is_active = 1 AND p.is_active = 1""",
            (token_hash,),
        ) as cursor:
            row = await cursor.fetchone()
            return row["patient_id"] if row else None

    async def create_patient_token(self, patient_id: str, label: str = "") -> str:
        """Generate a new bearer token for a patient.

        Returns the plaintext token (shown once to the caller).
        Only the SHA-256 hash is stored in the database.
        """
        token = f"onco_{secrets.token_urlsafe(32)}"
        token_hash = _hash_token(token)
        async with self.db.execute(
            """INSERT INTO patient_tokens (patient_id, token_hash, label)
               VALUES (?, ?, ?)""",
            (patient_id, token_hash, label),
        ):
            await self.db.commit()
        logger.info(
            "Created token for patient %s (label=%s, hash=%s...)",
            patient_id,
            label,
            token_hash[:12],
        )
        return token

    async def revoke_patient_token(self, token: str) -> bool:
        """Revoke a token by marking it inactive. Returns True if found."""
        token_hash = _hash_token(token)
        async with self.db.execute(
            "UPDATE patient_tokens SET is_active = 0 WHERE token_hash = ?",
            (token_hash,),
        ) as cursor:
            await self.db.commit()
            return cursor.rowcount > 0

    async def revoke_patient_tokens(self, *, patient_id: str, label: str | None = None) -> int:
        """Soft-revoke the active tokens of ONE patient (#824); no plaintext needed.

        ``label`` narrows to tokens with exactly that label (``None`` = every
        active token of the patient). Sets ``is_active = 0``; rows are never
        deleted. Returns the number of tokens revoked.
        """
        if not patient_id:
            raise ValueError("revoke_patient_tokens requires a patient_id")
        sql = "UPDATE patient_tokens SET is_active = 0 WHERE patient_id = ? AND is_active = 1"
        params: list = [patient_id]
        if label is not None:
            sql += " AND label = ?"
            params.append(label)
        async with self.db.execute(sql, params) as cursor:
            await self.db.commit()
            count = cursor.rowcount
        logger.info(
            "Revoked %d token(s) for patient %s (label filter: %s)",
            count,
            patient_id,
            "yes" if label is not None else "no",
        )
        return count

    async def list_patient_tokens(
        self, *, patient_id: str, label: str | None = None, active_only: bool = False
    ) -> list[dict]:
        """List one patient's tokens WITHOUT any secret (#824).

        Returns id, label, created_at and is_active only: never the hash (not
        even a prefix) and never plaintext (which is not stored at all). The
        table has no last-used column.
        """
        if not patient_id:
            raise ValueError("list_patient_tokens requires a patient_id")
        sql = "SELECT id, label, created_at, is_active FROM patient_tokens WHERE patient_id = ?"
        params: list = [patient_id]
        if label is not None:
            sql += " AND label = ?"
            params.append(label)
        if active_only:
            sql += " AND is_active = 1"
        sql += " ORDER BY created_at, id"
        async with self.db.execute(sql, params) as cursor:
            return [
                {
                    "id": r["id"],
                    "label": r["label"],
                    "created_at": r["created_at"],
                    "is_active": bool(r["is_active"]),
                }
                for r in await cursor.fetchall()
            ]

    # ── Patient selection for OAuth (#291) ─────────────────────────────────

    async def get_patient_selection(self, owner_email: str) -> str | None:
        """Get the selected patient_id for an OAuth user, or None."""
        try:
            async with self.db.execute(
                "SELECT patient_id FROM patient_selection WHERE owner_email = ?",
                (owner_email,),
            ) as cursor:
                row = await cursor.fetchone()
                return row["patient_id"] if row else None
        except Exception:
            return None

    async def set_patient_selection(self, owner_email: str, patient_id: str) -> None:
        """Store the OAuth user's preferred patient."""
        await self.db.execute(
            """INSERT INTO patient_selection (owner_email, patient_id, updated_at)
               VALUES (?, ?, datetime('now'))
               ON CONFLICT(owner_email) DO UPDATE SET
                   patient_id = excluded.patient_id,
                   updated_at = excluded.updated_at""",
            (owner_email, patient_id),
        )
        await self.db.commit()

    async def get_patients_for_email(self, owner_email: str) -> list:
        """Get all active patients associated with an owner email."""
        patients = await self.list_patients(active_only=True)
        # Check which patients have OAuth tokens for this email
        patient_ids_for_email: set[str] = set()
        try:
            async with self.db.execute(
                "SELECT patient_id FROM oauth_tokens WHERE owner_email = ?",
                (owner_email,),
            ) as cursor:
                for row in await cursor.fetchall():
                    patient_ids_for_email.add(row["patient_id"])
        except Exception:
            pass
        # Return all active patients (owner has access to all their patients)
        # If we have OAuth mapping, prefer those; otherwise return all active
        if patient_ids_for_email:
            return [p for p in patients if p.patient_id in patient_ids_for_email]
        return patients

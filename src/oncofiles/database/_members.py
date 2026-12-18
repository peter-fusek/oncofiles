"""Patient members: read-only invitations (#1173, migration 120).

Raw rows only: the invited address arrives here already hashed and sealed
(``email_hash`` / ``email_enc``) and leaves the same way. Validation,
encryption, the mail and the access rules live in ``oncofiles.sharing``;
nothing else writes ``patient_members``.

Every owner-side helper takes a keyword-only ``patient_id`` and filters on it
in SQL, so a member id of another patient simply matches no row. The two
cross-patient reads are the lookups by the caller's OWN address hash
(``member_rows_for_email_hash`` and the acceptance at sign-in), which is the
point of the table. Nothing is ever deleted (#734): revoking sets
``status = 'revoked'`` and ``revoked_at``.
"""

from __future__ import annotations

from ._base import DatabaseBase
from ._tenant import require_patient_id

# vocab domains ``patient_member_role`` / ``patient_member_status``
# (oncofiles.vocab); the table's CHECK constraints hold the same values.
MEMBER_ROLES = ("viewer", "caregiver")
MEMBER_STATUSES = ("pending", "accepted", "declined", "revoked")
# vocab domain ``patient_member_mail_kind`` (table patient_member_mails)
MEMBER_MAIL_KINDS = ("invite", "resend", "retry")

_COLS = """id, patient_id, row_uuid, role, status, email_hash, email_enc, invited_by_hash,
           invited_at, expires_at, accepted_at, seen_at, declined_at, last_used_at,
           resent_at, resend_count,
           mail_deferred_at, mail_lang, mail_attempts, mail_failed_at, revoked_at,
           is_ai_connector_allowed, google_sub_hash, access_expires_at,
           created_at, updated_at"""

_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ','now')"


class PatientMembersMixin(DatabaseBase):
    async def insert_patient_member(
        self,
        *,
        patient_id: str,
        row_uuid: str,
        role: str,
        email_hash: str,
        email_enc: bytes,
        invited_by_hash: str | None,
        invited_at: str,
        expires_at: str,
        mail_lang: str | None = None,
        ai_connector_allowed: bool = False,
    ) -> int | None:
        """Insert one pending invitation; returns its id, or None when a live
        (pending / accepted) row for this patient and address already exists."""
        pid = require_patient_id(patient_id)
        if role not in MEMBER_ROLES:
            raise ValueError(f"unknown member role {role!r}")
        cursor = await self.db.execute(
            """INSERT INTO patient_members
                 (patient_id, row_uuid, role, status, email_hash, email_enc, invited_by_hash,
                  invited_at, expires_at, resend_count, mail_lang, mail_attempts,
                  is_ai_connector_allowed)
               VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?, 0, ?, 0, ?)
               ON CONFLICT DO NOTHING""",
            (
                pid,
                row_uuid,
                role,
                email_hash,
                email_enc,
                invited_by_hash,
                invited_at,
                expires_at,
                mail_lang,
                1 if ai_connector_allowed else 0,
            ),  # fmt: skip
        )
        await self.db.commit()
        if not cursor.rowcount:
            return None
        return cursor.lastrowid

    async def reserve_member_mail(
        self,
        *,
        patient_id: str,
        kind: str,
        invited_by_hash: str,
        email_hash: str,
        now: str,
        since: str,
        max_per_patient: int,
        max_per_inviter: int,
        max_per_inviter_address: int,
        max_per_patient_address: int,
        max_global_address_mails: int,
        only_if_mailed: bool = False,
        with_id: bool = False,
    ):
        """Reserve one invitation e-mail slot. ``None`` = refused (a cap of the
        caller's own tenant: per patient, per inviter, per (inviter, address),
        per (patient, address)); else whether the mail may go (``mailed``:
        False when the GLOBAL per-address cap is reached: it counts DISTINCT
        inviters with a mailed row for the address, an inviter who already has
        one is the same unit; the invitation stands, only its mail is
        deferred). ONE statement: the
        counts, the ``mailed`` decision and the insert are atomic in SQLite,
        so two parallel requests (or two containers) never both take the last
        slot. ``only_if_mailed`` (the retry loop): reserve only when the mail
        may go now, so a retry that must wait writes nothing."""
        pid = require_patient_id(patient_id)
        if kind not in MEMBER_MAIL_KINDS:
            raise ValueError(f"unknown member mail kind {kind!r}")
        # the global budget: an inviter with a mailed row for the address in
        # the window is the same unit; else distinct inviters under the cap
        global_ok = """(EXISTS (SELECT 1 FROM patient_member_mails
                          WHERE email_hash = ? AND invited_by_hash = ? AND mailed = 1
                          AND reserved_at >= ? AND released_at IS NULL)
                        OR (SELECT COUNT(DISTINCT invited_by_hash) FROM patient_member_mails
                             WHERE email_hash = ? AND mailed = 1
                          AND reserved_at >= ? AND released_at IS NULL) < ?)"""
        global_params = (
            email_hash, invited_by_hash, since, email_hash, since, max_global_address_mails,
        )  # fmt: skip
        extra = f" AND {global_ok}" if only_if_mailed else ""
        cursor = await self.db.execute(
            f"""INSERT INTO patient_member_mails
                 (patient_id, kind, invited_by_hash, email_hash, mailed, reserved_at)
               SELECT ?, ?, ?, ?, CASE WHEN {global_ok} THEN 1 ELSE 0 END, ?
                WHERE (SELECT COUNT(*) FROM patient_member_mails
                        WHERE patient_id = ?
                          AND reserved_at >= ? AND released_at IS NULL) < ?
                  AND (SELECT COUNT(*) FROM patient_member_mails
                        WHERE invited_by_hash = ?
                          AND reserved_at >= ? AND released_at IS NULL) < ?
                  AND (SELECT COUNT(*) FROM patient_member_mails
                        WHERE invited_by_hash = ? AND email_hash = ?
                          AND reserved_at >= ? AND released_at IS NULL) < ?
                  AND (SELECT COUNT(*) FROM patient_member_mails
                        WHERE patient_id = ? AND email_hash = ?
                          AND reserved_at >= ? AND released_at IS NULL) < ?{extra}""",
            (
                pid, kind, invited_by_hash, email_hash,
                *global_params,
                now,
                pid, since, max_per_patient,
                invited_by_hash, since, max_per_inviter,
                invited_by_hash, email_hash, since, max_per_inviter_address,
                pid, email_hash, since, max_per_patient_address,
                *(global_params if only_if_mailed else ()),
            ),
        )  # fmt: skip
        await self.db.commit()
        if not cursor.rowcount:
            return None
        async with self.db.execute(
            "SELECT mailed FROM patient_member_mails WHERE id = ?", (cursor.lastrowid,)
        ) as cur:
            row = await cur.fetchone()
        mailed = bool(row[0]) if row else False
        return (int(cursor.lastrowid), mailed) if with_id else mailed

    async def live_patient_member_exists(self, *, patient_id: str, email_hash: str) -> bool:
        async with self.db.execute(
            "SELECT 1 FROM patient_members WHERE patient_id = ? AND email_hash = ? "
            "AND status IN ('pending', 'accepted') LIMIT 1",
            (patient_id, email_hash),
        ) as cursor:
            return await cursor.fetchone() is not None

    async def list_patient_members(self, *, patient_id: str) -> list[dict]:
        """Every member row of the patient (revoked included), newest first."""
        async with self.db.execute(
            f"SELECT {_COLS} FROM patient_members WHERE patient_id = ? ORDER BY id DESC",
            (patient_id,),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def get_patient_member(self, member_id: int, *, patient_id: str) -> dict | None:
        async with self.db.execute(
            f"SELECT {_COLS} FROM patient_members WHERE id = ? AND patient_id = ?",
            (member_id, patient_id),
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def count_patient_members(
        self, *, patient_id: str, live_only: bool = False, invited_since: str | None = None
    ) -> int:
        sql = "SELECT COUNT(*) FROM patient_members WHERE patient_id = ?"
        params: list = [patient_id]
        if live_only:
            sql += " AND status IN ('pending', 'accepted')"
        if invited_since is not None:
            sql += " AND invited_at >= ?"
            params.append(invited_since)
        async with self.db.execute(sql, params) as cursor:
            return int((await cursor.fetchone())[0])

    async def mark_patient_member_resent(
        self, member_id: int, *, patient_id: str, resent_at: str, expires_at: str
    ) -> bool:
        """A resend of a PENDING invitation: new expiry, count + 1."""
        cursor = await self.db.execute(
            f"""UPDATE patient_members
                   SET resent_at = ?, expires_at = ?, resend_count = resend_count + 1,
                       mail_attempts = 0, mail_failed_at = NULL,
                       updated_at = {_NOW}
                 WHERE id = ? AND patient_id = ? AND status = 'pending'""",
            (resent_at, expires_at, member_id, patient_id),
        )
        await self.db.commit()
        return bool(cursor.rowcount)

    async def set_member_mail_deferred(
        self, member_id: int, *, patient_id: str, deferred_at: str | None
    ) -> None:
        """Record that the last invitation mail was deferred (an instant) or
        went out (None)."""
        await self.db.execute(
            f"""UPDATE patient_members SET mail_deferred_at = ?, updated_at = {_NOW}
                 WHERE id = ? AND patient_id = ?""",
            (deferred_at, member_id, patient_id),
        )
        await self.db.commit()

    async def release_member_mail(self, slot_id: int, *, now: str) -> bool:
        """Release one reserved slot whose send failed: it stops counting
        toward every cap (one conditional UPDATE; nothing is deleted)."""
        cursor = await self.db.execute(
            "UPDATE patient_member_mails SET released_at = ? WHERE id = ? AND released_at IS NULL",
            (now, slot_id),
        )
        await self.db.commit()
        return cursor.rowcount == 1

    async def note_member_mail_attempt(
        self, member_id: int, *, patient_id: str, ok: bool, now: str, max_attempts: int
    ) -> None:
        """Count one attempted send (success or failure). A success clears the
        owed mail; a failure keeps it owed until ``max_attempts``, then sets
        ``mail_failed_at`` (no more retries; server side only)."""
        await self.db.execute(
            f"""UPDATE patient_members
                   SET mail_attempts = mail_attempts + 1,
                       mail_deferred_at = CASE WHEN ? THEN NULL
                                               ELSE COALESCE(mail_deferred_at, ?) END,
                       mail_failed_at = CASE WHEN NOT ? AND mail_attempts + 1 >= ? THEN ?
                                             ELSE mail_failed_at END,
                       updated_at = {_NOW}
                 WHERE id = ? AND patient_id = ?""",
            (int(ok), now, int(ok), max_attempts, now, member_id, patient_id),
        )
        await self.db.commit()

    async def claim_deferred_member(self, member_id: int, *, patient_id: str, now: str) -> bool:
        """True only when the invitation is STILL pending, unexpired and owes
        its mail (one conditional UPDATE that must hit exactly one row), right
        before the retry sends: a revoke or an expiry in between stops it."""
        cursor = await self.db.execute(
            f"""UPDATE patient_members SET updated_at = {_NOW}
                 WHERE id = ? AND patient_id = ? AND status = 'pending' AND expires_at > ?
                   AND mail_deferred_at IS NOT NULL AND mail_failed_at IS NULL""",
            (member_id, patient_id, now),
        )
        await self.db.commit()
        return cursor.rowcount == 1

    async def deferred_member_mails(self, *, now: str, limit: int) -> list[dict]:
        """Pending, unexpired invitations whose mail is still owed (the retry
        loop; cross-patient by design, oldest first). Rows of archived
        patients are left alone."""
        async with self.db.execute(
            """SELECT m.id, m.patient_id, m.row_uuid, m.email_hash, m.email_enc,
                      m.invited_by_hash, m.expires_at, m.mail_lang, m.mail_attempts
                 FROM patient_members m JOIN patients p ON p.patient_id = m.patient_id
                WHERE m.status = 'pending' AND m.mail_deferred_at IS NOT NULL
                  AND m.mail_failed_at IS NULL
                  AND m.expires_at > ? AND p.is_active = 1
                ORDER BY m.mail_deferred_at, m.id LIMIT ?""",
            (now, limit),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def set_member_mail_lang(self, member_id: int, *, patient_id: str, lang: str) -> None:
        await self.db.execute(
            f"UPDATE patient_members SET mail_lang = ?, updated_at = {_NOW} "
            "WHERE id = ? AND patient_id = ?",
            (lang, member_id, patient_id),
        )
        await self.db.commit()

    async def revoke_patient_member(
        self, member_id: int, *, patient_id: str, revoked_at: str
    ) -> bool:
        """Revoke a live row (pending or accepted). False when already revoked
        or not this patient's."""
        cursor = await self.db.execute(
            f"""UPDATE patient_members
                   SET status = 'revoked', revoked_at = ?, updated_at = {_NOW}
                 WHERE id = ? AND patient_id = ? AND status IN ('pending', 'accepted')""",
            (revoked_at, member_id, patient_id),
        )
        await self.db.commit()
        return bool(cursor.rowcount)

    async def mark_patient_members_seen(self, *, email_hash: str, now: str) -> int:
        """At a sign-in of this address hash: mark its pending, unexpired
        invitations as seen (visible to this account). Never accepts."""
        cursor = await self.db.execute(
            f"""UPDATE patient_members SET seen_at = ?, updated_at = {_NOW}
                 WHERE email_hash = ? AND status = 'pending' AND expires_at > ?
                   AND seen_at IS NULL""",
            (now, email_hash, now),
        )
        await self.db.commit()
        return int(cursor.rowcount or 0)

    async def invitations_for_email_hash(self, *, email_hash: str, now: str) -> list[dict]:
        """Pending, unexpired invitations of this address hash on ACTIVE
        patients, with the patient's display name (the invitee's card)."""
        async with self.db.execute(
            """SELECT m.id, m.invited_at, m.expires_at, p.display_name
                 FROM patient_members m JOIN patients p ON p.patient_id = m.patient_id
                WHERE m.email_hash = ? AND m.status = 'pending' AND m.expires_at > ?
                  AND p.is_active = 1
                ORDER BY m.id""",
            (email_hash, now),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def decide_invitation(
        self,
        member_id: int,
        *,
        email_hash: str,
        accept: bool,
        now: str,
        google_sub_hash: str | None = None,
        access_expires_at: str | None = None,
    ) -> str:
        """The invitee's own decision on one invitation (exact address hash).
        ``done`` | ``already`` (the same decision was made before) |
        ``not_found`` (another address, expired, revoked, the other decision,
        an archived patient: one answer). An acceptance records the keyed
        Google-sub hash and the access end (#1219) in the same UPDATE; it
        refuses without a sub hash (no grant could ever be used)."""
        target = "accepted" if accept else "declined"
        col = "accepted_at" if accept else "declined_at"
        if accept and not google_sub_hash:
            raise ValueError("an acceptance needs the Google sub hash (#1219)")
        extra = ", google_sub_hash = ?, access_expires_at = ?" if accept else ""
        extra_params = (google_sub_hash, access_expires_at) if accept else ()
        cursor = await self.db.execute(
            f"""UPDATE patient_members SET status = ?, {col} = ?{extra}, updated_at = {_NOW}
                 WHERE id = ? AND email_hash = ? AND status = 'pending' AND expires_at > ?
                   AND patient_id IN (SELECT patient_id FROM patients WHERE is_active = 1)""",
            (target, now, *extra_params, member_id, email_hash, now),
        )
        await self.db.commit()
        if cursor.rowcount == 1:
            return "done"
        async with self.db.execute(
            "SELECT status FROM patient_members WHERE id = ? AND email_hash = ?",
            (member_id, email_hash),
        ) as cur:
            row = await cur.fetchone()
        return "already" if row and row[0] == target else "not_found"

    async def member_rows_for_email_hash(self, *, email_hash: str) -> list[dict]:
        """Accepted rows of this address hash on ACTIVE patients (the viewer's
        grants), oldest first. The Google-sub, expiry and AI-connector checks
        (#1217, #1219) are applied by ``sharing.viewer_grants``."""
        async with self.db.execute(
            """SELECT m.id, m.patient_id, m.role, p.caregiver_email,
                      m.google_sub_hash, m.access_expires_at, m.is_ai_connector_allowed
                 FROM patient_members m
                 JOIN patients p ON p.patient_id = m.patient_id
                WHERE m.email_hash = ? AND m.status = 'accepted' AND p.is_active = 1
                ORDER BY m.id""",
            (email_hash,),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def touch_patient_member(self, member_id: int, *, now: str, not_after: str) -> bool:
        """``last_used_at = now`` when it is unset or older than ``not_after``
        (the at-most-once-an-hour rule lives in SQL, so two containers agree)."""
        cursor = await self.db.execute(
            f"""UPDATE patient_members SET last_used_at = ?, updated_at = {_NOW}
                 WHERE id = ? AND status = 'accepted'
                   AND (last_used_at IS NULL OR last_used_at < ?)""",
            (now, member_id, not_after),
        )
        await self.db.commit()
        return bool(cursor.rowcount)

    async def set_member_ai_connector(
        self, member_id: int, *, patient_id: str, allowed: bool
    ) -> bool:
        """The owner allows / forbids the viewer's own AI connector (#1217) on
        a live (pending or accepted) row of this patient."""
        cursor = await self.db.execute(
            f"""UPDATE patient_members SET is_ai_connector_allowed = ?, updated_at = {_NOW}
                 WHERE id = ? AND patient_id = ? AND status IN ('pending', 'accepted')""",
            (1 if allowed else 0, member_id, patient_id),
        )
        await self.db.commit()
        return bool(cursor.rowcount)

    async def renew_member_access(
        self, member_id: int, *, patient_id: str, access_expires_at: str
    ) -> bool:
        """The owner renews an ACCEPTED access of this patient (#1219): a new
        end, also for an access that already lapsed (the sub binding stays)."""
        cursor = await self.db.execute(
            f"""UPDATE patient_members SET access_expires_at = ?, updated_at = {_NOW}
                 WHERE id = ? AND patient_id = ? AND status = 'accepted'""",
            (access_expires_at, member_id, patient_id),
        )
        await self.db.commit()
        return bool(cursor.rowcount)

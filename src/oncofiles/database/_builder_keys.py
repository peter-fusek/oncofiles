"""Builder keys in ``patient_tokens`` (#1386 stage 1, migration 132).

Raw rows only: the key arrives here already hashed (keyed HMAC) and is never
stored in clear. Every rule lives in ``oncofiles.builder_keys``.

A builder key row has ``key_id`` set; a legacy ``onco_*`` row has it NULL.
Owner-side helpers take a keyword-only ``patient_id`` and filter on it in SQL
(a key id of another patient matches no row). The one cross-patient read is
``get_builder_key_auth_row`` by the key id inside the presented key, which
``builder_keys.authenticate`` then checks against the keyed hash. Nothing is
ever deleted (#734): revoke sets ``revoked_at`` and ``is_active = 0``.
"""

from __future__ import annotations

from ._base import DatabaseBase
from ._tenant import require_patient_id

_COLS = """id, patient_id, label, is_active, created_at, key_id, key_kind, scope,
           expires_at, last_used_at, revoked_at, created_by_hash"""


class BuilderKeysMixin(DatabaseBase):
    async def insert_builder_key(
        self,
        *,
        patient_id: str,
        token_hash: str,
        label: str,
        key_id: str,
        key_kind: str,
        scope: str,
        created_at: str,
        expires_at: str,
        created_by_hash: str,
    ) -> int:
        pid = require_patient_id(patient_id)
        cursor = await self.db.execute(
            """INSERT INTO patient_tokens
                 (patient_id, token_hash, label, is_active, created_at, key_id, key_kind,
                  scope, expires_at, created_by_hash)
               VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?)""",
            (
                pid,
                token_hash,
                label or "",
                created_at,
                key_id,
                key_kind,
                scope,
                expires_at,
                created_by_hash,
            ),
        )
        await self.db.commit()
        return int(cursor.lastrowid)

    async def get_builder_key_auth_row(self, key_id: str) -> dict | None:
        """The row of ``key_id`` with its patient's state (for authentication)."""
        async with self.db.execute(
            """SELECT pt.id, pt.patient_id, pt.token_hash, pt.is_active, pt.key_kind,
                      pt.scope, pt.expires_at, pt.last_used_at, pt.revoked_at,
                      pt.created_by_hash, p.caregiver_email, p.is_active AS patient_active
               FROM patient_tokens pt JOIN patients p ON p.patient_id = pt.patient_id
               WHERE pt.key_id = ?""",
            (key_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def touch_builder_key(self, key_id: str, *, used_at: str, cutoff: str) -> None:
        """``last_used_at`` = ``used_at`` unless it is newer than ``cutoff``."""
        await self.db.execute(
            """UPDATE patient_tokens SET last_used_at = ?
               WHERE key_id = ? AND (last_used_at IS NULL OR last_used_at < ?)""",
            (used_at, key_id, cutoff),
        )
        await self.db.commit()

    async def list_builder_keys(self, *, patient_id: str) -> list[dict]:
        async with self.db.execute(
            f"""SELECT {_COLS} FROM patient_tokens
                WHERE patient_id = ? AND key_id IS NOT NULL ORDER BY id DESC""",
            (patient_id,),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def get_builder_key(self, key_id: str, *, patient_id: str) -> dict | None:
        async with self.db.execute(
            f"SELECT {_COLS} FROM patient_tokens WHERE key_id = ? AND patient_id = ?",
            (key_id, patient_id),
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def count_builder_keys(
        self, *, patient_id: str, live_at: str | None = None, created_since: str | None = None
    ) -> int:
        """Keys of the patient that are live at ``live_at`` and/or created since."""
        sql = "SELECT COUNT(*) FROM patient_tokens WHERE patient_id = ? AND key_id IS NOT NULL"
        params: list = [patient_id]
        if live_at is not None:
            sql += " AND is_active = 1 AND revoked_at IS NULL AND expires_at > ?"
            params.append(live_at)
        if created_since is not None:
            sql += " AND created_at >= ?"
            params.append(created_since)
        async with self.db.execute(sql, params) as cursor:
            row = await cursor.fetchone()
        return int(row[0] or 0)

    async def revoke_builder_key(self, key_id: str, *, patient_id: str, revoked_at: str) -> bool:
        pid = require_patient_id(patient_id)
        cursor = await self.db.execute(
            """UPDATE patient_tokens SET is_active = 0, revoked_at = ?
               WHERE key_id = ? AND patient_id = ? AND revoked_at IS NULL""",
            (revoked_at, key_id, pid),
        )
        await self.db.commit()
        return cursor.rowcount > 0

    async def list_legacy_patient_tokens(self, *, patient_id: str) -> list[dict]:
        """The patient's ``onco_*`` rows (``key_id IS NULL``); never the hash."""
        async with self.db.execute(
            """SELECT id, label, created_at, is_active FROM patient_tokens
               WHERE patient_id = ? AND key_id IS NULL ORDER BY created_at, id""",
            (patient_id,),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def revoke_legacy_patient_token(self, token_id: int, *, patient_id: str) -> bool | None:
        """Soft-revoke one legacy token. None = not this patient's legacy token,
        False = already inactive, True = revoked now."""
        pid = require_patient_id(patient_id)
        async with self.db.execute(
            """SELECT is_active FROM patient_tokens
               WHERE id = ? AND patient_id = ? AND key_id IS NULL""",
            (token_id, pid),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        if not row[0]:
            return False
        await self.db.execute(
            "UPDATE patient_tokens SET is_active = 0 WHERE id = ? AND patient_id = ?",
            (token_id, pid),
        )
        await self.db.commit()
        return True

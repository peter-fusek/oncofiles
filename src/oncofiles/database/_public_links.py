"""Public read-only links (#1173 slice B, migration 122).

Raw rows only: the token arrives here already hashed (``token_hash``) and is
never stored in clear. Creation, the page and every rule live in
``oncofiles.public_links``; nothing else writes ``public_links``.

Owner-side helpers take a keyword-only ``patient_id`` and filter on it in SQL
(a link id of another patient matches no row). The one cross-patient read is
``live_public_link`` by the keyed hash of the token itself, which is the
point of the link. Nothing is ever deleted (#734): revoke sets ``revoked_at``.
"""

from __future__ import annotations

from ._base import DatabaseBase
from ._tenant import require_patient_id

_COLS = """id, patient_id, token_hash, label, created_by_hash, created_at, expires_at,
           revoked_at, last_used_at, view_count, updated_at"""

_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ','now')"


class PublicLinksMixin(DatabaseBase):
    async def insert_public_link(
        self,
        *,
        patient_id: str,
        token_hash: str,
        label: str | None,
        created_by_hash: str | None,
        created_at: str,
        expires_at: str | None,
    ) -> int:
        pid = require_patient_id(patient_id)
        cursor = await self.db.execute(
            """INSERT INTO public_links
                 (patient_id, token_hash, label, created_by_hash, created_at, expires_at,
                  view_count)
               VALUES (?, ?, ?, ?, ?, ?, 0)""",
            (pid, token_hash, label, created_by_hash, created_at, expires_at),
        )
        await self.db.commit()
        return int(cursor.lastrowid)

    async def list_public_links(self, *, patient_id: str) -> list[dict]:
        async with self.db.execute(
            f"SELECT {_COLS} FROM public_links WHERE patient_id = ? ORDER BY id DESC",
            (patient_id,),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def get_public_link(self, link_id: int, *, patient_id: str) -> dict | None:
        async with self.db.execute(
            f"SELECT {_COLS} FROM public_links WHERE id = ? AND patient_id = ?",
            (link_id, patient_id),
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def count_public_links(
        self, *, patient_id: str, live_at: str | None = None, created_since: str | None = None
    ) -> int:
        sql = "SELECT COUNT(*) FROM public_links WHERE patient_id = ?"
        params: list = [patient_id]
        if live_at is not None:
            sql += " AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > ?)"
            params.append(live_at)
        if created_since is not None:
            sql += " AND created_at >= ?"
            params.append(created_since)
        async with self.db.execute(sql, params) as cursor:
            return int((await cursor.fetchone())[0])

    async def revoke_public_link(self, link_id: int, *, patient_id: str, revoked_at: str) -> bool:
        cursor = await self.db.execute(
            f"""UPDATE public_links SET revoked_at = ?, updated_at = {_NOW}
                 WHERE id = ? AND patient_id = ? AND revoked_at IS NULL""",
            (revoked_at, link_id, patient_id),
        )
        await self.db.commit()
        return bool(cursor.rowcount)

    async def live_public_link(self, *, token_hash: str, now: str) -> dict | None:
        """The row of this token hash when not revoked, not expired and its
        patient is active; else None."""
        async with self.db.execute(
            """SELECT l.id, l.patient_id, l.label, l.expires_at
                 FROM public_links l JOIN patients p ON p.patient_id = l.patient_id
                WHERE l.token_hash = ? AND l.revoked_at IS NULL
                  AND (l.expires_at IS NULL OR l.expires_at > ?) AND p.is_active = 1""",
            (token_hash, now),
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def count_public_link_view(self, link_id: int, *, now: str) -> None:
        await self.db.execute(
            f"""UPDATE public_links
                   SET view_count = view_count + 1, last_used_at = ?, updated_at = {_NOW}
                 WHERE id = ? AND revoked_at IS NULL""",
            (now, link_id),
        )
        await self.db.commit()

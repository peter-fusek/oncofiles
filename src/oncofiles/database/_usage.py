"""Daily usage counters (#709): ``usage_daily`` rows, counts only."""

from __future__ import annotations

from ._tenant import require_patient_id


class UsageDailyMixin:
    """Upsert and read of ``usage_daily`` (patient, UTC day, signal, count)."""

    async def bump_usage_daily(self, *, patient_id: str, day: str, signal: str, n: int = 1) -> None:
        """Add ``n`` to one counter (one statement, committed)."""
        pid = require_patient_id(patient_id)
        await self.db.execute(
            "INSERT INTO usage_daily (patient_id, usage_date, signal, event_count) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(patient_id, usage_date, signal) DO UPDATE SET "
            "event_count = event_count + excluded.event_count, "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')",
            (pid, day, signal, int(n)),
        )
        await self.db.commit()

    async def usage_daily_rows(self, *, since: str, patient_id: str | None = None) -> list[dict]:
        """``{patient_id, usage_date, signal, event_count}`` from ``since`` (ISO date) on.

        Every patient when ``patient_id`` is None (the admin adoption view);
        bounded by the date window.
        """
        sql = (
            "SELECT patient_id, usage_date, signal, event_count FROM usage_daily "
            "WHERE usage_date >= ?"
        )
        params: list = [since]
        if patient_id is not None:
            sql += " AND patient_id = ?"
            params.append(patient_id)
        sql += " ORDER BY usage_date, patient_id, signal"
        async with self.db.execute(sql, params) as cur:
            return [dict(r) for r in await cur.fetchall()]

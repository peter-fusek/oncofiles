"""AI-channel funnel rollup (#1556): ``discovery_daily``.

Counts only. The flush (``oncofiles.ai_channels.flush``) upserts one row per
(day, signal, class code) and commits once. Not patient data.
"""

from __future__ import annotations


class DiscoveryMixin:
    """Upsert of the AI-channel counters and a bounded read."""

    async def flush_discovery_daily(self, rows: list[dict]) -> int:
        """Add ``rows`` (``ai_channels.drain`` shape) to the rollup; one commit.
        Returns how many rows were written."""
        n = 0
        try:
            for r in rows:
                await self.db.execute(
                    "INSERT INTO discovery_daily (usage_date, signal, class_code, event_count) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(usage_date, signal, class_code) DO UPDATE SET "
                    "event_count = event_count + excluded.event_count, "
                    "updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')",
                    (r["usage_date"], r["signal"], r["class_code"], int(r["event_count"])),
                )
                n += 1
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return n

    async def discovery_daily_rows(self, *, since: str) -> list[dict]:
        """Every rollup row from ``since`` (ISO date) on (days x signals x classes)."""
        async with self.db.execute(
            "SELECT usage_date, signal, class_code, event_count FROM discovery_daily "
            "WHERE usage_date >= ? ORDER BY usage_date, signal, class_code",
            (since,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

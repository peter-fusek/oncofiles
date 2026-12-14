"""Local-model usage rollups (#1423): ``llm_usage_daily`` and ``llm_usage_system_daily``.

Counts only. The flush (``oncofiles.llm_usage.flush``) upserts one row per
(day, model alias, caller code, lane[, patient]) and commits once; the admin
view reads aggregates bounded by a date window, one statement at a time.
"""

from __future__ import annotations

from oncofiles.constants import SYSTEM_NO_PATIENT

from ._tenant import require_patient_id

_COUNTS = "call_count, prompt_tokens, completion_tokens, reasoning_tokens, model_seconds"
_ADD = (
    "call_count = call_count + excluded.call_count, "
    "prompt_tokens = prompt_tokens + excluded.prompt_tokens, "
    "completion_tokens = completion_tokens + excluded.completion_tokens, "
    "reasoning_tokens = reasoning_tokens + excluded.reasoning_tokens, "
    "model_seconds = model_seconds + excluded.model_seconds, "
    "updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
)
# Patients per IN (...) lookup (far below SQLite's variable limit).
_PID_CHUNK = 200


class LlmUsageMixin:
    """Upserts of the local-model usage rollups and the admin view's reads."""

    async def _known_patient_ids(self, pids: list[str]) -> set[str]:
        known: set[str] = set()
        for i in range(0, len(pids), _PID_CHUNK):
            chunk = pids[i : i + _PID_CHUNK]
            marks = ", ".join("?" for _ in chunk)
            async with self.db.execute(
                f"SELECT patient_id FROM patients WHERE patient_id IN ({marks})", chunk
            ) as cur:
                known.update(r[0] for r in await cur.fetchall())
        return known

    async def flush_llm_usage(self, rows: list[dict]) -> tuple[int, int]:
        """Add ``rows`` (``llm_usage.drain`` shape) to the rollups; one commit.

        A row of ``SYSTEM_NO_PATIENT`` or of a patient id the DB does not know
        (erased meanwhile, a test id) goes to ``llm_usage_system_daily``.
        Returns (patient rows, system rows) written."""
        pids = sorted({r["patient_id"] for r in rows if r["patient_id"] != SYSTEM_NO_PATIENT})
        known = await self._known_patient_ids(pids) if pids else set()
        n_patient = n_system = 0
        try:
            for r in rows:
                counts = (
                    int(r["call_count"]), int(r["prompt_tokens"]), int(r["completion_tokens"]),
                    int(r["reasoning_tokens"]), float(r["model_seconds"]),
                )  # fmt: skip
                key = (r["usage_date"], r["model_alias"], r["caller_code"], r["lane"])
                if r["patient_id"] in known:
                    pid = require_patient_id(r["patient_id"])
                    await self.db.execute(
                        "INSERT INTO llm_usage_daily (patient_id, usage_date, model_alias, "
                        f"caller_code, lane, {_COUNTS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(patient_id, usage_date, model_alias, caller_code, lane) "
                        f"DO UPDATE SET {_ADD}",
                        (pid, *key, *counts),
                    )
                    n_patient += 1
                else:
                    await self.db.execute(
                        "INSERT INTO llm_usage_system_daily (usage_date, model_alias, "
                        f"caller_code, lane, {_COUNTS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(usage_date, model_alias, caller_code, lane) "
                        f"DO UPDATE SET {_ADD}",
                        (*key, *counts),
                    )
                    n_system += 1
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return n_patient, n_system

    async def llm_usage_rows(self, *, since: str) -> list[dict]:
        """Every rollup row from ``since`` (ISO date) on, patient rows first,
        then the system rows with ``patient_id`` None. Bounded by the window:
        days x models x callers x lanes x patients."""
        out: list[dict] = []
        async with self.db.execute(
            f"SELECT usage_date, model_alias, caller_code, lane, patient_id, {_COUNTS} "
            "FROM llm_usage_daily WHERE usage_date >= ? ORDER BY usage_date",
            (since,),
        ) as cur:
            out.extend(dict(r) for r in await cur.fetchall())
        async with self.db.execute(
            f"SELECT usage_date, model_alias, caller_code, lane, NULL AS patient_id, {_COUNTS} "
            "FROM llm_usage_system_daily WHERE usage_date >= ? ORDER BY usage_date",
            (since,),
        ) as cur:
            out.extend(dict(r) for r in await cur.fetchall())
        return out

    async def llm_usage_patient_labels(self, pids: list[str]) -> dict[str, dict]:
        """``{patient_id: {slug, display_name}}`` for the admin view (any state)."""
        out: dict[str, dict] = {}
        for i in range(0, len(pids), _PID_CHUNK):
            chunk = pids[i : i + _PID_CHUNK]
            marks = ", ".join("?" for _ in chunk)
            async with self.db.execute(
                "SELECT patient_id, slug, display_name FROM patients "
                f"WHERE patient_id IN ({marks})",
                chunk,
            ) as cur:
                for r in await cur.fetchall():
                    out[r["patient_id"]] = {"slug": r["slug"], "display_name": r["display_name"]}
        return out

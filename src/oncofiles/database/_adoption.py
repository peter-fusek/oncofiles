"""#709 adoption: the admin overview's reads and the retention statements.

Reads are aggregate and bounded by a date window; every statement runs one at
a time on the single connection. The two deletes are the #709 retention
(maintainer decision 2026-12-04): raw ``activity_log`` rows after 180 days,
``usage_daily`` rollups after 13 months, in chunks committed per chunk,
reached only from ``adoption_retention.adoption_retention_iteration`` (the
#734 lock allowlists exactly that path).
"""

from __future__ import annotations

from oncofiles import adoption_sql as q


class AdoptionMixin:
    """Aggregate reads for ``/api/admin/adoption`` and the retention deletes."""

    # ── retention ───────────────────────────────────────────────────────

    async def count_adoption_retention(
        self, *, activity_cutoff: str, usage_cutoff: str
    ) -> dict[str, int]:
        """Rows each retention step WOULD delete (counts only)."""
        out = {}
        for key, table, where, cut in (
            ("would_delete_activity", "activity_log", q.ACTIVITY_WHERE, activity_cutoff),
            ("would_delete_usage", "usage_daily", q.USAGE_WHERE, usage_cutoff),
            ("would_delete_llm_usage", "llm_usage_daily", q.LLM_USAGE_WHERE, usage_cutoff),
            (
                "would_delete_llm_usage_system",
                "llm_usage_system_daily",
                q.LLM_USAGE_WHERE,
                usage_cutoff,
            ),
            ("would_delete_discovery", "discovery_daily", q.DISCOVERY_WHERE, usage_cutoff),
        ):
            async with self.db.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {where}", (cut,)
            ) as cur:
                row = await cur.fetchone()
            out[key] = int(row[0]) if row else 0
        return out

    async def _delete_chunks(self, sql: str, cutoff: str) -> int:
        total = 0
        while True:
            cur = await self.db.execute(sql, (cutoff, q.CHUNK_ROWS))
            n = cur.rowcount or 0
            await self.db.commit()
            total += n
            if n < q.CHUNK_ROWS:
                return total

    async def delete_expired_activity_log(self, *, activity_cutoff: str) -> int:
        """#709: raw activity rows older than 180 days, in chunks; returns the count."""
        return await self._delete_chunks(q.delete_activity_sql(), activity_cutoff)

    async def delete_expired_usage_daily(self, *, usage_cutoff: str) -> int:
        """#709: daily usage rollups older than 13 months, in chunks; returns the count."""
        return await self._delete_chunks(q.delete_usage_sql(), usage_cutoff)

    async def delete_expired_llm_usage(self, *, usage_cutoff: str) -> int:
        """#1423: local-model usage rollups older than 13 months (both tables),
        and the #1556 AI-channel rollup ``discovery_daily``, in chunks; returns
        the count."""
        total = 0
        for table in q.LLM_USAGE_TABLES:
            total += await self._delete_chunks(q.delete_llm_usage_sql(table), usage_cutoff)
        # #1556: the AI-channel funnel rollup follows the same 13-month rule
        # in the same step (no new deletion path reachable from the loop).
        total += await self._delete_chunks(q.delete_discovery_sql(), usage_cutoff)
        return total

    # ── overview reads (admin only; counts, codes, ids of patients) ─────

    async def adoption_patients(self) -> list[dict]:
        """Active patients: id, slug, display name, created_at, trial flag."""
        async with self.db.execute(
            "SELECT p.patient_id, p.slug, p.display_name, p.created_at, "
            "EXISTS (SELECT 1 FROM trial_accounts t WHERE t.patient_id = p.patient_id "
            "AND t.converted_at IS NULL) AS trial "
            "FROM patients p WHERE p.is_active = 1 ORDER BY p.created_at, p.slug"
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def adoption_mcp_rows(self, *, since: str) -> list[dict]:
        """People's MCP calls per patient, UTC day, client kind, tool and status."""
        async with self.db.execute(
            "SELECT patient_id, substr(created_at, 1, 10) AS day, client_kind, tool_name, "
            "status, COUNT(*) AS n FROM activity_log "
            f"WHERE created_at >= ? AND {q.PEOPLE_MCP_WHERE} "
            "GROUP BY patient_id, day, client_kind, tool_name, status",
            (since,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def adoption_chat_rows(self, *, since: str) -> list[dict]:
        """People's chat turns per patient, UTC day and result."""
        async with self.db.execute(
            "SELECT patient_id, substr(created_at, 1, 10) AS day, result, COUNT(*) AS n "
            f"FROM activity_log WHERE created_at >= ? AND {q.PEOPLE_CHAT_WHERE} "
            "GROUP BY patient_id, day, result",
            (since,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def adoption_new_documents(self, *, since: str, until: str) -> dict[str, int]:
        """Documents added per patient from the UTC day ``since`` to the day
        before ``until`` (the trash and a held copy already moved to Drive are
        left out)."""
        from oncofiles.database._documents import HOLDING_VISIBLE_SQL

        async with self.db.execute(
            "SELECT patient_id, COUNT(*) FROM documents WHERE deleted_at IS NULL "
            "AND substr(created_at, 1, 10) >= ? AND substr(created_at, 1, 10) < ? "
            f"AND {HOLDING_VISIBLE_SQL} GROUP BY patient_id",
            (since, until),
        ) as cur:
            return {r[0]: int(r[1]) for r in await cur.fetchall()}

    async def adoption_distinct_callers(self, *, since: str, until: str = "9999") -> int:
        """Distinct keyed caller hashes from ``since`` to before ``until``:
        OAuth MCP, dashboard chat, sign-ins."""
        async with self.db.execute(
            "SELECT COUNT(DISTINCT h) FROM ("
            "SELECT caller_email_hash AS h FROM activity_log "
            "WHERE created_at >= ? AND created_at < ? "
            "AND caller_email_hash IS NOT NULL AND caller_email_hash != '' "
            "AND auth_method IN ('oauth', 'dashboard_session') "
            "UNION SELECT caller_hash AS h FROM dashboard_access_log "
            "WHERE created_at >= ? AND created_at < ? "
            "AND event = 'sign_in' AND caller_hash IS NOT NULL)",
            (since, until, since, until),
        ) as cur:
            row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def adoption_funnel_rows(self) -> dict[str, dict[str, str]]:
        """First instant per patient of each funnel step (patient id -> step -> instant)."""
        steps = {
            "drive_connected_at": (
                "SELECT patient_id, MIN(at) FROM ("
                "SELECT patient_id, created_at AS at FROM oauth_tokens "
                "WHERE gdrive_folder_id IS NOT NULL AND gdrive_folder_id != '' "
                "UNION ALL SELECT patient_id, drive_connected_at AS at FROM trial_accounts "
                "WHERE drive_connected_at IS NOT NULL) GROUP BY patient_id"
            ),
            "first_document_at": (
                "SELECT patient_id, MIN(created_at) FROM documents "
                "WHERE deleted_at IS NULL GROUP BY patient_id"
            ),
            "first_oauth_mcp_at": (
                "SELECT patient_id, MIN(created_at) FROM activity_log "
                "WHERE agent_id = 'auto' AND auth_method = 'oauth' GROUP BY patient_id"
            ),
            "first_chat_at": (
                f"SELECT patient_id, MIN(created_at) FROM activity_log "
                f"WHERE {q.PEOPLE_CHAT_WHERE} GROUP BY patient_id"
            ),
        }
        out: dict[str, dict[str, str]] = {}
        for step, sql in steps.items():
            async with self.db.execute(sql) as cur:
                for r in await cur.fetchall():
                    if r[0] and r[1]:
                        out.setdefault(r[0], {})[step] = r[1]
        return out

    async def adoption_week2_active(self) -> set[str]:
        """Patients with a person's activity 7 to 14 days after their creation."""
        lo = "strftime('%Y-%m-%dT%H:%M:%SZ', p.created_at, '+7 days')"
        hi = "strftime('%Y-%m-%dT%H:%M:%SZ', p.created_at, '+14 days')"
        sql = (
            "SELECT p.patient_id FROM patients p WHERE p.is_active = 1 AND ("
            "EXISTS (SELECT 1 FROM activity_log a WHERE a.patient_id = p.patient_id "
            f"AND a.created_at >= {lo} AND a.created_at < {hi} "
            f"AND (({q.PEOPLE_MCP_WHERE}) OR ({q.PEOPLE_CHAT_WHERE}))) "
            "OR EXISTS (SELECT 1 FROM usage_daily u WHERE u.patient_id = p.patient_id "
            f"AND u.usage_date >= substr({lo}, 1, 10) AND u.usage_date < substr({hi}, 1, 10)))"
        )
        async with self.db.execute(sql) as cur:
            return {r[0] for r in await cur.fetchall()}

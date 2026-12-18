"""Reads behind ``onboarding.state`` (#1172): first instants, codes, never a value.

Every helper takes a keyword-only ``patient_id`` and filters by it in SQL.
The statements are bounded: aggregate scalars over one patient's rows (the
``activity_log`` part is bounded by the #709 retention), a ``GROUP BY`` over the
patient's OAuth client kinds, and a keyset page of documents. They run one at
a time on the single connection (the caller awaits them in sequence).
"""

from __future__ import annotations

from oncofiles import adoption_sql as q

# Calls a connector makes to find its bearings, not a question about the
# records (identity, patient choice, connection status, status polls).
SETUP_TOOLS = (
    "whoami",
    "list_patients",
    "select_patient",
    "integration_status",
    "gdrive_auth_status",
    *q.POLL_TOOLS,
)

# An MCP tool call made by a person's AI client: Claude.ai / ChatGPT / a
# desktop client signed in through OAuth, or Claude Desktop / Claude Code with
# the patient's own token (maintainer decision 2026-12-06: a token connection
# counts too). Agent ``auto`` + auth ``oauth`` or ``patient_bearer``; the
# operator's static bearer never counts.
OAUTH_CALL_WHERE = "agent_id = 'auto' AND auth_method IN ('oauth', 'patient_bearer')"


def _sql_list(values) -> str:
    return ", ".join("'" + str(v).replace("'", "''") + "'" for v in values)


class OnboardingStateMixin:
    """First instants of the onboarding steps of one patient (#1172)."""

    async def onboarding_instants(self, *, patient_id: str) -> dict:
        """One row of first instants (ISO text or None) and two flags.

        ``session_at`` (first dashboard session counter, #709), ``wizard_at``
        (patient created in the wizard by a signed-in non-admin), ``trial_signed_in_at``,
        ``first_document_at``, ``first_delivery_at`` (first upload / filed
        e-mail counter), ``first_oauth_at``, ``first_chat_at``,
        ``first_oauth_question_at`` (first OAuth call that is not a setup
        call), ``signal_at`` (first active Signal binding), ``gmail_source_at``
        (when the chosen Gmail label was saved, #1316; None while no label is
        chosen), ``calendar_source_at`` (first still-chosen calendar, #1317),
        ``drive_connected``
        and ``trial`` (0/1).
        """
        sql = (
            "SELECT "
            "(SELECT MIN(created_at) FROM usage_daily "
            " WHERE patient_id = :pid AND signal = 'session') AS session_at, "
            "(SELECT MIN(consented_at) FROM patient_consents "
            " WHERE patient_id = :pid AND kind = 'wizard' AND is_admin = 0) AS wizard_at, "
            "(SELECT signed_in_at FROM trial_accounts WHERE patient_id = :pid) "
            " AS trial_signed_in_at, "
            "(SELECT MIN(created_at) FROM documents "
            " WHERE patient_id = :pid AND deleted_at IS NULL) AS first_document_at, "
            "(SELECT MIN(created_at) FROM usage_daily WHERE patient_id = :pid "
            " AND signal IN ('upload_file', 'inbound_mail_filed')) AS first_delivery_at, "
            "(SELECT MIN(created_at) FROM activity_log "
            f" WHERE patient_id = :pid AND {OAUTH_CALL_WHERE}) AS first_oauth_at, "
            "(SELECT MIN(created_at) FROM activity_log "
            f" WHERE patient_id = :pid AND {q.PEOPLE_CHAT_WHERE}) AS first_chat_at, "
            "(SELECT MIN(created_at) FROM activity_log "
            f" WHERE patient_id = :pid AND {OAUTH_CALL_WHERE} "
            f" AND tool_name NOT IN ({_sql_list(SETUP_TOOLS)})) AS first_oauth_question_at, "
            "(SELECT MIN(created_at) FROM signal_bindings "
            " WHERE patient_id = :pid AND active = 1) AS signal_at, "
            "(SELECT updated_at FROM gmail_import_settings WHERE patient_id = :pid "
            " AND COALESCE(gmail_label_id, '') != '') AS gmail_source_at, "
            "(SELECT MIN(selected_at) FROM calendar_sources "
            " WHERE patient_id = :pid AND deselected_at IS NULL) AS calendar_source_at, "
            "(EXISTS (SELECT 1 FROM oauth_tokens WHERE patient_id = :pid "
            "  AND provider = 'google' AND COALESCE(gdrive_folder_id, '') != '') "
            " OR EXISTS (SELECT 1 FROM trial_accounts WHERE patient_id = :pid "
            "  AND drive_connected_at IS NOT NULL)) AS drive_connected, "
            "EXISTS (SELECT 1 FROM trial_accounts WHERE patient_id = :pid) AS trial"
        )
        async with self.db.execute(sql, {"pid": patient_id}) as cur:
            row = await cur.fetchone()
        return dict(row) if row else {}

    async def onboarding_oauth_clients(self, *, patient_id: str) -> dict[str, str]:
        """``{client_kind: first instant}`` of the patient's OAuth MCP calls
        (rows from before migration 118 have no kind and are left out)."""
        async with self.db.execute(
            "SELECT client_kind, MIN(created_at) FROM activity_log "
            f"WHERE patient_id = ? AND {OAUTH_CALL_WHERE} AND client_kind != '' "
            "GROUP BY client_kind ORDER BY MIN(created_at) LIMIT 10",
            (patient_id,),
        ) as cur:
            return {str(r[0]): r[1] for r in await cur.fetchall() if r[0] and r[1]}

    async def onboarding_document_page(
        self, *, patient_id: str, after: tuple[str, int] | None = None, limit: int = 200
    ) -> list[dict]:
        """One keyset page of the patient's live documents, oldest first, with
        just the columns ``document_stage`` needs (``structured_metadata`` only
        for curated and holding rows; a legacy row's AI metadata is never read)
        and ``has_text`` (stored page text exists)."""
        sql = (
            "SELECT d.id, d.filename, d.file_id, d.gdrive_id, d.sync_state, "
            "d.gdrive_parent_outside_root, d.document_date, d.mime_type, d.created_at, "
            "CASE WHEN d.file_id LIKE 'gdrive:%' OR d.file_id LIKE 'holding:%' "
            "THEN d.structured_metadata END AS structured_metadata, "
            "EXISTS (SELECT 1 FROM document_pages p WHERE p.document_id = d.id) AS has_text "
            "FROM documents d WHERE d.patient_id = ? AND d.deleted_at IS NULL"
        )
        params: list = [patient_id]
        if after is not None:
            sql += " AND (d.created_at > ? OR (d.created_at = ? AND d.id > ?))"
            params += [after[0], after[0], after[1]]
        sql += " ORDER BY d.created_at, d.id LIMIT ?"
        params.append(int(limit))
        async with self.db.execute(sql, params) as cur:
            return [dict(r) for r in await cur.fetchall()]

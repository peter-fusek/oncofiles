-- #709 phase A (maintainer decisions 2026-12-04): adoption signals, counts only.
-- Additive only, no backfill, no DML. Rollback: ignore the columns and the table.
--
-- activity_log:
--   client_kind: which MCP client made an audited tool call, derived at call time
--                from the OAuth client's REGISTERED redirect URIs (exact
--                allowlist hosts / loopback; never the free-text client_name):
--                claude | chatgpt | loopback | bearer | stdio | other
--                ('' on rows before this migration and on rows that are not a
--                tool call). Vocab domain mcp_client_kind.
--   result:      chat_turn rows only: answered | not_found | refused | error
--                (vocab domain chat_turn_result).
--   channel:     chat_turn rows only: dashboard | signal | scorecard
--                (vocab domain chat_turn_channel).
--   chat_turn rows also fill the existing auth_method (dashboard_session |
--   signal | scorecard) and caller_email_hash (the chat principal, keyed).
ALTER TABLE activity_log ADD COLUMN client_kind TEXT NOT NULL DEFAULT '';
ALTER TABLE activity_log ADD COLUMN result TEXT NOT NULL DEFAULT '';
ALTER TABLE activity_log ADD COLUMN channel TEXT NOT NULL DEFAULT '';

-- usage_daily: one row per patient, UTC day and signal; the count is
-- incremented by an upsert (oncofiles.usage). Signals (vocab domain
-- usage_signal): session, doc_detail_open, quicklook_open, upload_file,
-- export, chat_turn, inbound_mail_filed. Never an id, a filename or a text.
-- Kept 13 months (#709 retention job, ADOPTION_RETENTION_MODE). Exported and
-- erased with the patient (data_rights).
CREATE TABLE IF NOT EXISTS usage_daily (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id  TEXT    NOT NULL REFERENCES patients(patient_id),
    usage_date  TEXT    NOT NULL,
    signal      TEXT    NOT NULL,
    event_count INTEGER NOT NULL,
    created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (patient_id, usage_date, signal)
);

CREATE INDEX IF NOT EXISTS idx_usage_daily_date ON usage_daily(usage_date);
CREATE INDEX IF NOT EXISTS idx_activity_log_tool_created ON activity_log(tool_name, created_at);

-- #1049 chat debugging: an encrypted per-turn trace, visible to the patient's
-- caregiver only, kept 7 days. Additive only: one new table and one nullable
-- column, no backfill.
--
-- One row per chat turn (the steps of one answer), always for ONE patient.
-- Written only through oncofiles.chat_trace (the chat core, while
-- CHAT_TRACE_MODE=owner); read back by the same module for the caregiver's
-- dashboard route GET /api/chat/trace, the data export (decrypted) and
-- nothing else. Never in server logs, operator /readiness or the CLI.
--
-- trace_uuid: random UUID per turn (the "trace id" of the done event and of
--             the code-only log line); part of the AES-GCM associated data.
-- trace_enc:  the trace as JSON (route, tool calls with their arguments,
--             model calls with sizes, finish reason, tokens, lane wait and the
--             capped raw reply, the grounding check with its offending
--             tokens, citation ids, not_found_reason, error codes), at most
--             16 KB before encryption; never a full prompt or a full tool
--             result. AES-GCM with secrets_keys.chat_trace_key() (own purpose
--             string, derived from the chat history key), associated data
--             trace|<patient_id>|<trace_uuid>, so a payload copied onto any
--             other row or patient never decrypts.
--
-- Retention (maintainer decision 2026-11-29, /privacy "7 days"; RUNBOOK
-- lifecycle): rows older than 7 days are deleted by the chat_history_retention
-- loop (oncofiles.chat_retention, CHAT_RETENTION_MODE, default off); the read
-- path never returns an older row. Erased with the patient (#856).
CREATE TABLE IF NOT EXISTS chat_turn_traces (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id TEXT NOT NULL REFERENCES patients(patient_id),
    trace_uuid TEXT NOT NULL UNIQUE,
    trace_enc BLOB NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE INDEX IF NOT EXISTS idx_chat_turn_traces_created
    ON chat_turn_traces(created_at);

-- The trace of an answer, so a reopened conversation can show it too. A
-- random id, no text; NULL for questions and for answers without a trace.
ALTER TABLE chat_messages ADD COLUMN trace_uuid TEXT;

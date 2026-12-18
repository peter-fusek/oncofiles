-- #1423: local-model usage per UTC day, model alias, caller code, lane and
-- patient. Counts only (calls, token counts, model seconds), never text.
-- Filled in memory by oncofiles.llm_usage after every curated.llm.chat call
-- and flushed in batches (upsert). Kept 13 months (the #709 adoption retention
-- loop, ADOPTION_RETENTION_MODE). Additive only, no backfill, no DML.
-- Rollback: ignore the tables.
--
-- llm_usage_daily: calls attributed to one patient (the job, run or chat turn
--   knew the patient). Exported and erased with the patient (data_rights).
--   model_alias: the model id sent (a LiteLLM alias, config only).
--   caller_code: vocab domain llm_caller (curated.llm.CALLERS).
--   lane:        vocab domain llm_lane (curated.llm_lanes.LANES).
--   model_seconds: seconds of the HTTP request, without the wait for a lane slot.
CREATE TABLE IF NOT EXISTS llm_usage_daily (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id        TEXT    NOT NULL REFERENCES patients(patient_id),
    usage_date        TEXT    NOT NULL,
    model_alias       TEXT    NOT NULL,
    caller_code       TEXT    NOT NULL,
    lane              TEXT    NOT NULL,
    call_count        INTEGER NOT NULL,
    prompt_tokens     INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    reasoning_tokens  INTEGER NOT NULL,
    model_seconds     REAL    NOT NULL,
    created_at        TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at        TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (patient_id, usage_date, model_alias, caller_code, lane)
);

CREATE INDEX IF NOT EXISTS idx_llm_usage_daily_date ON llm_usage_daily(usage_date);

-- llm_usage_system_daily: the same counters for calls that belong to no
-- patient (a status probe, a bench without a patient, a job whose patient is
-- unknown or was erased). No patient column: not patient data.
CREATE TABLE IF NOT EXISTS llm_usage_system_daily (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    usage_date        TEXT    NOT NULL,
    model_alias       TEXT    NOT NULL,
    caller_code       TEXT    NOT NULL,
    lane              TEXT    NOT NULL,
    call_count        INTEGER NOT NULL,
    prompt_tokens     INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    reasoning_tokens  INTEGER NOT NULL,
    model_seconds     REAL    NOT NULL,
    created_at        TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at        TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (usage_date, model_alias, caller_code, lane)
);

CREATE INDEX IF NOT EXISTS idx_llm_usage_system_daily_date ON llm_usage_system_daily(usage_date);

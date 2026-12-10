-- Migration 125: Apple Health import (#1305, epic #762, on the device base
-- of #1304). Additive only, no backfill, no DML. Rollback: ignore both tables
-- (nothing reads them unless a caregiver creates an ingest token).
--
-- device_ingest_tokens: the per-patient ingest token of a device connector
-- (the phone pushes with it). NOT the MCP patient token of #824.
--   token_hash:      keyed HMAC of the token (secrets_keys.
--                    device_ingest_token_key, own purpose string). The token
--                    itself is shown once at creation, never stored, never
--                    logged.
--   created_by_hash: keyed caller hash of the caregiver (never the address).
--   revoked_at:      set by a revoke or a disconnect; the token stops at once.
--   last_used_at:    the last accepted push.
-- device_source_settings: one row per patient and connector.
--   enabled:         1 = imports are accepted, 0 = paused or disconnected
--                    (stored data is kept).
--   metrics_json:    the fact codes the caregiver selected (JSON list).
--   last_import_at / last_import_json: the last import, counts only.
--   import_uuid / import_state / import_code / import_started_at /
--   import_finished_at: the export upload running in the background
--   (state running, done, failed or interrupted, a result code, no content).
-- No row is ever deleted (#734). Both are erased with the patient
-- (data_rights); tokens never exported, settings exported.
-- No semicolons inside comments: the best-effort fallback splits on them.
CREATE TABLE IF NOT EXISTS device_ingest_tokens (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id      TEXT    NOT NULL REFERENCES patients(patient_id),
    source          TEXT    NOT NULL,
    token_hash      TEXT    NOT NULL UNIQUE,
    created_by_hash TEXT,
    created_at      TEXT    NOT NULL,
    revoked_at      TEXT,
    last_used_at    TEXT,
    updated_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS ix_device_ingest_tokens_patient
    ON device_ingest_tokens (patient_id, source, revoked_at);

CREATE TABLE IF NOT EXISTS device_source_settings (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id       TEXT    NOT NULL REFERENCES patients(patient_id),
    source           TEXT    NOT NULL,
    enabled          INTEGER NOT NULL,
    metrics_json     TEXT    NOT NULL,
    last_import_at   TEXT,
    last_import_json TEXT,
    import_uuid        TEXT,
    import_state       TEXT,
    import_code        TEXT,
    import_started_at  TEXT,
    import_finished_at TEXT,
    created_at       TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at       TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (patient_id, source)
);

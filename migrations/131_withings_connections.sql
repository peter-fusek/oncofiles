-- Migration 131: Withings connector, personal use only (#1306, epic #762, on
-- the device base of #1304). Additive only, one new table, no backfill, no
-- DML. Rollback: ignore the table (nothing reads it unless WITHINGS_ENABLED is
-- true and a listed patient connected a Withings account).
--
-- withings_connections: one row per patient, the Withings OAuth grant and the
-- pull state.
--   row_uuid:            random id of the row, part of the AES-GCM associated
--                        data of tokens_enc.
--   status:              connected, needs_reauth or disconnected (vocab
--                        withings_status).
--   tokens_enc:          AES-GCM (secrets_keys.withings_token_key, from the
--                        mandatory HOLDING_STORE_SECRET) of the access token,
--                        the refresh token and the Withings user id. NULL
--                        after a disconnect (a credential, never exported).
--   access_expires_at:   when the access token expires (refreshed before).
--   granted_scope:       the scopes Withings granted (comma list).
--   connected_by_hash:   keyed caller hash of the caregiver (never the address).
--   meas_lastupdate:     the getmeas updatetime of the last complete pull
--                        (unix seconds), the next pull asks for changes since.
--   synced_through_date: the last day of the activity and sleep windows of the
--                        last complete pull (the next pull starts two days
--                        before it).
--   next_pull_at / last_pull_at / last_pull_result / last_pull_json: the pull
--                        schedule and the last result (a code, counts only).
--   consecutive_failures: drives the back-off after a failed pull.
-- No row is ever deleted (#734). Erased with the patient (data_rights),
-- exported without tokens_enc and connected_by_hash.
-- No semicolons inside comments: the best-effort fallback splits on them.
CREATE TABLE IF NOT EXISTS withings_connections (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id           TEXT    NOT NULL REFERENCES patients(patient_id),
    row_uuid             TEXT    NOT NULL,
    status               TEXT    NOT NULL,
    tokens_enc           BLOB,
    access_expires_at    TEXT,
    granted_scope        TEXT,
    connected_by_hash    TEXT,
    connected_at         TEXT,
    disconnected_at      TEXT,
    meas_lastupdate      INTEGER,
    synced_through_date  TEXT,
    next_pull_at         TEXT,
    last_pull_at         TEXT,
    last_pull_result     TEXT,
    last_pull_json       TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    created_at           TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at           TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (patient_id)
);

CREATE INDEX IF NOT EXISTS ix_withings_connections_due
    ON withings_connections (status, next_pull_at);

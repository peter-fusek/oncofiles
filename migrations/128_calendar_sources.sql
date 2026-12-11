-- Migration 128: Google Calendar as a visit source, local only (#1317, epic #1315).
-- Additive only: one new table, no change to an existing table, no patient data.
--
-- calendar_sources: the calendars a caregiver chose for one patient, and the
-- sync state of each. Nothing is read from Google Calendar without a row here.
-- * google_calendar_id: the Calendar API id of a chosen calendar (the caller
--   chose it from calendarList.list, the route checked it is listed there)
-- * selected_at / deselected_at: deselected_at NULL = chosen. A deselection
--   keeps the row (and every visit already imported) and drops the sync token.
-- * sync_token: the Calendar API nextSyncToken of the last complete listing
--   (an opaque cursor, left out of the data export by its name). NULL = the
--   next pass does a full listing of the window (365 days back and ahead).
-- * last_full_sync_at, last_sync_at: UTC instants of the last full listing and
--   the last successful pass. last_result: the code of the last pass
--   (vocab calendar_sync_result: ok, not_found, forbidden, failed).
-- The visits themselves are encounters rows (source calendar, verification
-- unverified, natural key calendar|event id), written by calendar_import.py.
-- No semicolons inside comments: the best-effort fallback splits on them.

CREATE TABLE IF NOT EXISTS calendar_sources (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id          TEXT    NOT NULL REFERENCES patients(patient_id),
    google_calendar_id  TEXT    NOT NULL,
    selected_at         TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    deselected_at       TEXT,
    sync_token          TEXT,
    last_full_sync_at   TEXT,
    last_sync_at        TEXT,
    last_result         TEXT,
    created_at          TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at          TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (patient_id, google_calendar_id)
);

CREATE INDEX IF NOT EXISTS idx_calendar_sources_selected
    ON calendar_sources(patient_id, deselected_at);

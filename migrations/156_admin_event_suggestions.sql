-- #1674: administrative events read from documents, waiting for a person.
--
-- Additive only, no backfill, no DML. Rollback: ignore the table (an earlier
-- version neither reads nor writes it, so a suggestion never changes what the
-- record says). Rules live in oncofiles.admin_suggestions, SQL in
-- database/_admin_suggestions.py.
--
-- One row per event, however many documents print it. It is NOT part of the
-- record: only a person's confirmation on the dashboard card writes the event
-- into admin_events (with event_uuid = suggestion_uuid).
--   suggestion_uuid: the public id the card uses.
--   row_uuid:        part of the AES-GCM associated data (never exported).
--   content_hash:    keyed hash of kind, action and dates: the same event read
--                    again, from the same or another document, finds this row,
--                    also after it was dismissed.
--   event_date, valid_from_date, valid_until_date: as printed, NULL = not printed.
--   sources_json:    [{document_id, page}] of this patient, first one first.
--   text_enc:        AES-GCM of the printed words, sealed like admin_events.
--   extracted_by:    llm-admin-v<N>/<model>.
--   state:           open | accepted | dismissed (nothing is ever deleted, #734).
--   reviewed_by:     who decided (dashboard:<keyed hash prefix>).
CREATE TABLE IF NOT EXISTS admin_event_suggestions (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id         TEXT    NOT NULL REFERENCES patients(patient_id),
    suggestion_uuid    TEXT    NOT NULL UNIQUE,
    row_uuid           TEXT    NOT NULL UNIQUE,
    content_hash       TEXT    NOT NULL,
    kind               TEXT    NOT NULL CHECK (kind IN ('sick_leave', 'benefit_decision',
                           'disability_assessment', 'insurance', 'admin_other')),
    action             TEXT    NOT NULL CHECK (action IN ('started', 'extended', 'ended',
                           'decided')),
    event_date         TEXT,
    valid_from_date    TEXT,
    valid_until_date   TEXT,
    sources_json       TEXT    NOT NULL,
    text_enc           BLOB    NOT NULL,
    extracted_by       TEXT    NOT NULL,
    state              TEXT    NOT NULL CHECK (state IN ('open', 'accepted', 'dismissed')),
    reviewed_by        TEXT,
    reviewed_at        TEXT,
    version            INTEGER NOT NULL,
    created_at         TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at         TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_admin_event_suggestions_content
    ON admin_event_suggestions (patient_id, content_hash);
CREATE INDEX IF NOT EXISTS ix_admin_event_suggestions_state
    ON admin_event_suggestions (patient_id, state);

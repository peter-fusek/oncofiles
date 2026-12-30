-- #1674: administrative events with a validity period (sick leave, benefit
-- decisions, disability assessments, insurance, other paperwork).
--
-- Additive only, no backfill, no DML. Rollback: ignore the table (an earlier
-- version neither reads nor writes it). Rules live in oncofiles.admin_events,
-- SQL in database/_admin_events.py.
--
-- admin_events: one row per thing that HAPPENED (started, extended, ended,
-- decided). What holds today ("since … until …", what is missing) is derived at
-- read time from the rows of a kind and never stored.
--   event_uuid:       the public id (a receipt names it).
--   row_uuid:         part of the AES-GCM associated data (never exported).
--   grant_key_hash:   keyed hash of the connection that saved it; with
--                     external_id the idempotency key.
--   content_hash:     keyed hash of kind, action and dates (repeat detection).
--   event_date:       when it was issued or decided; NULL when not said.
--   valid_from_date, valid_until_date: the period, each NULL when unknown
--                     (never guessed); the tools call them valid_from / valid_until.
--   date_sources_json: per date field said | assistant_resolved | derived.
--   document_form:    paper | electronic | NULL.
--   text_enc:         AES-GCM of name_as_said, said_span, issued_by with
--                     secrets_keys.admin_event_key(), AAD
--                     admin|<patient_id>|<row_uuid>.
--   source_document_id, page_number, evidence: the document that prints it and
--                     the printed words (later step).
--   verification:     unverified until the person confirms or corrects it.
--   extracted_by, created_by: assistant:<client kind>[:<who>], never an e-mail.
--   reviewed_by:      who confirmed or corrected it (dashboard:<keyed hash prefix>).
--   corrected_from_json: the dates before a person's correction.
--   status:           active | retracted (soft, nothing is ever deleted, #734).
CREATE TABLE IF NOT EXISTS admin_events (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id         TEXT    NOT NULL REFERENCES patients(patient_id),
    event_uuid         TEXT    NOT NULL UNIQUE,
    row_uuid           TEXT    NOT NULL UNIQUE,
    grant_key_hash     TEXT    NOT NULL,
    external_id        TEXT,
    payload_hash       TEXT    NOT NULL,
    content_hash       TEXT    NOT NULL,
    kind               TEXT    NOT NULL CHECK (kind IN ('sick_leave', 'benefit_decision',
                           'disability_assessment', 'insurance', 'admin_other')),
    action             TEXT    NOT NULL CHECK (action IN ('started', 'extended', 'ended',
                           'decided')),
    event_date         TEXT,
    valid_from_date    TEXT,
    valid_until_date   TEXT,
    date_sources_json  TEXT    NOT NULL,
    document_form      TEXT    CHECK (document_form IN ('paper', 'electronic')),
    text_enc           BLOB    NOT NULL,
    source_document_id INTEGER REFERENCES documents(id),
    page_number        INTEGER,
    evidence           TEXT,
    verification       TEXT    NOT NULL CHECK (verification IN ('machine', 'unverified',
                           'verified', 'corrected')),
    extracted_by       TEXT    NOT NULL,
    client_kind        TEXT    NOT NULL CHECK (client_kind IN ('claude', 'chatgpt', 'loopback',
                           'bearer', 'stdio', 'other')),
    created_by         TEXT    NOT NULL,
    reviewed_by        TEXT,
    corrected_from_json TEXT,
    status             TEXT    NOT NULL CHECK (status IN ('active', 'retracted')),
    retract_reason     TEXT    CHECK (retract_reason IN ('wrong', 'duplicate', 'not_mine',
                           'outdated')),
    retracted_at       TEXT,
    version            INTEGER NOT NULL,
    created_at         TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at         TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    deleted_at         TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_admin_events_external
    ON admin_events (patient_id, grant_key_hash, external_id)
    WHERE external_id IS NOT NULL AND deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS ix_admin_events_patient ON admin_events (patient_id, status, kind);

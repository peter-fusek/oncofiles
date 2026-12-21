-- #1558 (epic #1552, phase 1): chat_statements, the authoritative source of
-- the health facts a person asked an AI assistant to save. Coded lab / vital
-- / biomarker statements are DERIVED into clinical_records (unverified,
-- extracted_by 'assistant:<client kind>') by oncofiles.chat_store, which can
-- rebuild them from this table at any time.
--
-- Additive only, no backfill, no DML. Rollback: ignore the table (nothing
-- writes it until the MCP tools of the next issue ship, behind their flag).
-- Rules live in oncofiles.chat_store; SQL in database/_chat_statements.py.
--
-- chat_statements: one row per saved statement.
--   row_uuid:          part of the AES-GCM associated data (never exported).
--   statement_uuid:    the public id of the statement (a receipt names it).
--   grant_key_hash:    keyed hash of the OAuth grant family or key id that
--                      saved it; with external_id the idempotency key.
--   external_id:       the caller's own id of the item (optional).
--   payload_hash:      keyed hash of the whole tidied item (idempotency).
--   content_hash:      keyed hash of what the statement says (content dedupe).
--   kind:              vocab chat_statement_kind.
--   code … date_source: the structured, tidied value (plain: no free text).
--                      code = fact_codes.code; value_text a short result
--                      token (e.g. a biomarker result), never a sentence.
--   text_enc:          AES-GCM of every free-text field (name_as_said,
--                      said_span, unit_as_said, dose, symptom) with
--                      secrets_keys.chat_statement_key(), AAD
--                      stmt|<patient_id>|<row_uuid>; NULL when none.
--   client_kind:       vocab mcp_client_kind, from the verified token only.
--   created_by:        assistant:<client kind>:<who> (never an e-mail).
--   status:            active | retracted | superseded (a superseded row is a
--                      repeat of an active one, kept only for idempotency:
--                      duplicate_of_id points at the active row, no text).
--   retract_reason:    wrong | duplicate | not_mine | outdated.
--   confirmation_state: none | confirmed | corrected | dismissed (a person's
--                      decision; rebuild re-applies it, never downgrades).
--   correction_json:   the corrected structured value of a corrected statement.
--   document_relation: same_as_document | differs_from_document when a printed
--                      value of the same code exists on a day of its span.
--   document_record_id: that printed clinical_records row.
--   seen_count / last_said_at: internal, never returned to a model.
--   version:           optimistic-lock counter.
-- Nothing is ever hard-deleted (#734): retract = status, deleted_at stays NULL
-- until a future erasure-by-request path.
CREATE TABLE IF NOT EXISTS chat_statements (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id          TEXT    NOT NULL REFERENCES patients(patient_id),
    row_uuid            TEXT    NOT NULL UNIQUE,
    statement_uuid      TEXT    NOT NULL UNIQUE,
    grant_key_hash      TEXT    NOT NULL,
    external_id         TEXT,
    payload_hash        TEXT    NOT NULL,
    content_hash        TEXT    NOT NULL,
    kind                TEXT    NOT NULL CHECK (kind IN ('lab_result', 'vital_sign',
                            'biomarker', 'diagnosis', 'medication', 'allergy', 'symptom',
                            'procedure', 'vaccination', 'visit', 'note')),
    code                TEXT,
    value_num           REAL,
    value_text          TEXT,
    value_comparator    TEXT    CHECK (value_comparator IN ('<', '<=', '>', '>=')),
    unit_canonical      TEXT,
    effective_date      TEXT,
    date_precision      TEXT    CHECK (date_precision IN ('year', 'month', 'day', 'datetime')),
    date_source         TEXT    NOT NULL CHECK (date_source IN ('said', 'assistant_resolved',
                            'unknown')),
    text_enc            BLOB,
    client_kind         TEXT    NOT NULL CHECK (client_kind IN ('claude', 'chatgpt', 'loopback',
                            'bearer', 'stdio', 'other')),
    created_by          TEXT    NOT NULL,
    status              TEXT    NOT NULL CHECK (status IN ('active', 'retracted', 'superseded')),
    retract_reason      TEXT    CHECK (retract_reason IN ('wrong', 'duplicate', 'not_mine',
                            'outdated')),
    retracted_at        TEXT,
    duplicate_of_id     INTEGER REFERENCES chat_statements(id),
    confirmation_state  TEXT    NOT NULL CHECK (confirmation_state IN ('none', 'confirmed',
                            'corrected', 'dismissed')),
    confirmed_at        TEXT,
    confirmed_channel   TEXT    CHECK (confirmed_channel IN ('dashboard', 'assistant')),
    correction_json     TEXT,
    document_relation   TEXT    CHECK (document_relation IN ('same_as_document',
                            'differs_from_document')),
    document_record_id  INTEGER REFERENCES clinical_records(id),
    seen_count          INTEGER NOT NULL,
    last_said_at        TEXT    NOT NULL,
    version             INTEGER NOT NULL,
    created_at          TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at          TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    deleted_at          TEXT
);

-- idempotency: one live row per (patient, grant family, caller id)
CREATE UNIQUE INDEX IF NOT EXISTS ux_chat_statements_external
    ON chat_statements (patient_id, grant_key_hash, external_id)
    WHERE external_id IS NOT NULL AND deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS ix_chat_statements_content
    ON chat_statements (patient_id, content_hash, status);
CREATE INDEX IF NOT EXISTS ix_chat_statements_patient_day
    ON chat_statements (patient_id, created_at);

-- the statement a derived fact came from (#1558); NULL for every other row
ALTER TABLE provenance ADD COLUMN source_statement_id INTEGER REFERENCES chat_statements(id);
CREATE INDEX IF NOT EXISTS idx_provenance_source_statement
    ON provenance (patient_id, source_statement_id);

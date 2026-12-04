-- #1137 (maintainer decision 2026-12-04): automatic post-filing extraction.
-- One row per curated document and extraction stage that the automatic stage
-- (oncofiles.auto_extract_loop, flag AUTO_EXTRACT_ENABLED, default off) has
-- handled, so a document is processed once and a failure is retried with a
-- backoff. Rows are never deleted (#734); a document's row only changes state.
-- The extractor version is recorded so a later, explicit requeue can find the
-- documents of an older version; nothing compares it automatically. Additive
-- only, no backfill.
--
--   stage:             lab | clinical.
--   state:             done | skipped | failed.
--   result_code:       a code (stored, raw_genotype_excluded, no_page_text,
--                      page_not_assessed, no_birth_date, an exception class...).
--   extractor_version: the writer / extractor version of the last attempt.
--   attempts:          attempts so far (a shutdown or a busy patient is no attempt).
--   next_attempt_at:   a failed row is tried again from this instant (ISO, UTC).
CREATE TABLE IF NOT EXISTS auto_extract_state (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id        TEXT    NOT NULL REFERENCES patients(patient_id),
    document_id       INTEGER NOT NULL REFERENCES documents(id),
    stage             TEXT    NOT NULL CHECK (stage IN ('lab', 'clinical')),
    state             TEXT    NOT NULL CHECK (state IN ('done', 'skipped', 'failed')),
    result_code       TEXT,
    extractor_version TEXT,
    attempts          INTEGER NOT NULL,
    next_attempt_at   TEXT,
    created_at        TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at        TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (document_id, stage)
);

CREATE INDEX IF NOT EXISTS idx_auto_extract_state_patient
    ON auto_extract_state(patient_id, document_id, stage);

-- #1052 (maintainer decision "option A"): fact verifications and corrections
-- are also journaled into the curated Drive sidecar. This outbox makes the
-- Drive write durable: verify_fact / unverify_fact / correct_fact enqueue one
-- row after their DB change, the write path or the curated loop drains it
-- (never during a curated run or job of the patient, never while Drive is
-- unreachable), and a row is never deleted (#734): it ends written or failed.
-- Additive only, no backfill (the operator tool curated_fact_review_backfill
-- journals existing reviews, run by infra with the maintainer's OK).
--
--   source_document_id: the fact's source document (the sidecar owner).
--   entry_json:         the journal entry (curated/fact_review_journal.py):
--                       fact id, code, day, action, corrected value/unit/date,
--                       UTC time, keyed caller hash prefix. No names, no
--                       e-mail, no evidence text.
--   state:              pending | written | failed.
--   attempts:           failed Drive attempts so far.
--   error:              the last failure as a code / exception class name.
CREATE TABLE IF NOT EXISTS fact_review_outbox (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id         TEXT    NOT NULL REFERENCES patients(patient_id),
    source_document_id INTEGER NOT NULL REFERENCES documents(id),
    entry_json         TEXT    NOT NULL,
    state              TEXT    NOT NULL,
    attempts           INTEGER NOT NULL,
    error              TEXT,
    created_at         TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at         TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    written_at         TEXT
);

CREATE INDEX IF NOT EXISTS idx_fact_review_outbox_pending
    ON fact_review_outbox(patient_id, state, source_document_id, id);

-- Migration 147: record targeting for assistant writes (#1557 section 2).
--
-- An assistant that writes health facts must land them in the record the
-- person meant. Three owner-controlled columns on patients:
--
--   subject_kind: whose record it is: self | cared_for | child | unknown
--                 (vocab ``subject_kind``). Set by the owner in the dashboard
--                 (POST /api/patient-subject), never over MCP. Existing rows
--                 get 'unknown' (a constant DEFAULT, a schema change only).
--   public_ref:   random, non-identifying reference ``rec_`` + 10 Crockford
--                 base32 characters, shown to assistants instead of a name.
--                 NULL here; generated lazily on first read
--                 (``Database.ensure_public_ref``), never by a bulk update.
--                 UNIQUE through the index below (NULLs do not collide).
--   record_label: owner-editable short label (at most 40 characters); when
--                 empty, readers use the subject_kind label.
--
-- DDL only, no backfill, no DML. Rollback: ignore the columns and the index.
ALTER TABLE patients ADD COLUMN subject_kind TEXT NOT NULL DEFAULT 'unknown'
    CHECK (subject_kind IN ('self', 'cared_for', 'child', 'unknown'));
ALTER TABLE patients ADD COLUMN public_ref TEXT;
ALTER TABLE patients ADD COLUMN record_label TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS idx_patients_public_ref ON patients(public_ref);

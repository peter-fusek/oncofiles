-- #1137 (speed): the curated ingest's OCR result survives a deploy or restart
-- between the preview (dry run) and the real run, so no inbox page is read by
-- the local model twice. Additive only: one new table, no backfill.
--
-- One row per (patient, source bytes, OCR configuration). Written and read only
-- through oncofiles.curated.ocr_cache (the curated run in tools/curated.py:
-- loaded before the run, new readings written after it, both on the event
-- loop). Never in logs, exports or any read tool.
--
-- source_sha256: SHA-256 of the source file's bytes; a changed byte is another
--                row (never reused).
-- ocr_key:       SHA-256 over the OCR configuration that produced the reading
--                (OCR_VERSION with its variant suffixes, the per-call OCR
--                mode, the orientation mode, the model id, the file type and
--                the text-layer threshold); a version bump or another mode is
--                another key (never reused).
-- row_uuid:      random UUID, part of the AES-GCM associated data.
-- entry_enc:     the transcription and its page metadata as JSON, AES-GCM with
--                secrets_keys.ocr_cache_key() (own purpose string, derived from
--                the mandatory HOLDING_STORE_SECRET; unset = nothing stored),
--                associated data ocr_cache|<patient_id>|<row_uuid>|<sha>|<key>,
--                so a payload copied onto another row or patient never decrypts.
--
-- Retention (a reproducible technical cache, never the patient's documents;
-- RUNBOOK lifecycle): a row is deleted once a successful real run consumed it
-- (the transcription is then in the Drive sidecar), and every row older than
-- ocr_cache.TTL_DAYS is deleted after any run of that patient and ignored on
-- read before that. Erased with the patient (#856), never exported.
CREATE TABLE IF NOT EXISTS ocr_cache_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id TEXT NOT NULL REFERENCES patients(patient_id),
    source_sha256 TEXT NOT NULL,
    ocr_key TEXT NOT NULL,
    row_uuid TEXT NOT NULL UNIQUE,
    entry_enc BLOB NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE (patient_id, source_sha256, ocr_key)
);

CREATE INDEX IF NOT EXISTS idx_ocr_cache_entries_created
    ON ocr_cache_entries(created_at);

-- Migration 137: direct-to-consumer genetics, storage + history (#1455, #1456,
-- epic #1454). Personal use only: nothing reads or writes these tables unless
-- DTC_GENETICS_ENABLED is true and the patient's slug is listed in
-- DTC_GENETICS_ALLOWED_PATIENTS. Additive only, three new tables, no backfill,
-- no DML. Rollback: ignore the tables.
--
-- Maintainer decision 2026-12-16: rsIDs and genotypes ARE stored, but only
-- inside the AES-GCM sealed snapshot payload. No column holds an rsID or a
-- genotype in clear, and no model ever reads any of it.
--
-- genetic_test_snapshots: one row per imported capture.
--   provider:        vocab dtc_provider (dnaera).
--   captured_at:     when the capture was made (from the capture).
--   imported_at:     when it was imported here.
--   content_sha256:  sha256 of the uploaded bytes (UNIQUE per patient: a
--                    second upload of the same capture changes nothing).
--   result_count:    results in the capture.
--   row_uuid:        random id, part of the AES-GCM associated data.
--   payload_enc:     AES-GCM of the WHOLE uploaded JSON
--                    (secrets_keys.dtc_genetics_payload_key, from the mandatory
--                    HOLDING_STORE_SECRET), AAD dtc|<patient_id>|<row_uuid>.
--                    Exported decrypted to the patient, erased with the patient.
--   counts_json:     the import's counts (codes and counts only).
CREATE TABLE IF NOT EXISTS genetic_test_snapshots (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id      TEXT    NOT NULL REFERENCES patients(patient_id),
    provider        TEXT    NOT NULL CHECK (provider IN ('dnaera')),
    captured_at     TEXT    NOT NULL,
    imported_at     TEXT    NOT NULL,
    content_sha256  TEXT    NOT NULL,
    result_count    INTEGER NOT NULL,
    row_uuid        TEXT    NOT NULL UNIQUE,
    payload_enc     BLOB    NOT NULL,
    counts_json     TEXT,
    created_by_hash TEXT,
    created_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (patient_id, content_sha256)
);

CREATE INDEX IF NOT EXISTS ix_genetic_test_snapshots_patient
    ON genetic_test_snapshots (patient_id, provider, captured_at);

-- genetic_predispositions: one live row per patient + provider + provider_code.
--   provider_code:   the provider's own result code (upper-case letters,
--                    digits and underscores).
--   category_path:   the provider's category path as captured.
--   category:        vocab dtc_category, mapped from the first path segment
--                    (unknown = other).
--   title_printed / status_printed: as printed on the provider's results list.
--   status:          vocab dtc_status (variant_found, variant_not_found, other).
--   first_seen_snapshot_id / last_seen_snapshot_id: the snapshots that first
--                    and last listed this result.
--   fhir_id:         public UUID of the row.
--   version:         bumped when a printed field changes.
--   deleted_at:      soft delete only (nothing sets it yet, #734).
CREATE TABLE IF NOT EXISTS genetic_predispositions (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id             TEXT    NOT NULL REFERENCES patients(patient_id),
    provider               TEXT    NOT NULL CHECK (provider IN ('dnaera')),
    provider_code          TEXT    NOT NULL,
    category_path          TEXT,
    category               TEXT    NOT NULL,
    title_printed          TEXT,
    status_printed         TEXT,
    status                 TEXT    NOT NULL CHECK (status IN ('variant_found',
                               'variant_not_found', 'other')),
    first_seen_snapshot_id INTEGER NOT NULL REFERENCES genetic_test_snapshots(id),
    last_seen_snapshot_id  INTEGER NOT NULL REFERENCES genetic_test_snapshots(id),
    fhir_id                TEXT    NOT NULL UNIQUE,
    version                INTEGER NOT NULL DEFAULT 1,
    created_at             TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at             TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    deleted_at             TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_genetic_predispositions_live
    ON genetic_predispositions (patient_id, provider, provider_code)
    WHERE deleted_at IS NULL;

-- genetic_predisposition_history: append-only, one row per result and snapshot.
--   change:              vocab dtc_history_change (new, changed, unchanged,
--                        missing = a live result the snapshot no longer lists,
--                        the row stays live).
--   changed_fields_json: names of the changed fields (never a value).
CREATE TABLE IF NOT EXISTS genetic_predisposition_history (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id          TEXT    NOT NULL REFERENCES patients(patient_id),
    snapshot_id         INTEGER NOT NULL REFERENCES genetic_test_snapshots(id),
    predisposition_id   INTEGER NOT NULL REFERENCES genetic_predispositions(id),
    change              TEXT    NOT NULL CHECK (change IN ('new', 'changed', 'unchanged',
                            'missing')),
    changed_fields_json TEXT,
    created_at          TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (snapshot_id, predisposition_id)
);

CREATE INDEX IF NOT EXISTS ix_genetic_predisposition_history_patient
    ON genetic_predisposition_history (patient_id, predisposition_id);

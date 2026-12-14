-- #1408 (epic #1386, stage 1): the artifact registry. A builder's own tool made
-- with AI (a Claude artifact that reads Oncofiles live, a small app, a Claude
-- Code script) recorded per patient: title, an https link, which MCP client
-- registered it, the stable fact ids it shows, and append-only versions with
-- an optional source text encrypted at rest.
--
-- Additive only, no backfill, no DML. Rollback: ignore the tables (nothing
-- reads them while ARTIFACT_REGISTRY_ENABLED is off). Rules live in
-- oncofiles.artifacts; writes go through the user MCP tools
-- (oncofiles.tools.artifacts) only.
--
-- artifacts: one row per artifact.
--   artifact_uuid:   the public id (uuid4) handed to the artifact. It is
--                    ATTRIBUTION only, never access control: access always
--                    comes from the caller's token or OAuth grant.
--   title:           the caller's short title, free text by design.
--   url:             an https link to the artifact (claude.ai artifact link …).
--   client_kind:     the verified MCP client kind of the registering call
--                    (vocab mcp_client_kind; 'other' when unknown).
--   created_by_hash: keyed caller hash or credential kind, never an e-mail.
--   fact_ids_json:   the stable fact ids (clinical_records.fhir_id) the
--                    artifact shows, each checked to be this patient's live fact.
--   status:          active | archived (soft delete only, #734).
--   version:         the number of the latest artifact_versions row.
CREATE TABLE IF NOT EXISTS artifacts (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id       TEXT    NOT NULL REFERENCES patients(patient_id),
    artifact_uuid    TEXT    NOT NULL UNIQUE,
    title            TEXT    NOT NULL,
    url              TEXT,
    client_kind      TEXT    NOT NULL CHECK (client_kind IN ('claude', 'chatgpt', 'loopback',
                         'bearer', 'stdio', 'other')),
    created_by_hash  TEXT    NOT NULL,
    fact_ids_json    TEXT,
    status           TEXT    NOT NULL CHECK (status IN ('active', 'archived')),
    archived_at      TEXT,
    archived_by_hash TEXT,
    version          INTEGER NOT NULL,
    created_at       TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at       TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS ix_artifacts_patient ON artifacts (patient_id, status, updated_at);

-- artifact_versions: append-only, one row per version.
--   version:         1, 2, … per artifact (UNIQUE with artifact_id).
--   row_uuid:        part of the AES-GCM associated data.
--   source_enc:      the optional source text, AES-GCM with
--                    secrets_keys.artifact_source_key() (from the mandatory
--                    HOLDING_STORE_SECRET), AAD artifact|<patient_id>|<row_uuid>;
--                    never logged, exported decrypted, erased with the patient.
--   source_sha256 / source_bytes: of the plain source (NULL without one).
--   note:            the caller's short change note, free text by design.
CREATE TABLE IF NOT EXISTS artifact_versions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id      TEXT    NOT NULL REFERENCES patients(patient_id),
    artifact_id     INTEGER NOT NULL REFERENCES artifacts(id),
    version         INTEGER NOT NULL,
    row_uuid        TEXT    NOT NULL UNIQUE,
    source_enc      BLOB,
    source_sha256   TEXT,
    source_bytes    INTEGER,
    note            TEXT,
    created_by_hash TEXT    NOT NULL,
    created_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (artifact_id, version)
);

CREATE INDEX IF NOT EXISTS ix_artifact_versions_patient ON artifact_versions (patient_id, artifact_id);

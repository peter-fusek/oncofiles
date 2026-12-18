-- #1496: the care workspace, area four: signals (a news item, a study update
-- or a publication that may matter for the patient) and the sources watched
-- for them. Same mechanics as areas one to three (migrations 138-140):
-- external_id kept as given and UNIQUE per patient, version for optimistic
-- locking, nothing deleted (archived + reason), one care_events row per write
-- (area care_signals / care_sources). Rules: oncofiles.care_workspace; tools:
-- oncofiles.tools.care_workspace.
--
-- care_sources: one watched source (a registry, a journal, a newsletter).
--   status: active | archived (vocab care_item_status).
CREATE TABLE IF NOT EXISTS care_sources (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id        TEXT    NOT NULL REFERENCES patients(patient_id),
    external_id       TEXT    NOT NULL,
    name              TEXT    NOT NULL,
    url               TEXT,
    scope             TEXT,
    note              TEXT,
    last_checked_date TEXT,
    status            TEXT    NOT NULL CHECK (status IN ('active', 'archived')),
    archive_reason    TEXT,
    version           INTEGER NOT NULL DEFAULT 1,
    created_at        TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at        TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_by        TEXT    NOT NULL,
    updated_via       TEXT    NOT NULL CHECK (updated_via IN ('agent', 'dashboard', 'chat'))
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_care_sources_external ON care_sources(patient_id, external_id);

-- care_signals: one signal.
--   verdict:   fits | does_not_fit | archived (vocab care_signal_verdict).
--   source_id: the watched source it came from (optional).
CREATE TABLE IF NOT EXISTS care_signals (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id     TEXT    NOT NULL REFERENCES patients(patient_id),
    external_id    TEXT    NOT NULL,
    title          TEXT    NOT NULL,
    summary_text   TEXT,
    signal_date    TEXT,
    url            TEXT,
    source_id      INTEGER REFERENCES care_sources(id),
    verdict        TEXT    NOT NULL CHECK (verdict IN ('fits', 'does_not_fit', 'archived')),
    verdict_reason TEXT,
    archive_reason TEXT,
    version        INTEGER NOT NULL DEFAULT 1,
    created_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_by     TEXT    NOT NULL,
    updated_via    TEXT    NOT NULL CHECK (updated_via IN ('agent', 'dashboard', 'chat'))
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_care_signals_external ON care_signals(patient_id, external_id);
CREATE INDEX IF NOT EXISTS idx_care_signals_verdict ON care_signals(patient_id, verdict, signal_date);

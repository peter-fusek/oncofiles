-- #1496: the care workspace, area three: care options (studies, drugs, tests
-- considered for the patient) and the search runs that found them. Same
-- mechanics as areas one and two (migrations 138-139): external_id kept as
-- given and UNIQUE per patient, version for optimistic locking, nothing deleted
-- (archived + archive reason), one care_events row per write (area care_options
-- / care_runs). Rules: oncofiles.care_workspace; tools: oncofiles.tools.care_workspace.
--
-- care_runs: one search run (when, what was searched, what it found in short).
--   status: active | archived (vocab care_item_status).
CREATE TABLE IF NOT EXISTS care_runs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id     TEXT    NOT NULL REFERENCES patients(patient_id),
    external_id    TEXT    NOT NULL,
    run_date       TEXT,
    scope          TEXT,
    query_text     TEXT,
    sources_text   TEXT,
    summary_text   TEXT,
    status         TEXT    NOT NULL CHECK (status IN ('active', 'archived')),
    archive_reason TEXT,
    version        INTEGER NOT NULL DEFAULT 1,
    created_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_by     TEXT    NOT NULL,
    updated_via    TEXT    NOT NULL CHECK (updated_via IN ('agent', 'dashboard', 'chat'))
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_care_runs_external ON care_runs(patient_id, external_id);

-- care_options: one option considered.
--   kind:        study | drug | test (vocab care_option_kind).
--   phase_class: phase3 | standard | registered | early | other (vocab care_phase_class).
--   verdict:     recommended | watch | unsuitable | archived (vocab care_verdict);
--                recommended / watch only with phase3 | standard | registered,
--                early only archived with a reason (oncofiles.care_workspace).
--   identifier:  the option's public id as printed (an NCT number, a drug name).
--   run_id:      the search run that found it (optional).
CREATE TABLE IF NOT EXISTS care_options (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id     TEXT    NOT NULL REFERENCES patients(patient_id),
    external_id    TEXT    NOT NULL,
    kind           TEXT    NOT NULL CHECK (kind IN ('study', 'drug', 'test')),
    title          TEXT    NOT NULL,
    identifier     TEXT,
    phase_class    TEXT    CHECK (phase_class IN ('phase3', 'standard', 'registered', 'early', 'other')),
    verdict        TEXT    NOT NULL CHECK (verdict IN ('recommended', 'watch', 'unsuitable', 'archived')),
    verdict_reason TEXT,
    archive_reason TEXT,
    source_url     TEXT,
    note           TEXT,
    run_id         INTEGER REFERENCES care_runs(id),
    sort_order     INTEGER,
    version        INTEGER NOT NULL DEFAULT 1,
    created_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_by     TEXT    NOT NULL,
    updated_via    TEXT    NOT NULL CHECK (updated_via IN ('agent', 'dashboard', 'chat'))
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_care_options_external
    ON care_options(patient_id, external_id);
CREATE INDEX IF NOT EXISTS idx_care_options_verdict
    ON care_options(patient_id, verdict, sort_order);

-- #1496: the care workspace, area two: the questions the caregiver wants to
-- ask the doctor, with the answer once given. Same mechanics as area one
-- (migration 138): external_id kept as given and UNIQUE per patient, version
-- for optimistic locking, nothing deleted (status archived + archive_reason),
-- one care_events row per write (area doctor_questions). Rules:
-- oncofiles.care_workspace; tools: oncofiles.tools.care_workspace.
--
-- Clinical values ARE allowed in the text (the patient's own notes, never sent
-- anywhere); they point to their source through record_refs_json
-- ({"document_ids": [...], "fact_ids": [...]}: this patient's documents and
-- stable fact ids). The text is never a fact source: no extractor, indexer or
-- chat reads this table.
--
-- doctor_questions:
--   status:        open | partly_answered | answered | archived (vocab care_question_status).
--   question_text / answer_text: as written.
--   asked_date / answered_date: calendar days.
--   sort_order:    the order on the caregiver's list.
CREATE TABLE IF NOT EXISTS doctor_questions (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id       TEXT    NOT NULL REFERENCES patients(patient_id),
    external_id      TEXT    NOT NULL,
    topic            TEXT,
    question_text    TEXT    NOT NULL,
    answer_text      TEXT,
    status           TEXT    NOT NULL CHECK (status IN ('open', 'partly_answered', 'answered', 'archived')),
    archive_reason   TEXT,
    asked_date       TEXT,
    answered_date    TEXT,
    sort_order       INTEGER,
    record_refs_json TEXT,
    version          INTEGER NOT NULL DEFAULT 1,
    created_at       TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at       TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_by       TEXT    NOT NULL,
    updated_via      TEXT    NOT NULL CHECK (updated_via IN ('agent', 'dashboard', 'chat'))
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_doctor_questions_external
    ON doctor_questions(patient_id, external_id);
CREATE INDEX IF NOT EXISTS idx_doctor_questions_status
    ON doctor_questions(patient_id, status, sort_order);

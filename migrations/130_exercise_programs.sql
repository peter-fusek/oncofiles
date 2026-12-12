-- #1353 phase 1: exercise programs (rehab dosing) as structured, source-linked
-- data. Design and rules: oncofiles/exercises.py (store: database/_exercises.py,
-- read tool: tools/exercises.py exercise_program). Oncofiles reports what the
-- therapist said and never recommends exercises or doses.
-- Additive only: three new tables, no DML on existing rows, no backfill. The
-- seed rows of exercise_codes are shared reference data (generic, publicly
-- known exercises), never patient data.
-- Rollback: ignore the tables (nothing else reads them).
-- No semicolons inside comments: the best-effort fallback splits on them.
--
-- exercise_codes: shared vocabulary of exercises (the fact_codes pattern, but
-- with an id primary key, rule 1 of the data model conventions).
--   code:                      stable snake_case natural key (UNIQUE).
--   name_sk / name_en:         display names.
--   aliases_json:              JSON array of Slovak and English spellings, matched
--                              folded (lower case, no diacritics).
--   default_body_regions_json: JSON array of body_region codes the exercise
--                              usually trains (a grouping fallback only).
CREATE TABLE IF NOT EXISTS exercise_codes (
    id                        INTEGER PRIMARY KEY AUTOINCREMENT,
    code                      TEXT    NOT NULL UNIQUE,
    name_sk                   TEXT    NOT NULL,
    name_en                   TEXT    NOT NULL,
    aliases_json              TEXT    NOT NULL DEFAULT '[]',
    default_body_regions_json TEXT    NOT NULL DEFAULT '[]',
    created_at                TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- exercise_prescriptions: one exercise of a program as prescribed, one row each.
--   exercise_code_id:  FK to exercise_codes (NULL = not in the vocabulary, the
--                      name_as_spoken is all there is).
--   name_as_spoken:    the exercise's name as the therapist said it.
--   body_region:       vocab body_region. side: vocab exercise_side.
--   position, equipment, frequency_text: as spoken.
--   sets, reps, reps_per_side, steps: counts as spoken.
--   hold_s, transition_s, rest_s: seconds as spoken.
--   frequency_per_week: times a week as spoken (fractional allowed).
--   instructions_json, mistakes_json: JSON arrays of verbatim quotes.
--   prescribed_date:   the day the program was given (ISO day).
--   source_document_id, page_number, evidence, extracted_by, verification:
--                      the provenance set of rule 7. verification is our QA
--                      state (machine | unverified | verified | corrected). An
--                      item from a visit transcript or a video is never machine.
--   source_offset_s:   seconds into the source transcript or video.
--   metadata_json:     unverified_reasons, corrected_from, verified_from, extras.
--   fhir_id:           stable public UUID set by the writer. version: counter.
--   Soft delete only (deleted_at / deleted_by), never a DELETE (#734).
CREATE TABLE IF NOT EXISTS exercise_prescriptions (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id          TEXT    NOT NULL REFERENCES patients(patient_id),
    fhir_id             TEXT    NOT NULL UNIQUE,
    exercise_code_id    INTEGER REFERENCES exercise_codes(id),
    name_as_spoken      TEXT,
    body_region         TEXT,
    side                TEXT,
    position            TEXT,
    equipment           TEXT,
    sets                INTEGER,
    reps                INTEGER,
    reps_per_side       INTEGER,
    hold_s              REAL,
    transition_s        REAL,
    rest_s              REAL,
    steps               INTEGER,
    frequency_text      TEXT,
    frequency_per_week  REAL,
    instructions_json   TEXT    NOT NULL DEFAULT '[]',
    mistakes_json       TEXT    NOT NULL DEFAULT '[]',
    prescribed_date     TEXT,
    source_document_id  INTEGER REFERENCES documents(id),
    page_number         INTEGER,
    source_offset_s     REAL,
    evidence            TEXT,
    extracted_by        TEXT,
    verification        TEXT    NOT NULL DEFAULT 'unverified'
                        CHECK (verification IN ('machine', 'unverified', 'verified', 'corrected')),
    metadata_json       TEXT    NOT NULL DEFAULT '{}',
    version             INTEGER NOT NULL DEFAULT 1,
    created_at          TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at          TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    deleted_at          TEXT,
    deleted_by          TEXT
);

CREATE INDEX IF NOT EXISTS idx_exercise_prescriptions_patient
    ON exercise_prescriptions(patient_id, deleted_at);
CREATE INDEX IF NOT EXISTS idx_exercise_prescriptions_document
    ON exercise_prescriptions(source_document_id);

-- exercise_sources: further documents of an exercise (a demo video, another
-- transcript), with the time range in that document. The generic links table
-- has no offset columns, so the link lives here.
--   role:            vocab exercise_source_role (transcript | video), checked
--                    against the document's category by the store.
--   offset_start_s / offset_end_s: seconds into the document (end >= start).
--   is_confirmed:    1 = a person assigned it, 0 = proposed (phase 3 card).
--   created_by:      the writer's tag (extractor version, keyed caller hash),
--                    never an e-mail.
--   One live link per (exercise, document, role). Soft delete only.
CREATE TABLE IF NOT EXISTS exercise_sources (
    id                        INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id                TEXT    NOT NULL REFERENCES patients(patient_id),
    exercise_prescription_id  INTEGER NOT NULL REFERENCES exercise_prescriptions(id),
    document_id               INTEGER NOT NULL REFERENCES documents(id),
    role                      TEXT    NOT NULL,
    offset_start_s            REAL,
    offset_end_s              REAL,
    is_confirmed              INTEGER NOT NULL DEFAULT 0 CHECK (is_confirmed IN (0, 1)),
    created_by                TEXT,
    created_at                TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at                TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    deleted_at                TEXT,
    deleted_by                TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_exercise_sources_live
    ON exercise_sources(exercise_prescription_id, document_id, role) WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_exercise_sources_patient
    ON exercise_sources(patient_id, exercise_prescription_id);

-- Seed: generic, publicly known exercises. Codes are stable and never renamed.
INSERT OR IGNORE INTO exercise_codes (code, name_sk, name_en, aliases_json, default_body_regions_json) VALUES
('dead_bug', 'Chrobák (dead bug)', 'Dead bug', '["dead bug","deadbug","chrobák","mŕtvy chrobák"]', '["core","lumbar_spine"]'),
('bird_dog', 'Bird dog (opačná ruka a noha v kľaku)', 'Bird dog', '["bird dog","bird-dog","birddog","vtáčí pes"]', '["core","lumbar_spine"]'),
('quadruped_scapular_set', 'Stabilizácia lopatiek v kľaku na štyroch', 'Quadruped scapular set', '["quadruped scapular set","scapular set in quadruped","lopatky v kľaku","stiahnutie lopatiek na štyroch"]', '["scapula_shoulder_girdle"]'),
('lateral_weight_shift_hold', 'Presun váhy do strany s výdržou', 'Lateral weight shift hold', '["lateral weight shift","lateral weight shift hold","weight shift","presun váhy","presun váhy do strany","prenos váhy do strany"]', '["pelvis","hip"]'),
('side_step', 'Krok do strany', 'Side step', '["side step","side steps","sidestep","kroky do strany","úkrok","úkroky"]', '["hip"]'),
('banded_side_step', 'Krok do strany s gumou (monster walk)', 'Banded side step (monster walk)', '["monster walk","banded side step","band walk","lateral band walk","krok do strany s gumou","kroky do strany s gumou","úkroky s gumou"]', '["hip"]'),
('glute_bridge', 'Mostík', 'Glute bridge', '["glute bridge","hip bridge","bridge","mostík","panvový mostík","zdvih panvy"]', '["hip","lumbar_spine"]'),
('plank', 'Plank (podpor na predlaktiach)', 'Plank', '["plank","front plank","planka","doska","podpor na predlaktiach"]', '["core"]'),
('side_plank', 'Bočný plank', 'Side plank', '["side plank","bočný plank","bočná doska","bočný podpor"]', '["core"]'),
('clamshell', 'Mušľa (clamshell)', 'Clamshell', '["clamshell","clam shell","clams","mušľa","mušle","lastúra"]', '["hip"]'),
('squat', 'Drep', 'Squat', '["squat","squats","drep","drepy","podrep"]', '["hip","knee"]'),
('lunge', 'Výpad', 'Lunge', '["lunge","lunges","výpad","výpady"]', '["hip","knee"]'),
('calf_raise', 'Výpon na špičky', 'Calf raise', '["calf raise","calf raises","heel raise","výpon","výpony","výpon na špičky"]', '["ankle_foot"]'),
('cat_cow', 'Mačka a krava', 'Cat-cow', '["cat cow","cat-cow","cat camel","mačka krava","mačka a krava","mačací chrbát"]', '["thoracic_spine","lumbar_spine"]'),
('pelvic_tilt', 'Podsadenie panvy', 'Pelvic tilt', '["pelvic tilt","pelvic tilts","podsadenie panvy","klopenie panvy","sklápanie panvy"]', '["pelvis","lumbar_spine"]'),
('wall_slide', 'Posun rúk po stene', 'Wall slide', '["wall slide","wall slides","wall angel","posun po stene","kĺzanie po stene"]', '["scapula_shoulder_girdle","shoulder"]'),
('thoracic_rotation', 'Rotácia hrudnej chrbtice', 'Thoracic rotation', '["thoracic rotation","open book","rotácia hrudnej chrbtice","rotácia hrudníka","otvorená kniha"]', '["thoracic_spine"]');

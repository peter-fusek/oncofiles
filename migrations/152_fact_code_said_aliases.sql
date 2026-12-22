-- Migration 152: names people SAY for a fact code (#1560, epic #1552).
-- fact_codes.aliases holds PRINTED labels: the lab rule parsers and the lab
-- verifier read it, so a new alias there changes what documents yield (the
-- INDEX_VERSION rule). A person in a conversation says other words ("pulz",
-- "tep", "telesna hmotnost"). said_aliases_json (a JSON array, NULL = none)
-- holds those. Only the chat tidy reads it (oncofiles.chat_tidy.said_names,
-- through db.fact_code_said_aliases). facts_rules.Vocabulary never loads it,
-- so no parser, verifier or index result changes.
-- A heart rate said in a conversation had no code: HR_REST is a device-only
-- code (category device_metric, a resting average of a wearable). HR_SPOT
-- is the spot value. Its aliases stay empty and it carries no LOINC on
-- purpose, so no printed label and no printed LOINC maps to it. Its only
-- vocabulary key is the code itself, which no document prints and which is
-- too short for the one-typo label match (a code spelled like its English
-- name would fuzzy-match that printed label).
-- Reference data only, no patient data. Additive and idempotent: INSERT OR
-- IGNORE never overwrites a row, an UPDATE only fills an empty column.
-- Rollback: ignore the column and the code.
-- No semicolons inside comments: the best-effort fallback splits on them.
ALTER TABLE fact_codes ADD COLUMN said_aliases_json TEXT;

INSERT OR IGNORE INTO fact_codes
    (code, category, name_sk, name_en, loinc, unit_canonical, aliases, unit_conversions,
     plausible_low, plausible_high)
VALUES
('HR_SPOT', 'vital', 'Srdcová frekvencia', 'Heart rate', NULL, '/min', '[]',
 '{"bpm": 1, "1/min": 1, "za minútu": 1, "za minutu": 1, "per minute": 1}', 20, 250);

UPDATE fact_codes SET said_aliases_json =
    '["Pulz","Tep","Puls","Pulse","Tepová frekvencia","Tepová frekvence","Srdeční frekvence","Srdcový tep"]'
    WHERE code = 'HR_SPOT' AND said_aliases_json IS NULL;
UPDATE fact_codes SET said_aliases_json = '["Telesná hmotnosť","Tělesná hmotnost"]'
    WHERE code = 'WEIGHT' AND said_aliases_json IS NULL;
UPDATE fact_codes SET said_aliases_json = '["Telesná výška","Tělesná výška"]'
    WHERE code = 'HEIGHT' AND said_aliases_json IS NULL;

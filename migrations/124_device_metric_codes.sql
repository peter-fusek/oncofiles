-- Migration 124: device metrics as fact codes (#1304, epic #762).
-- The shared base of the device connectors writes measurements through
-- device_store as clinical_records facts with verification device. Each
-- vendor metric maps to ONE fact code with its LOINC code, its canonical
-- unit (UCUM-compatible) and a plausibility range.
-- Reused codes: body weight, systolic and diastolic blood pressure and body
-- temperature already exist for document values (migration 072). They only
-- get their LOINC code here. Their plausibility ranges stay unset on purpose:
-- the lab rule parsers read them, so a new range could drop a parsed value and
-- would need an INDEX_VERSION bump (a separate maintainer decision).
-- New codes use category device_metric: the lab Vocabulary never loads them
-- (facts_rules.DEVICE_CODE_CATEGORY), so their names never become aliases of
-- printed document labels and the rule parsers store exactly what they stored
-- before. aliases stays empty for the same reason.
-- Reference data only, no patient data. Additive and idempotent: INSERT OR
-- IGNORE never overwrites a row, an UPDATE only fills an empty LOINC column.
-- No semicolons inside comments: the best-effort fallback splits on them.

INSERT OR IGNORE INTO fact_codes
    (code, category, name_sk, name_en, loinc, unit_canonical, aliases, unit_conversions,
     plausible_low, plausible_high)
VALUES
('HR_REST', 'device_metric', 'Pokojová srdcová frekvencia', 'Resting heart rate', '40443-4', '/min', '[]', '{"bpm": 1}', 20, 250),
('HRV', 'device_metric', 'Variabilita srdcovej frekvencie (SDNN)', 'Heart rate variability (SDNN)', '80404-7', 'ms', '[]', '{}', 1, 500),
('SPO2', 'device_metric', 'Saturácia krvi kyslíkom (pulzná oxymetria)', 'Oxygen saturation (pulse oximetry)', '59408-5', '%', '[]', '{}', 50, 100),
('STEPS', 'device_metric', 'Počet krokov za deň', 'Steps per day', '41950-7', '{steps}', '[]', '{"steps": 1}', 0, 100000),
('SLEEP_DURATION', 'device_metric', 'Dĺžka spánku', 'Sleep duration', '93832-4', 'h', '[]', '{"min": 0.016666666666666666, "s": 0.0002777777777777778}', 0, 24),
('ACTIVE_ENERGY', 'device_metric', 'Aktívny energetický výdaj', 'Active energy burned', '41981-2', 'kcal', '[]', '{"kj": 0.2390057361376673}', 0, 10000);

UPDATE fact_codes SET loinc = '29463-7' WHERE code = 'WEIGHT' AND loinc IS NULL;
UPDATE fact_codes SET loinc = '8480-6' WHERE code = 'BP_SYS' AND loinc IS NULL;
UPDATE fact_codes SET loinc = '8462-4' WHERE code = 'BP_DIA' AND loinc IS NULL;
UPDATE fact_codes SET loinc = '8310-5' WHERE code = 'TEMP' AND loinc IS NULL;

-- Migration 153: thyroid, diabetes and lipid lab codes in fact_codes
-- (#1645 U-031, #814).
-- Reference data only (public LOINC codes, generic Slovak, Czech and English
-- lab test names), no patient data, no dependency on any patient row. Built
-- from public knowledge, never from document lines.
-- None of TSH, FT4, FT3, ANTI_TPO, ANTI_TG, HBA1C, HBA1C_PCT, LDL or HDL had a
-- code before (no alias of an existing code names them). GLU, CHOL and TRIG
-- exist already: GLU and CHOL gain aliases, CHOL and TRIG ranges while empty.
-- HbA1c: the IFCC value (mmol/mol) and the DCCT / NGSP value (percent) are two
-- codes. The relation between them is affine, not a factor, so unit_conversions
-- (multiplicative) can never hold it: neither code converts into the other.
-- HBA1C_PCT is the percent twin of HBA1C, so the existing percent split of the
-- lab rule parsers and the lab verifier files "HbA1c 6,1 %" under HBA1C_PCT and
-- "HbA1c 43 mmol/mol" under HBA1C. A value printed without a unit stays on
-- HBA1C, whose plausible range refuses a percent-sized number.
-- Anti-TPO and anti-TG: IU/mL equals kIU/L exactly. Arbitrary U/mL is not
-- converted (it is not always the international unit), so such a value keeps
-- its printed unit and no canonical value.
-- The bare abbreviation TG is not an alias of anything: labs print it for
-- triglycerides and for thyroglobulin.
-- Plausibility ranges are in unit_canonical (#929): wide bounds that only
-- refuse a misread value, never a real one.
-- Additive and idempotent: INSERT OR IGNORE for new codes, aliases appended
-- only when not present yet, ranges only while empty, nothing renamed, moved
-- or removed.
-- The codes are on the lab side of the vocabulary, so the lab rule parsers
-- read the aliases too (INDEX_VERSION bump in the same change).
-- No semicolons inside comments: the best-effort fallback splits on them.

INSERT OR IGNORE INTO fact_codes (code, category, name_sk, name_en, loinc, unit_canonical, aliases, unit_conversions) VALUES
('TSH', 'lab', 'Tyreotropín (TSH)', 'Thyroid-stimulating hormone (TSH)', '3016-3', 'mIU/L', '["TSH","hTSH","Tyreotropín","Tyreotropin","Tyreotropný hormón","Tyreotropní hormon","Thyreotropin","Thyrotropin","Thyroid stimulating hormone","Thyroid-stimulating hormone"]', '{"mU/l": 1, "uIU/ml": 1, "uU/ml": 1}'),
('FT4', 'lab', 'Voľný tyroxín (fT4)', 'Free thyroxine (fT4)', '3024-7', 'pmol/L', '["FT4","Voľný tyroxín","Volný tyroxin","Tyroxín voľný","Tyroxin volný","Voľný T4","Volný T4","T4 voľný","T4 volný","Free T4","Free thyroxine"]', '{"ng/dl": 12.87}'),
('FT3', 'lab', 'Voľný trijódtyronín (fT3)', 'Free triiodothyronine (fT3)', '3051-0', 'pmol/L', '["FT3","Voľný trijódtyronín","Volný trijodtyronin","Trijódtyronín voľný","Trijodtyronin volný","Voľný T3","Volný T3","T3 voľný","T3 volný","Free T3","Free triiodothyronine"]', '{"pg/ml": 1.536}'),
('ANTI_TPO', 'lab', 'Protilátky proti tyreoperoxidáze (anti-TPO)', 'Thyroid peroxidase antibodies (anti-TPO)', '8099-4', 'kIU/L', '["Anti-TPO","Anti TPO","aTPO","TPO Ab","TPOAb","Anti-TPO protilátky","Protilátky proti tyreoperoxidáze","Protilátky proti TPO","Protilátky anti-TPO","Thyroid peroxidase antibodies","Anti-thyroid peroxidase antibodies"]', '{"IU/ml": 1}'),
('ANTI_TG', 'lab', 'Protilátky proti tyreoglobulínu (anti-TG)', 'Thyroglobulin antibodies (anti-TG)', '8098-6', 'kIU/L', '["Anti-TG","Anti TG","TgAb","Tg Ab","Anti-TG protilátky","Protilátky proti tyreoglobulínu","Protilátky proti tyreoglobulinu","Protilátky anti-TG","Thyroglobulin antibodies","Anti-thyroglobulin antibodies"]', '{"IU/ml": 1}'),
('HBA1C', 'lab', 'Glykovaný hemoglobín HbA1c (IFCC)', 'Glycated haemoglobin HbA1c (IFCC)', '59261-8', 'mmol/mol', '["HbA1c","HbA1c IFCC","HbA1c (IFCC)","HbA1c-IFCC","Glykovaný hemoglobín","Glykovaný hemoglobin","Glykovaný hemoglobín HbA1c","Glykovaný hemoglobin HbA1c","Glykozylovaný hemoglobín","Glykohemoglobín","Glykohemoglobin","Hemoglobín A1c","Hemoglobin A1c","Glycated haemoglobin","Glycated hemoglobin"]', '{}'),
('HBA1C_PCT', 'lab', 'Glykovaný hemoglobín HbA1c (DCCT, %)', 'Glycated haemoglobin HbA1c (DCCT, %)', '4548-4', '%', '["HbA1c %","HbA1c DCCT","HbA1c (DCCT)","HbA1c-DCCT","HbA1c NGSP","HbA1c (NGSP)","HbA1c-NGSP"]', '{}'),
('LDL', 'lab', 'LDL cholesterol', 'LDL cholesterol', NULL, 'mmol/L', '["LDL","LDL-C","LDL cholesterol","LDL-cholesterol","LDL cholesterol vypočítaný","LDL-cholesterol vypočítaný","LDL cholesterol počítaný","Cholesterol LDL","Cholesterol-LDL","LDL chol","LDL-chol"]', '{"mg/dl": 0.02586}'),
('HDL', 'lab', 'HDL cholesterol', 'HDL cholesterol', NULL, 'mmol/L', '["HDL","HDL-C","HDL cholesterol","HDL-cholesterol","Cholesterol HDL","Cholesterol-HDL","HDL chol","HDL-chol"]', '{"mg/dl": 0.02586}');

UPDATE fact_codes SET plausible_low = 0, plausible_high = 500
WHERE code = 'TSH' AND plausible_low IS NULL AND plausible_high IS NULL;
UPDATE fact_codes SET plausible_low = 0, plausible_high = 200
WHERE code = 'FT4' AND plausible_low IS NULL AND plausible_high IS NULL;
UPDATE fact_codes SET plausible_low = 0, plausible_high = 100
WHERE code = 'FT3' AND plausible_low IS NULL AND plausible_high IS NULL;
UPDATE fact_codes SET plausible_low = 0, plausible_high = 100000
WHERE code = 'ANTI_TPO' AND plausible_low IS NULL AND plausible_high IS NULL;
UPDATE fact_codes SET plausible_low = 0, plausible_high = 100000
WHERE code = 'ANTI_TG' AND plausible_low IS NULL AND plausible_high IS NULL;
UPDATE fact_codes SET plausible_low = 10, plausible_high = 250
WHERE code = 'HBA1C' AND plausible_low IS NULL AND plausible_high IS NULL;
UPDATE fact_codes SET plausible_low = 2, plausible_high = 25
WHERE code = 'HBA1C_PCT' AND plausible_low IS NULL AND plausible_high IS NULL;
UPDATE fact_codes SET plausible_low = 0, plausible_high = 40
WHERE code = 'LDL' AND plausible_low IS NULL AND plausible_high IS NULL;
UPDATE fact_codes SET plausible_low = 0, plausible_high = 10
WHERE code = 'HDL' AND plausible_low IS NULL AND plausible_high IS NULL;
UPDATE fact_codes SET plausible_low = 0, plausible_high = 50
WHERE code = 'CHOL' AND plausible_low IS NULL AND plausible_high IS NULL;
UPDATE fact_codes SET plausible_low = 0, plausible_high = 200
WHERE code = 'TRIG' AND plausible_low IS NULL AND plausible_high IS NULL;

-- aliases for existing codes: one row per (code, alias), appended when absent
CREATE TEMP TABLE IF NOT EXISTS _m153_aliases (code TEXT NOT NULL, alias TEXT NOT NULL);
DELETE FROM _m153_aliases;
INSERT INTO _m153_aliases (code, alias) VALUES
('GLU', 'Glykémia'), ('GLU', 'Glykemie'), ('GLU', 'Glykémia nalačno'), ('GLU', 'Glykemie nalačno'),
('GLU', 'Glukóza nalačno'), ('GLU', 'Glukóza na lačno'), ('GLU', 'Fasting glucose'),
('CHOL', 'Cholesterol celk.'), ('CHOL', 'Celk. cholesterol'), ('CHOL', 'Cholesterol total');
UPDATE fact_codes SET aliases = (
    SELECT json_group_array(value) FROM (
        SELECT value FROM json_each(fact_codes.aliases)
        UNION ALL
        SELECT a.alias FROM _m153_aliases a
        WHERE a.code = fact_codes.code
          AND a.alias NOT IN (SELECT value FROM json_each(fact_codes.aliases))
    )
)
WHERE code IN (SELECT code FROM _m153_aliases);
DROP TABLE IF EXISTS _m153_aliases;

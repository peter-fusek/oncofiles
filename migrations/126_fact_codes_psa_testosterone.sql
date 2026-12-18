-- Migration 126: PSA, free PSA, free/total PSA ratio and total testosterone
-- in fact_codes (#1248, #814).
-- Reference data only (public LOINC codes, generic Slovak and English lab
-- test names and the national lab item naming of the form
-- analyte_specimen Qn method), no patient data, no dependency on any patient
-- row. None of these tests had a code before (no alias of an existing code
-- names them), so nothing is reused or renamed.
-- PSA and free PSA are tumour markers like CEA (same canonical unit, ug/L
-- equals ng/mL). The ratio is its own code PSA_FREE_RATIO (never a _PCT
-- variant, which the verifier treats as the percent twin of a count).
-- Plausibility ranges are in unit_canonical (#929): wide bounds that only
-- refuse a misread value, never a real one.
-- Additive and idempotent: INSERT OR IGNORE, ranges only while empty.
-- The codes are on the lab side of the vocabulary, so the lab rule parsers
-- read the aliases too (INDEX_VERSION bump in the same change).
-- No semicolons inside comments: the best-effort fallback splits on them.

INSERT OR IGNORE INTO fact_codes (code, category, name_sk, name_en, loinc, unit_canonical, aliases, unit_conversions) VALUES
('PSA', 'tumor_marker', 'PSA celkový', 'Prostate-specific antigen, total', '2857-1', 'µg/L', '["PSA","tPSA","PSA celkový","Celkový PSA","PSA total","Total PSA","Prostatický špecifický antigén","Prostate specific antigen","PSA_S/P Qn IA","PSA_S/P Qn"]', '{"ng/ml": 1}'),
('PSA_FREE', 'tumor_marker', 'PSA voľný', 'Prostate-specific antigen, free', '10886-0', 'µg/L', '["fPSA","PSA voľný","Voľný PSA","PSA free","Free PSA","fPSA_S/P Qn IA","fPSA_S/P Qn"]', '{"ng/ml": 1}'),
('PSA_FREE_RATIO', 'tumor_marker', 'Pomer voľný/celkový PSA', 'Free/total PSA ratio', '12841-3', '%', '["fPSA/tPSA","fPSA/PSA","Pomer fPSA/tPSA","Pomer fPSA/PSA","Pomer voľný/celkový PSA","PSA free/total","Free/total PSA","Free/total PSA ratio"]', '{}'),
('TESTO', 'lab', 'Testosterón celkový', 'Testosterone, total', '2986-8', 'nmol/L', '["Testosterón","Testosteron","Testosterone","Testosterón celkový","Celkový testosterón","Total testosterone","Testost","Testost_S/P Qn","Testost_S/P Qn IA"]', '{"ng/dl": 0.03467, "ng/ml": 3.467}');

UPDATE fact_codes SET plausible_low = 0, plausible_high = 10000
WHERE code = 'PSA' AND plausible_low IS NULL AND plausible_high IS NULL;
UPDATE fact_codes SET plausible_low = 0, plausible_high = 1000
WHERE code = 'PSA_FREE' AND plausible_low IS NULL AND plausible_high IS NULL;
UPDATE fact_codes SET plausible_low = 0, plausible_high = 100
WHERE code = 'PSA_FREE_RATIO' AND plausible_low IS NULL AND plausible_high IS NULL;
UPDATE fact_codes SET plausible_low = 0, plausible_high = 200
WHERE code = 'TESTO' AND plausible_low IS NULL AND plausible_high IS NULL;

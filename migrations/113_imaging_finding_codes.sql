-- Migration 113: codes for size-less imaging findings and the radiologist's
-- conclusion, read by the clinical extractor llm-clinical-v12 (#1095).
-- Additive only: two vocabulary rows, no patient data, nothing moved.
--
-- * IMAGING_FINDING: a finding of an imaging report without a size (status
--   such as no change, not visible, new, ascites, an organ size given as text).
--   clinical_records.param holds the site as printed, value_text the finding.
-- * IMAGING_CONCLUSION: the radiologist's conclusion, value_text verbatim.
-- Both are category imaging (so timeline_v and the dashboard feed show them
-- next to the lesion sizes) with no unit. Their only alias is the code
-- itself, so no printed lab label can match them.
-- No semicolons inside comments: the best-effort fallback splits on them.

INSERT OR IGNORE INTO fact_codes (code, category, name_sk, name_en, loinc, unit_canonical, aliases, unit_conversions) VALUES
('IMAGING_FINDING', 'imaging', 'Nález zobrazovacieho vyšetrenia', 'Imaging finding', NULL, NULL, '[]', '{}'),
('IMAGING_CONCLUSION', 'imaging', 'Záver zobrazovacieho vyšetrenia', 'Imaging conclusion', NULL, NULL, '[]', '{}');

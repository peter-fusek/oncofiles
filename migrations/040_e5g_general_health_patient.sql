-- Migration 040: Configure e5g as general health patient.
-- Sets profile to 'general' and creates patient context with DOB/sex for
-- preventive care screening. Merges with the archived peter-fusek-2 slug.
-- Personal values replaced with invented ones (fresh databases only).

UPDATE patients SET profile = 'general' WHERE patient_id = '40a0e0c2-ddc7-4402-909a-0b0f09926917';

INSERT INTO patient_context (patient_id, context_json, updated_at)
VALUES (
    '40a0e0c2-ddc7-4402-909a-0b0f09926917',
    '{"name":"Example General Patient","patient_type":"general","date_of_birth":"2027-01-15","sex":"male","diagnosis":"","staging":"","histology":"","tumor_site":"","diagnosis_date":"","biomarkers":{},"treatment":{},"metastases":[],"comorbidities":[],"surgeries":[{"date":"2027-02-01","procedure":"Example procedure"}],"physicians":{},"excluded_therapies":[],"note":"General health patient. Preventive care, periodic screenings."}',
    strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
)
ON CONFLICT(patient_id) DO UPDATE SET
    context_json = excluded.context_json,
    updated_at = excluded.updated_at;

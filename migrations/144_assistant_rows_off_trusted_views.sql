-- Migration 144: assistant-entered rows never reach the trusted views (#1554).
-- View definitions only; no patient data, no row changed or deleted.
--
-- A row an AI assistant entered through a user tool (#1387: extracted_by
-- 'assistant:<client kind>') has no printed source. Even after a person
-- confirms it, it must never become the "latest" value of a code
-- (latest_fact_v: patient_overview, public read-only links) nor a timeline_v
-- row. Readers that show such rows with their label (list_clinical_records,
-- fact_series, the timeline tool's separate entered_by_assistant section)
-- read clinical_records / fact_series_v, which are unchanged.
--
-- latest_fact_v: the 075 definition with the assistant family left out of
-- both the row and the MAX subquery (a later assistant row never hides the
-- newest printed one).
-- timeline_v: the 086 definition, same columns in the same order (the 13
-- columns of 084 first, then page_number, date_source, detail, extracted_by),
-- with the assistant family left out of every branch that has extracted_by.
-- COALESCE keeps rows whose extracted_by is NULL (legacy / manual rows).

DROP VIEW IF EXISTS latest_fact_v;
DROP VIEW IF EXISTS timeline_v;

CREATE VIEW latest_fact_v AS
SELECT s.* FROM fact_series_v s
 WHERE s.code IS NOT NULL AND s.verification != 'unverified'
   AND COALESCE(s.extracted_by, '') NOT LIKE 'assistant:%'
   AND s.effective_at = (
       SELECT MAX(s2.effective_at) FROM fact_series_v s2
        WHERE s2.patient_id = s.patient_id AND s2.code = s.code
          AND s2.verification != 'unverified'
          AND COALESCE(s2.extracted_by, '') NOT LIKE 'assistant:%');

CREATE VIEW timeline_v AS
SELECT e.patient_id, e.start_at AS at,
       CASE WHEN e.status = 'planned' THEN 'planned' ELSE 'encounter' END AS kind,
       e.title AS title, NULL AS value, NULL AS unit, NULL AS flag, e.verification AS verification,
       COALESCE(e.source_document_id,
                (SELECT MIN(d.id) FROM documents d WHERE d.encounter_id = e.id
                    AND d.deleted_at IS NULL)) AS source_document_id,
       'encounter' AS entity, e.id AS entity_id,
       e.organization_id AS organization_id, e.practitioner_id AS practitioner_id,
       e.page_number AS page_number,
       CASE WHEN e.source_document_id IS NOT NULL THEN 'printed' END AS date_source,
       NULL AS detail, e.extracted_by AS extracted_by
  FROM encounters e WHERE e.deleted_at IS NULL
   AND COALESCE(e.extracted_by, '') NOT LIKE 'assistant:%'
UNION ALL
SELECT d.patient_id, d.document_date, 'document', COALESCE(d.title, d.filename),
       NULL, NULL, NULL, NULL, d.id, 'document', d.id, d.organization_id, d.practitioner_id,
       NULL, NULL, NULL, NULL
  FROM documents d WHERE d.deleted_at IS NULL
UNION ALL
SELECT t.patient_id, t.event_date, 'treatment', t.title, NULL, NULL, NULL, NULL,
       t.source_document_id, 'treatment_event', t.id, NULL, NULL,
       NULL, NULL, NULL, NULL
  FROM treatment_events t WHERE t.deleted_at IS NULL
UNION ALL
SELECT s.patient_id, s.effective_at, s.category, s.name_en,
       COALESCE(s.value_text, CAST(s.value_num AS TEXT)), s.unit, s.flag, s.verification,
       s.source_document_id, 'fact', s.id, s.organization_id, s.practitioner_id,
       s.page_number, NULL, s.label_original, s.extracted_by
  FROM fact_series_v s
 WHERE (s.category IN ('condition', 'procedure', 'genetic_variant', 'biomarker',
                       'medication', 'imaging')
        OR s.flag IS NOT NULL)
   AND COALESCE(s.extracted_by, '') NOT LIKE 'assistant:%'
UNION ALL
SELECT c.patient_id, COALESCE(c.asserted_at, c.onset_at, c.recorded_at, d.document_date),
       'condition', c.printed_text,
       (SELECT st.printed FROM cancer_stages st WHERE st.condition_id = c.id
           AND st.patient_id = c.patient_id AND st.deleted_at IS NULL
         ORDER BY st.id DESC LIMIT 1),
       NULL, NULL, c.verification, c.source_document_id, 'condition', c.id, NULL, NULL,
       c.page_number,
       CASE WHEN COALESCE(c.asserted_at, c.onset_at) IS NOT NULL THEN 'printed'
            ELSE 'document' END,
       c.body_site, c.extracted_by
  FROM conditions c
  LEFT JOIN documents d ON d.id = c.source_document_id AND d.patient_id = c.patient_id
 WHERE c.deleted_at IS NULL AND COALESCE(c.extracted_by, '') NOT LIKE 'assistant:%'
UNION ALL
SELECT tc.patient_id, COALESCE(tc.start_at, d.document_date), 'treatment', tc.regimen_printed,
       tc.intent, NULL, NULL, tc.verification, tc.source_document_id, 'treatment_course', tc.id,
       NULL, NULL, tc.page_number,
       CASE WHEN tc.start_at IS NOT NULL THEN 'printed' ELSE 'document' END,
       tc.end_at, tc.extracted_by
  FROM treatment_courses tc
  LEFT JOIN documents d ON d.id = tc.source_document_id AND d.patient_id = tc.patient_id
 WHERE tc.deleted_at IS NULL AND COALESCE(tc.extracted_by, '') NOT LIKE 'assistant:%'
UNION ALL
SELECT cy.patient_id, COALESCE(cy.actual_at, cy.planned_at, d.document_date),
       CASE WHEN cy.status = 'planned' THEN 'planned' ELSE 'treatment' END,
       TRIM(COALESCE(tc.regimen_printed, '') || ' ' || COALESCE(cy.cycle_number_printed, '')),
       cy.status, NULL, NULL, cy.verification, cy.source_document_id, 'treatment_cycle', cy.id,
       NULL, NULL, cy.page_number,
       CASE WHEN COALESCE(cy.actual_at, cy.planned_at) IS NOT NULL THEN 'printed'
            ELSE 'document' END,
       cy.status_reason, cy.extracted_by
  FROM treatment_cycles cy
  LEFT JOIN treatment_courses tc ON tc.id = cy.course_id AND tc.patient_id = cy.patient_id
  LEFT JOIN documents d ON d.id = cy.source_document_id AND d.patient_id = cy.patient_id
 WHERE cy.deleted_at IS NULL AND COALESCE(cy.extracted_by, '') NOT LIKE 'assistant:%'
UNION ALL
SELECT m.patient_id, COALESCE(m.effective_start, m.authored_at, d.document_date), 'medication',
       m.ingredient_printed, m.dose_printed, m.route, NULL, m.verification,
       m.source_document_id, 'medication_event', m.id, NULL, NULL, m.page_number,
       CASE WHEN COALESCE(m.effective_start, m.authored_at) IS NOT NULL THEN 'printed'
            ELSE 'document' END,
       m.kind, m.extracted_by
  FROM medication_events m
  LEFT JOIN documents d ON d.id = m.source_document_id AND d.patient_id = m.patient_id
 WHERE m.deleted_at IS NULL AND COALESCE(m.extracted_by, '') NOT LIKE 'assistant:%'
UNION ALL
SELECT p.patient_id, COALESCE(p.performed_at, d.document_date), 'procedure', p.printed_text,
       p.kind, NULL, NULL, p.verification, p.source_document_id, 'procedure', p.id,
       p.organization_id, p.performer_practitioner_id, p.page_number,
       CASE WHEN p.performed_at IS NOT NULL THEN 'printed' ELSE 'document' END,
       p.performed_end, p.extracted_by
  FROM procedures p
  LEFT JOIN documents d ON d.id = p.source_document_id AND d.patient_id = p.patient_id
 WHERE p.deleted_at IS NULL AND COALESCE(p.extracted_by, '') NOT LIKE 'assistant:%';

-- Migration 054: Set caregiver_email on all patients for access control (#377)
--
-- With admin bypass removed from patient listing, every patient must have
-- caregiver_email set to the email(s) of users who should see them.
-- Supports comma-separated emails for multiple caregivers.

-- q1b: the maintainer is caregiver via both addresses
UPDATE patients
SET caregiver_email = 'caregiver-a@example.test,caregiver-b@example.test'
WHERE slug = 'q1b'
  AND EXISTS (SELECT 1 FROM patients WHERE slug = 'q1b');

-- e5g: the maintainer's own patient
UPDATE patients
SET caregiver_email = 'caregiver-a@example.test,caregiver-b@example.test'
WHERE slug = 'e5g'
  AND EXISTS (SELECT 1 FROM patients WHERE slug = 'e5g');

-- peter-fusek-2 (archived): the maintainer's old patient
UPDATE patients
SET caregiver_email = 'caregiver-a@example.test,caregiver-b@example.test'
WHERE slug = 'peter-fusek-2'
  AND EXISTS (SELECT 1 FROM patients WHERE slug = 'peter-fusek-2');

-- test-patient: first address only (for testing)
UPDATE patients
SET caregiver_email = 'caregiver-a@example.test'
WHERE slug = 'test-patient'
  AND EXISTS (SELECT 1 FROM patients WHERE slug = 'test-patient');

-- nora-antalova: already correct, no change needed

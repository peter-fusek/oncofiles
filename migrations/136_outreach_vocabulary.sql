-- #1175 follow-up (caregiver feedback 2026-12-15): outreach vocabulary and
-- e-mail-sourced contacts.
--   * lead_type gains second_opinion | tumor_board (leads that are neither a
--     trial site, a sponsor nor a manufacturer);
--   * channel (leads and messages) gains linkedin;
--   * outreach_leads.contact_source_gmail_message_id: a contact counts as
--     verified with a verified date and EITHER a source URL OR the Gmail id of
--     the received e-mail it came from (oncofiles.outreach.contact_status).
-- SQLite cannot change a CHECK in place, so both tables are rebuilt (the
-- documented twelve-step procedure: foreign keys off, new table, copy every
-- row with an explicit column list, drop, rename, indexes, foreign keys on).
-- outreach_events keeps its rows; its references name the tables, which exist
-- again under the same names. Nothing is deleted: every row is copied with
-- its id (explicit `id` in both column lists, so outreach_messages.lead_id and
-- outreach_events.lead_id / message_id keep pointing at the same rows; the
-- AUTOINCREMENT sequence of the new table starts above the copied max). The
-- originals have no triggers; their five indexes are recreated below. Small tables (the CRM of one caregiver), so one transaction is fine.
PRAGMA foreign_keys = OFF;

BEGIN;

CREATE TABLE outreach_leads_v136 (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id            TEXT    NOT NULL REFERENCES patients(patient_id),
    external_id           TEXT,
    institution           TEXT,
    person                TEXT,
    person_role           TEXT,
    lead_type             TEXT    NOT NULL CHECK (lead_type IN ('trial_site', 'sponsor', 'manufacturer', 'expert', 'home_centre',
                              'second_opinion', 'tumor_board')),
    country               TEXT,
    city                  TEXT,
    distance_km           REAL,
    stage                 TEXT    NOT NULL CHECK (stage IN ('candidate', 'proposed',
                              'sent_waiting', 'replied', 'waiting_trigger', 'closed')),
    close_reason          TEXT,
    waiting_on            TEXT    CHECK (waiting_on IN ('caregiver', 'agent', 'response', 'trigger', 'nobody')),
    match_score           INTEGER CHECK (match_score BETWEEN 0 AND 100),
    score_diagnosis       INTEGER CHECK (score_diagnosis BETWEEN 0 AND 30),
    score_molecular       INTEGER CHECK (score_molecular BETWEEN 0 AND 25),
    score_evidence        INTEGER CHECK (score_evidence BETWEEN 0 AND 20),
    score_availability    INTEGER CHECK (score_availability BETWEEN 0 AND 15),
    score_contact         INTEGER CHECK (score_contact BETWEEN 0 AND 10),
    why_fits              TEXT,
    addressee_motivation  TEXT,
    ask                   TEXT,
    channel               TEXT    CHECK (channel IN ('email', 'phone', 'web_form', 'letter',
                              'in_person', 'video_call', 'linkedin', 'other')),
    contact               TEXT,
    contact_source        TEXT,
    contact_source_url    TEXT,
    contact_source_gmail_message_id TEXT,
    contact_verified_date TEXT,
    contact_status        TEXT    CHECK (contact_status IN ('verified', 'needs_verification')),
    trigger_type          TEXT    CHECK (trigger_type IN ('study', 'signal', 'state')),
    trigger_ref           TEXT,
    trigger_text          TEXT,
    next_step             TEXT,
    next_step_date        TEXT,
    draft_subject         TEXT,
    draft_text            TEXT,
    draft_lang            TEXT,
    note                  TEXT,
    record_refs_json      TEXT,
    added_date            TEXT,
    stage_at              TEXT,
    version               INTEGER NOT NULL DEFAULT 1,
    created_at            TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at            TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_by            TEXT    NOT NULL,
    updated_via           TEXT    NOT NULL CHECK (updated_via IN ('agent', 'dashboard', 'chat', 'operator'))
);
INSERT INTO outreach_leads_v136 (id, patient_id, external_id, institution, person, person_role, lead_type, country, city, distance_km, stage, close_reason, waiting_on, match_score, score_diagnosis, score_molecular, score_evidence, score_availability, score_contact, why_fits, addressee_motivation, ask, channel, contact, contact_source, contact_source_url, contact_verified_date, contact_status, trigger_type, trigger_ref, trigger_text, next_step, next_step_date, draft_subject, draft_text, draft_lang, note, record_refs_json, added_date, stage_at, version, created_at, updated_at, updated_by, updated_via)
    SELECT id, patient_id, external_id, institution, person, person_role, lead_type, country, city, distance_km, stage, close_reason, waiting_on, match_score, score_diagnosis, score_molecular, score_evidence, score_availability, score_contact, why_fits, addressee_motivation, ask, channel, contact, contact_source, contact_source_url, contact_verified_date, contact_status, trigger_type, trigger_ref, trigger_text, next_step, next_step_date, draft_subject, draft_text, draft_lang, note, record_refs_json, added_date, stage_at, version, created_at, updated_at, updated_by, updated_via FROM outreach_leads;

CREATE TABLE outreach_messages_v136 (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id       TEXT    NOT NULL REFERENCES patients(patient_id),
    lead_id          INTEGER NOT NULL REFERENCES outreach_leads(id),
    external_id      TEXT,
    message_date     TEXT    NOT NULL,
    direction        TEXT    NOT NULL CHECK (direction IN ('sent', 'received', 'internal')),
    channel          TEXT    CHECK (channel IN ('email', 'phone', 'web_form', 'letter',
                         'in_person', 'video_call', 'linkedin', 'other')),
    sender           TEXT,
    recipient        TEXT,
    subject          TEXT,
    summary          TEXT,
    source_account   TEXT,
    thread_url       TEXT,
    thread_id        TEXT,
    gmail_message_id TEXT,
    created_at       TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    created_by       TEXT    NOT NULL,
    created_via      TEXT    NOT NULL CHECK (created_via IN ('agent', 'dashboard', 'chat', 'operator'))
);
INSERT INTO outreach_messages_v136 (id, patient_id, lead_id, external_id, message_date, direction, channel, sender, recipient, subject, summary, source_account, thread_url, thread_id, gmail_message_id, created_at, created_by, created_via)
    SELECT id, patient_id, lead_id, external_id, message_date, direction, channel, sender, recipient, subject, summary, source_account, thread_url, thread_id, gmail_message_id, created_at, created_by, created_via FROM outreach_messages;

-- keep each AUTOINCREMENT counter at least where it was (a dropped table loses
-- its sqlite_sequence row; the copy alone would only carry max(id))
CREATE TEMP TABLE outreach_seq_v136 AS
    SELECT name, seq FROM sqlite_sequence WHERE name IN ('outreach_leads', 'outreach_messages');

DROP TABLE outreach_messages;
DROP TABLE outreach_leads;
ALTER TABLE outreach_leads_v136 RENAME TO outreach_leads;
ALTER TABLE outreach_messages_v136 RENAME TO outreach_messages;

UPDATE sqlite_sequence
    SET seq = MAX(seq, COALESCE(
        (SELECT o.seq FROM temp.outreach_seq_v136 o WHERE o.name = sqlite_sequence.name), 0))
    WHERE name IN ('outreach_leads', 'outreach_messages');
DROP TABLE temp.outreach_seq_v136;

CREATE UNIQUE INDEX IF NOT EXISTS idx_outreach_leads_external
    ON outreach_leads(patient_id, external_id) WHERE external_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_outreach_leads_patient_stage
    ON outreach_leads(patient_id, stage, next_step_date);
CREATE UNIQUE INDEX IF NOT EXISTS idx_outreach_messages_external
    ON outreach_messages(patient_id, external_id) WHERE external_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_outreach_messages_gmail
    ON outreach_messages(patient_id, gmail_message_id) WHERE gmail_message_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_outreach_messages_lead
    ON outreach_messages(patient_id, lead_id, message_date);

COMMIT;

PRAGMA foreign_keys = ON;

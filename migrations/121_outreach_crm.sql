-- #1175 (maintainer request 2026-12-05): Outreach CRM. The institutions and
-- people contacted about phase-3 trials, registered treatment and second
-- opinions, and the full communication history, as the system of record the
-- dashboard artifact and the agent read and write through MCP
-- (oncofiles.tools.outreach). Oncofiles never sends anything: it only records.
--
-- Rules (oncofiles.outreach validates every write):
--   * no clinical values: a lead references the record only by document id /
--     fact code (record_refs_json); no free numeric clinical field exists;
--   * never a birth number, a date of birth or the patient's address; only work
--     contacts (a contact flagged private or on a consumer webmail domain is
--     refused);
--   * a contact without a source URL and a verified date is stored with
--     contact_status 'needs_verification' and never returned as an address;
--   * nothing is deleted (#734): a lead is closed with stage 'closed' and a
--     close_reason; messages and events are append-only.
-- Additive only, no backfill (the one-off import is the user tool outreach_import).
--
-- outreach_leads: one row per institution or person.
--   external_id:     the caller's id (O-xx), UNIQUE per patient when set.
--   lead_type:       trial_site | sponsor | manufacturer | expert | home_centre.
--   stage:           candidate | proposed | sent_waiting | replied | waiting_trigger | closed.
--   waiting_on:      caregiver | agent | response | trigger | nobody.
--   match_score:     0-100; score_* its five components (diagnosis and line 0-30,
--                    molecular 0-25, evidence 0-20, availability 0-15, contact 0-10).
--   channel:         outreach_channel; contact the WORK contact (address, phone, form URL).
--   contact_status:  verified | needs_verification (verified only with a source URL
--                    and a verified date).
--   trigger_type:    study | signal | state; trigger_ref its id (an NCT number, a code).
--   draft_*:         the message draft (subject, text, language); never sent from here.
--   record_refs_json: {"document_ids": [...], "fact_codes": [...]} only.
--   version:         optimistic-locking counter (+1 on every update).
--   updated_by:      keyed caller hash or credential kind, never an e-mail;
--   updated_via:     agent | dashboard | chat | operator (the caller's label).
CREATE TABLE IF NOT EXISTS outreach_leads (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id            TEXT    NOT NULL REFERENCES patients(patient_id),
    external_id           TEXT,
    institution           TEXT,
    person                TEXT,
    person_role           TEXT,
    lead_type             TEXT    NOT NULL CHECK (lead_type IN ('trial_site', 'sponsor', 'manufacturer', 'expert', 'home_centre')),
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
                              'in_person', 'video_call', 'other')),
    contact               TEXT,
    contact_source        TEXT,
    contact_source_url    TEXT,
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

CREATE UNIQUE INDEX IF NOT EXISTS idx_outreach_leads_external
    ON outreach_leads(patient_id, external_id) WHERE external_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_outreach_leads_patient_stage
    ON outreach_leads(patient_id, stage, next_step_date);

-- outreach_messages: the communication history, many per lead, append-only.
--   external_id:      the caller's id (K-xx), UNIQUE per patient when set.
--   direction:        sent | received | internal.
--   message_date:     the message's calendar date.
--   source_account:   which mailbox / account it was found in (a label).
--   thread_id / gmail_message_id: Gmail ids; gmail_message_id UNIQUE per patient
--                     (a second add of the same Gmail message returns the stored row).
CREATE TABLE IF NOT EXISTS outreach_messages (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id       TEXT    NOT NULL REFERENCES patients(patient_id),
    lead_id          INTEGER NOT NULL REFERENCES outreach_leads(id),
    external_id      TEXT,
    message_date     TEXT    NOT NULL,
    direction        TEXT    NOT NULL CHECK (direction IN ('sent', 'received', 'internal')),
    channel          TEXT    CHECK (channel IN ('email', 'phone', 'web_form', 'letter',
                         'in_person', 'video_call', 'other')),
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

CREATE UNIQUE INDEX IF NOT EXISTS idx_outreach_messages_external
    ON outreach_messages(patient_id, external_id) WHERE external_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_outreach_messages_gmail
    ON outreach_messages(patient_id, gmail_message_id) WHERE gmail_message_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_outreach_messages_lead
    ON outreach_messages(patient_id, lead_id, message_date);

-- outreach_events: who changed what and when (append-only audit).
--   action:       lead_created | lead_updated | stage_set | message_added.
--   actor:        agent | dashboard | chat | operator (the caller's label).
--   actor_hash:   keyed caller hash or credential kind, never an e-mail.
--   version:      the lead's version after the change.
--   fields_json:  the NAMES of the changed fields only, never their values.
CREATE TABLE IF NOT EXISTS outreach_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id  TEXT    NOT NULL REFERENCES patients(patient_id),
    lead_id     INTEGER NOT NULL REFERENCES outreach_leads(id),
    message_id  INTEGER REFERENCES outreach_messages(id),
    action      TEXT    NOT NULL CHECK (action IN ('lead_created', 'lead_updated', 'stage_set', 'message_added')),
    actor       TEXT    NOT NULL CHECK (actor IN ('agent', 'dashboard', 'chat', 'operator')),
    actor_hash  TEXT    NOT NULL,
    version     INTEGER,
    fields_json TEXT,
    created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_outreach_events_lead
    ON outreach_events(patient_id, lead_id, id);

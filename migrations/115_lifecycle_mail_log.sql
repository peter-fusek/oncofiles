-- #1136 phase 1: lifecycle e-mails (welcome, first documents ready, processing
-- digest, needs your attention, reconnect Google Drive). One row per patient
-- and kind holds the throttle state, so a deploy or restart never sends a
-- mail twice. Additive only, no backfill, no DML. Rollback: ignore the table.
--
--   kind:             welcome | first_ready | digest | attention | reauth
--                     (vocab domain lifecycle_mail_kind).
--   sent_at:          the last send. Claimed with a conditional UPDATE BEFORE
--                     the send (oncofiles.lifecycle_mail): two runs never both
--                     send, and a send the relay refused puts previous_sent_at
--                     back, so the window of the last real send stays.
--   previous_sent_at: sent_at before the current claim (the release target).
--   failed_at:        the last refused send. No new claim within the retry
--                     window after it.
--   sent_count:       sends the relay accepted.
--   review_count:     attention only: the review count last observed (the
--                     mail goes when it rises).
-- No address, no name, no content: codes, counts and instants only. Nothing is
-- ever deleted (#734). Erased with the patient (data_rights).
CREATE TABLE IF NOT EXISTS lifecycle_mail_log (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id       TEXT    NOT NULL REFERENCES patients(patient_id),
    kind             TEXT    NOT NULL,
    sent_at          TEXT,
    previous_sent_at TEXT,
    failed_at        TEXT,
    sent_count       INTEGER NOT NULL,
    review_count     INTEGER,
    created_at       TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at       TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (patient_id, kind)
);

-- The VERIFIED recipient of a patient's lifecycle e-mails (security review):
-- the keyed hash (secrets_keys.caller_email_hash of the canonical address) of
-- an address that signed in with Google (dashboard session at patient
-- creation or Drive connect) or sent a DKIM-verified welcome@ mail (trial)
-- while being that patient's caregiver. A mail goes only when the first
-- caregiver address canonically hashes to it. Never the address itself.
ALTER TABLE patients ADD COLUMN lifecycle_recipient_hash TEXT;

-- #1173 slice A (first slice of #654 member management, epic #650): people a
-- patient's owner (the caregiver of patients.caregiver_email) invited to
-- READ the patient's records after signing in with their own Google account.
-- Additive only, no backfill, no DML. Rollback: ignore the table (nothing
-- reads it while SHARING_ENABLED is off).
--
--   role:            viewer (read-only). caregiver (full access) is reserved
--                    for the #652/#653 model; the API refuses it today, so
--                    co-caregivers stay in patients.caregiver_email.
--                    (vocab domain patient_member_role)
--   status:          pending | accepted | declined | revoked (vocab domain
--                    patient_member_status). A sign-in never accepts by
--                    itself: the invitee accepts or declines on the
--                    dashboard card (exact canonical address match). "expired" is not stored: a
--                    pending row past expires_at is shown as expired and can
--                    no longer be accepted (a resend renews it).
--   email_hash:      keyed HMAC of the CANONICAL invited address
--                    (email_identity.canonical_email; key from the mandatory
--                    HOLDING_STORE_SECRET, secrets_keys.member_email_hash_key).
--                    The only lookup key: a sign-in or an MCP connector
--                    matches its own canonical address against it.
--   email_enc:       AES-GCM of the invited address (resend, the owner's
--                    list), AAD member|<patient_id>|<row_uuid>. Never logged.
--   invited_by_hash: keyed caller hash of the owner who invited
--                    (secrets_keys.caller_email_hash), never the address.
--   seen_at:         the invited account's first sign-in while the
--                    invitation was pending (it saw the invitation card).
--   declined_at:     the invitee declined (status declined; terminal).
--   last_used_at:    the viewer's last read, written at most once an hour.
--   mail_deferred_at: the invitation mail is still owed (the global
--                    per-address budget was full, or the relay refused it).
--                    The inbound_queue lifespan loop retries it once the
--                    window frees and stops at expires_at; NULL once a mail
--                    went out. Never shown to the inviter: every invitation
--                    answers "queued" (no oracle).
--   mail_lang:       sk | en, the language of the invitation mail (retry).
--   mail_attempts:   sends attempted for the current invitation mail (the
--                    first send and every retry, success or failure). After
--                    three attempts the loop stops and sets mail_failed_at
--                    (server side only; the inviter sees no change and may
--                    Resend, which resets both and goes through the caps).
-- No row is ever deleted (#734): revoke sets revoked_at + status. Erased with
-- the patient (data_rights); exported without the hash / encrypted columns.
CREATE TABLE IF NOT EXISTS patient_members (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id      TEXT    NOT NULL REFERENCES patients(patient_id),
    row_uuid        TEXT    NOT NULL UNIQUE,
    role            TEXT    NOT NULL CHECK (role IN ('viewer', 'caregiver')),
    status          TEXT    NOT NULL
                    CHECK (status IN ('pending', 'accepted', 'declined', 'revoked')),
    email_hash      TEXT    NOT NULL,
    email_enc       BLOB    NOT NULL,
    invited_by_hash TEXT,
    invited_at      TEXT    NOT NULL,
    expires_at      TEXT    NOT NULL,
    accepted_at     TEXT,
    seen_at         TEXT,
    declined_at     TEXT,
    last_used_at    TEXT,
    resent_at       TEXT,
    resend_count    INTEGER NOT NULL,
    mail_deferred_at TEXT,
    mail_attempts   INTEGER NOT NULL,
    mail_failed_at  TEXT,
    mail_lang       TEXT,
    revoked_at      TEXT,
    created_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- At most one live (pending or accepted) row per patient and address.
CREATE UNIQUE INDEX IF NOT EXISTS ux_patient_members_live
    ON patient_members (patient_id, email_hash)
    WHERE status IN ('pending', 'accepted');

CREATE INDEX IF NOT EXISTS ix_patient_members_email_hash
    ON patient_members (email_hash, status);

-- One row per invitation e-mail (first send AND every resend), the throttle
-- behind the 24-hour caps. Refusing caps (generic "daily_limit"), all within
-- the caller's own tenant: per patient, per inviter (invited_by_hash, across
-- that inviter's patients), per (inviter, address) and per (patient,
-- address). A higher GLOBAL per-address cap never refuses: it counts the
-- DISTINCT inviters with a mailed row for the address (one actor's many
-- invitations are one unit, so nobody fills it alone); past it the
-- invitation is created, only its mail is deferred (mailed = 0), so one
-- tenant can neither learn about nor use up another's budget and nobody can
-- mail-bomb an address. A row is reserved by ONE conditional
-- INSERT … SELECT … WHERE (mailed computed in the same statement), so two
-- parallel requests can never both take the last slot. Keyed hashes and
-- instants only; never an address. Never deleted (#734); erased with the
-- patient (data_rights), never exported.
--   kind:   invite | resend | retry (a deferred mail sent by the loop;
--           vocab domain patient_member_mail_kind)
--   mailed: 1 = the mail was allowed by the global per-address cap
--   released_at: a retry slot released because NO mail was attempted
--           (relay not configured, address unreadable): one UPDATE, it
--           no longer counts toward any cap. An attempted send always
--           keeps its slot (it may have been delivered).
CREATE TABLE IF NOT EXISTS patient_member_mails (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id      TEXT    NOT NULL REFERENCES patients(patient_id),
    kind            TEXT    NOT NULL CHECK (kind IN ('invite', 'resend', 'retry')),
    invited_by_hash TEXT    NOT NULL,
    email_hash      TEXT    NOT NULL,
    mailed          INTEGER NOT NULL CHECK (mailed IN (0, 1)),
    reserved_at     TEXT    NOT NULL,
    released_at     TEXT
);

CREATE INDEX IF NOT EXISTS ix_patient_member_mails_patient
    ON patient_member_mails (patient_id, reserved_at);
CREATE INDEX IF NOT EXISTS ix_patient_member_mails_inviter
    ON patient_member_mails (invited_by_hash, reserved_at);
CREATE INDEX IF NOT EXISTS ix_patient_member_mails_email
    ON patient_member_mails (email_hash, reserved_at);

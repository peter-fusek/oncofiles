-- Language preference per user account (maintainer request 2026-12-05).
-- One row per account, keyed by a keyed hash of the CANONICAL e-mail
-- (secrets_keys.account_pref_hash of email_identity.canonical_email); the
-- address itself is never stored. Additive only, no backfill, no DML.
-- Rollback: ignore the table (mails fall back to patients.preferred_lang).
--
--   lang:        sk | en (vocab domain language). Decides the language and
--                the sender of every mail to this account and the dashboard
--                language on return.
--   lang_source: domain | accept_language | explicit (vocab domain
--                lang_source). The first two are the initial guess stored at
--                the first sign-in or patient creation; an explicit choice
--                (the dashboard or site language switch) always overrides.
-- Not patient data (no patient reference); never deleted (#734).
CREATE TABLE IF NOT EXISTS account_preferences (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    account_hash TEXT    NOT NULL UNIQUE,
    lang         TEXT    NOT NULL,
    lang_source  TEXT    NOT NULL,
    created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- Operator re-send of a lifecycle welcome (lifecycle_send resend=true,
-- maintainer decision 2026-12-05): the first send stays in sent_at; every
-- accepted re-send sets resent_at and increments resend_count (NULL = never).
ALTER TABLE lifecycle_mail_log ADD COLUMN resent_at TEXT;
ALTER TABLE lifecycle_mail_log ADD COLUMN resend_count INTEGER;

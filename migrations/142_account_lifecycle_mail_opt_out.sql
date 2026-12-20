-- Opt-out of lifecycle e-mails per account (#1136 phase 2, maintainer request):
-- the dashboard toggle "E-maily o spracovaní dokumentov" / "Document processing
-- e-mails". Additive only, no backfill, no DML (a constant DEFAULT is a schema
-- change only in SQLite). Rollback: ignore the columns (every account mailed as
-- before).
--
--   is_lifecycle_mail_opted_out: 1 = the account turned the welcome,
--     first-ready, digest, attention and next-step mails off; 0 = as before.
--     The reconnect-Google-Drive mail (reauth) is functional and always sent.
--   lifecycle_mail_opt_out_at: when the account last changed the toggle.
ALTER TABLE account_preferences ADD COLUMN is_lifecycle_mail_opted_out INTEGER NOT NULL DEFAULT 0;
ALTER TABLE account_preferences ADD COLUMN lifecycle_mail_opt_out_at TEXT;

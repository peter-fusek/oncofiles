-- #1316 (epic #1315): Gmail as a document source, local only. The caregiver
-- picks ONE Gmail label per patient; only messages carrying it are read, and
-- their attachments go through the #950 screens into the curated inbox
-- (create-only) or the #777 Drive-only path. Additive only, no backfill, no
-- DML. Rollback: ignore the table and the columns (the gmail_import loop then
-- finds no label and reads nothing).
--
-- gmail_import_settings: one row per patient.
--   gmail_label_id:     the chosen Gmail label id (a user label, checked against
--                       users.labels.list when set); NULL = nothing is read.
--                       Its name is never stored (read from Gmail when shown).
--   history_checkpoint: the Gmail historyId the next run reads changes from
--                       (users.history.list); NULL = listing mode (the first
--                       run, or the bounded re-list after the history expired).
--   listing_checkpoint: the historyId taken BEFORE a listing started, so
--                       nothing that arrives during the listing is missed; it
--                       becomes history_checkpoint when the listing is done.
--   relist_after_date:  first day of the bounded re-list after an expired
--                       history (NULL = the GMAIL_IMPORT_DAYS window).
--   initial_done_at:    when the first listing finished.
--   last_run_at / last_ok_at: the last attempt / the last run without an error.
--   messages_imported / files_filed: running totals (counts only).
--   updated_by_hash:    keyed caller hash of who set the label (never an e-mail).
-- A label change resets the four checkpoint columns (a fresh listing of the
-- new label; messages already imported are skipped by their Gmail id).
-- Patient data (erased with the patient), operational; never deleted (#734).
CREATE TABLE IF NOT EXISTS gmail_import_settings (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id         TEXT    NOT NULL UNIQUE REFERENCES patients(patient_id),
    gmail_label_id     TEXT,
    history_checkpoint TEXT,
    listing_checkpoint TEXT,
    relist_after_date  TEXT,
    initial_done_at    TEXT,
    last_run_at        TEXT,
    last_ok_at         TEXT,
    messages_imported  INTEGER NOT NULL DEFAULT 0,
    files_filed        INTEGER NOT NULL DEFAULT 0,
    updated_by_hash    TEXT,
    created_at         TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at         TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- email_entries rows written by the label import keep only ids, the date and
-- counts: the subject, sender address, recipients and body columns stay empty.
--   sender_hash:          keyed hash of the canonical From address
--                         (secrets_keys.gmail_sender_hash); a row written by the
--                         label import always has it.
--   attachment_count:     attachment parts of the message.
--   filed_count:          files filed from it (curated inbox or Drive-only).
--   skipped_json:         {reason code: count} of the parts not filed.
--   filed_drive_ids_json: Drive ids of the files written into the curated inbox
--                         (the curated pipeline keeps the id when it files the
--                         file, so the mirror row is gdrive:<that id>); the
--                         Drive-only document ids go into linked_document_ids.
ALTER TABLE email_entries ADD COLUMN sender_hash TEXT;
ALTER TABLE email_entries ADD COLUMN attachment_count INTEGER;
ALTER TABLE email_entries ADD COLUMN filed_count INTEGER;
ALTER TABLE email_entries ADD COLUMN skipped_json TEXT;
ALTER TABLE email_entries ADD COLUMN filed_drive_ids_json TEXT;

-- #1173 slice B: public read-only links /s/<token> to ONE patient's records.
-- Additive only, no backfill, no DML. Rollback: ignore the table (nothing
-- reads it while PUBLIC_LINKS_ENABLED is off).
--
--   token_hash:      keyed HMAC of the 256-bit token (secrets_keys.
--                    public_link_token_key, from the mandatory
--                    HOLDING_STORE_SECRET). The token itself is never stored
--                    and never logged; it is shown once at creation.
--   label:           the owner's own short label ("onkológ"), at most 40
--                    printable characters, free text by design.
--   created_by_hash: keyed caller hash of the owner (never the address).
--   expires_at:      7 / 30 / 90 days, or NULL = no expiry (only with an
--                    explicit confirmation at creation).
--   revoked_at:      set by a revoke; the link stops at once.
--   last_used_at / view_count: every view of the page.
-- No row is ever deleted (#734). Erased with the patient (data_rights);
-- exported without the hashes.
CREATE TABLE IF NOT EXISTS public_links (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id      TEXT    NOT NULL REFERENCES patients(patient_id),
    token_hash      TEXT    NOT NULL UNIQUE,
    label           TEXT,
    created_by_hash TEXT,
    created_at      TEXT    NOT NULL,
    expires_at      TEXT,
    revoked_at      TEXT,
    last_used_at    TEXT,
    view_count      INTEGER NOT NULL,
    updated_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS ix_public_links_patient ON public_links (patient_id, revoked_at);

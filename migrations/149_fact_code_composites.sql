-- #1582: fact_code_composites, LEARNED composite readings. A composite is one
-- reading said as several numbers joined by a separator (a blood pressure
-- "128/82"): one number per component fact code, in order. There is no seed:
-- a row is written only after the local model proposed the components for a
-- name as said AND the deterministic validation of oncofiles.chat_tidy passed
-- (codes offered and known, one number per component, units and plausible
-- ranges, every number in the person's words). Rules in oncofiles.chat_split.
--
-- Shared vocabulary, never patient data: the folded name only, never a value,
-- a date or the person's words. Additive only. Rollback: ignore the table
-- (with no rows the chat tidy behaves exactly as before).
-- No semicolons inside comments: the best-effort fallback splits on them.
--
--   name_key:        the name as said, folded (lower case, no diacritics,
--                    single spaces). UNIQUE.
--   components_json: JSON array of fact_codes codes, in the order said.
--   separator:       the character joining the numbers.
--   source:          vocab composite_source (llm | user).
--   uses:            validated reuses of the row (a split that passed again).
--   confirmations:   facts from this split a person confirmed (TODO #1582:
--                    not wired yet, stays 0).
--   model:           the model alias that proposed it (source llm).
--
-- Trust: a row is reused WITHOUT the model only when source is user or a
-- person confirmed a fact from it (confirmations of 1 or more). An unconfirmed
-- llm row was proposed during some other save and is never trusted alone.
--
-- chat_statements.split_of: the caller's external_id of the reading a
-- statement was split from (its part ids are "<split_of>:<CODE>"), NULL for
-- every other statement. Retracting that id retracts exactly these parts.
CREATE TABLE IF NOT EXISTS fact_code_composites (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name_key        TEXT    NOT NULL UNIQUE,
    components_json TEXT    NOT NULL,
    separator       TEXT    NOT NULL,
    source          TEXT    NOT NULL CHECK (source IN ('llm', 'user')),
    uses            INTEGER NOT NULL DEFAULT 0,
    confirmations   INTEGER NOT NULL DEFAULT 0,
    model           TEXT,
    first_seen_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    last_used_at    TEXT
);

ALTER TABLE chat_statements ADD COLUMN split_of TEXT;

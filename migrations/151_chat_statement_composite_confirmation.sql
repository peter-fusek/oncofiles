-- #1582 follow-up: which learned composite split a chat statement, and
-- whether a PERSON confirmed the fact derived from it. Feeds
-- fact_code_composites.confirmations, which before this stayed 0.
--
--   composite_key:          the fact_code_composites.name_key that split the
--                           reading this statement is a part of (NULL for
--                           every statement not split by a learned row, and
--                           for a model split that was not learned).
--   composite_components:   the row's components_json at save time, so a
--                           confirmation counts only for the very mapping it
--                           confirmed (an unconfirmed model row may later take
--                           a different proposal).
--   composite_confirmed_at: when a person confirmed the derived fact (the
--                           dashboard channel). NULL again after an unverify
--                           or a dismissal. Never set by an assistant.
--
-- fact_code_composites.confirmations is a cache of the number of active
-- statements with this key and these components and a confirmation (one per
-- statement = one per fact, so a re-confirmation never counts twice). It is
-- recomputed by oncofiles.database._chat_statements on every change.
-- Additive only. Rollback: ignore the columns (confirmations stays as is).
-- No semicolons inside comments: the best-effort fallback splits on them.
ALTER TABLE chat_statements ADD COLUMN composite_key TEXT;
ALTER TABLE chat_statements ADD COLUMN composite_components TEXT;
ALTER TABLE chat_statements ADD COLUMN composite_confirmed_at TEXT;

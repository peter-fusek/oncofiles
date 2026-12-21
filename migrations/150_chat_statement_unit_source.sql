-- #1582 follow-up: chat_statements.unit_source. NULL = the unit as the person
-- said it (every statement before this). "inferred" = no unit was said, the
-- local model named one and oncofiles.chat_tidy.unit_is_clear checked it from
-- vocabulary data (the canonical unit or one it converts from, a plausible
-- value, and no other unit of the code plausible too). Vocab chat_unit_source.
-- Additive only. Rollback: ignore the column.
-- No semicolons inside comments: the best-effort fallback splits on them.
ALTER TABLE chat_statements ADD COLUMN unit_source TEXT;

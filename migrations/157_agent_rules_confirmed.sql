-- A rule an assistant writes through MCP is only proposed until the caregiver
-- confirms it on the dashboard: it is served to other sessions as a rule only
-- with confirmed_at set.
--
--   confirmed_at: when a person confirmed the rule's current text (NULL =
--                 proposed). Cleared when the text, title, section or the
--                 valid-from day changes.
--   confirmed_by: the verified agent of the confirmation (dashboard:<keyed
--                 hash>), never an e-mail; 'migration-157' for the rules that
--                 existed before (imported with the maintainer's approval).
-- Additive only: two nullable columns and one generic update.
ALTER TABLE agent_rules ADD COLUMN confirmed_at TEXT;
ALTER TABLE agent_rules ADD COLUMN confirmed_by TEXT;
UPDATE agent_rules SET confirmed_at = updated_at, confirmed_by = 'migration-157'
 WHERE confirmed_at IS NULL;

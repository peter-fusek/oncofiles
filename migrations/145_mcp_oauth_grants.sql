-- Migration 145: MCP OAuth grants the account owner can see and revoke (#1557).
--
-- A grant is one consented connection of an AI assistant (Claude.ai, ChatGPT,
-- Claude Code) to a signed-in Google account. Its token pair rotates on every
-- refresh, so the rows of one grant share a stable random ``grant_uuid``,
-- carried from the old pair to the new one like ``user_email``.
--
--   grant_uuid:     random UUID of the grant (the dashboard's opaque grant id;
--                   never a token or a digest). NULL on rows written before
--                   this migration: assigned lazily (at the next refresh, or
--                   when the owner lists the grants).
--   granted_at:     when the grant was consented (ISO-8601 UTC). NULL on older
--                   rows: readers fall back to created_at.
--   last_used_at:   the last tool call with the grant's access token, updated
--                   at most hourly (ISO-8601 UTC).
--   revoked_at:     set when the owner revokes the grant ("sign out"), or when
--                   the account's last record is erased. A revoked row never
--                   verifies, never refreshes and is not restored at startup;
--                   it is MARKED, not deleted (the existing expiry cleanup of
--                   oauth_cleanup_sql removes it after its expiry + grace).
--   notice_sent_at: when the new-grant notice e-mail went out (once per grant,
--                   OAUTH_GRANT_NOTICE_ENABLED, default off).
--
-- DDL only, no backfill, no DML. Rollback: ignore the columns.
ALTER TABLE mcp_oauth_tokens ADD COLUMN grant_uuid TEXT;
ALTER TABLE mcp_oauth_tokens ADD COLUMN granted_at TEXT;
ALTER TABLE mcp_oauth_tokens ADD COLUMN last_used_at TEXT;
ALTER TABLE mcp_oauth_tokens ADD COLUMN revoked_at TEXT;
ALTER TABLE mcp_oauth_tokens ADD COLUMN notice_sent_at TEXT;
CREATE INDEX IF NOT EXISTS idx_mcp_oauth_tokens_grant ON mcp_oauth_tokens(grant_uuid);

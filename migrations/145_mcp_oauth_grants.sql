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

-- Revocation tombstones (#1557, security review): the durable record that a
-- grant, or every grant of an account made before an instant, was revoked.
-- Independent of the token rows, so a revoke that lands while a refresh
-- rotates the pair (old rows gone, new rows not yet written) still wins:
-- every token verification and every refresh checks this table. Credential
-- state, never deleted.
--   grant_uuid:   one revoked grant (mcp_oauth_tokens.grant_uuid), or NULL
--   account_hash: keyed hash of the canonical account address ("sign out all
--                 assistants", erasure of the account's last record), or NULL
--   revoked_at:   the instant; for an account marker every grant of that
--                 account granted at or before it is refused
CREATE TABLE IF NOT EXISTS mcp_oauth_revocations (
    id INTEGER PRIMARY KEY,
    grant_uuid TEXT,
    account_hash TEXT,
    revoked_at TEXT NOT NULL,
    CHECK ((grant_uuid IS NULL) <> (account_hash IS NULL))
);
CREATE INDEX IF NOT EXISTS idx_mcp_oauth_revocations_grant
    ON mcp_oauth_revocations(grant_uuid);
CREATE INDEX IF NOT EXISTS idx_mcp_oauth_revocations_account
    ON mcp_oauth_revocations(account_hash);

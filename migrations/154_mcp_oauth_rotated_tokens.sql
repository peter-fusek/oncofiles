-- Migration 154: refresh tokens that were already exchanged (#1618).
--
-- A refresh token works once: each refresh replaces the pair and deletes the
-- old rows. Seen again later, an exchanged token means that two parties hold
-- the same connection (a stolen copy). To recognise it the server keeps the
-- digest of an exchanged token here, apart from the live tokens, so it can
-- never be restored or accepted as one.
--
--   refresh_digest: SHA-256 digest of the exchanged token, never the token
--   grant_uuid:     the grant (mcp_oauth_tokens.grant_uuid)
--   rotated_at:     when it was exchanged (ISO-8601 UTC); rows are removed by
--                   the daily oauth_token_cleanup (oauth_cleanup_sql) once no
--                   token of that age could still be valid
--
-- DDL only, no backfill. Rollback: ignore the table.
CREATE TABLE IF NOT EXISTS mcp_oauth_rotated_tokens (
    id INTEGER PRIMARY KEY,
    refresh_digest TEXT NOT NULL UNIQUE,
    grant_uuid TEXT NOT NULL,
    rotated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mcp_oauth_rotated_tokens_rotated_at
    ON mcp_oauth_rotated_tokens(rotated_at);

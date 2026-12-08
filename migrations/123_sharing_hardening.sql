-- #1217 / #1219: sharing hardening on top of migration 120 (#1173 slice A).
-- Additive only, no backfill, no DML. Rollback: ignore the columns (an
-- accepted row without google_sub_hash grants nothing, so the old code path
-- simply stops granting until the invitee accepts again).
--
-- patient_members:
--   is_ai_connector_allowed: 0 | 1 (#1217). The owner allows the viewer to
--                    connect their OWN AI assistant (Claude, ChatGPT) over MCP.
--                    0 (default) = the grant is dashboard-only: the MCP auth
--                    path (verify_token) never resolves this patient for the
--                    viewer. Set when inviting, toggled later by the owner.
--   google_sub_hash: keyed hash of the Google ID token ``sub`` that accepted
--                    the invitation (#1219; secrets_keys.member_google_sub_key,
--                    own purpose string, from HOLDING_STORE_SECRET). Every
--                    later use of the grant must present the same sub (in the
--                    dashboard session, or bound to the MCP token at consent);
--                    a recycled address with another Google account gets
--                    nothing. NULL = not accepted (or accepted before this
--                    migration): no access.
--   access_expires_at: end of the accepted access (#1219), 12 months from
--                    acceptance; the owner may renew. Past it = no access.
--                    (expires_at of migration 120 stays the INVITATION's
--                    acceptance deadline.)
ALTER TABLE patient_members ADD COLUMN is_ai_connector_allowed INTEGER NOT NULL DEFAULT 0
    CHECK (is_ai_connector_allowed IN (0, 1));
ALTER TABLE patient_members ADD COLUMN google_sub_hash TEXT;
ALTER TABLE patient_members ADD COLUMN access_expires_at TEXT;

-- mcp_oauth_tokens: the keyed Google-sub hash of the dashboard session that
-- consented at /authorize (#1219), carried across refreshes like user_email.
-- Only the viewer grant reads it; NULL = no viewer grant over MCP.
ALTER TABLE mcp_oauth_tokens ADD COLUMN user_sub_hash TEXT;

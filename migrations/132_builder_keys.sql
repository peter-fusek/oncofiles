-- Migration 132: builder keys ofk_live_ / ofk_test_ (#1386 stage 1). Additive
-- only: new nullable columns on patient_tokens and activity_log, no backfill,
-- no DML. Rollback: ignore the columns (nothing reads them unless
-- BUILDER_KEYS_ENABLED is true and a caregiver created a key).
--
-- patient_tokens keeps both families. A legacy onco_ token row has every new
-- column NULL (token_hash = unkeyed SHA-256, as before). A builder key row:
--   key_id:          public id of the key, also inside the key itself
--                    (ofk_live_<key_id>_...), so logs and the panel name a key
--                    without its secret. UNIQUE among builder keys.
--   key_kind:        live or test (vocab builder_key_kind). The house only
--                    accepts live keys.
--   scope:           read = the read-only viewer tool set (vocab
--                    builder_key_scope).
--   expires_at:      at most 90 days after creation.
--   last_used_at:    written at most once an hour.
--   revoked_at:      soft revoke (is_active is set to 0 as well).
--   created_by_hash: keyed caller hash of the caregiver who created the key
--                    (canonical address, never the address itself). A key
--                    stops working when that person is no longer a caregiver.
--   token_hash of a builder key is a keyed HMAC (secrets_keys
--   builder_key_hash_key), never the key.
-- activity_log.key_id: the key id of a call made with a builder key (never the
-- secret). No row is ever deleted (#734).
-- No semicolons inside comments: the best-effort fallback splits on them.
ALTER TABLE patient_tokens ADD COLUMN key_id TEXT;
ALTER TABLE patient_tokens ADD COLUMN key_kind TEXT;
ALTER TABLE patient_tokens ADD COLUMN scope TEXT;
ALTER TABLE patient_tokens ADD COLUMN expires_at TEXT;
ALTER TABLE patient_tokens ADD COLUMN last_used_at TEXT;
ALTER TABLE patient_tokens ADD COLUMN revoked_at TEXT;
ALTER TABLE patient_tokens ADD COLUMN created_by_hash TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS idx_patient_tokens_key_id
    ON patient_tokens(key_id) WHERE key_id IS NOT NULL;
ALTER TABLE activity_log ADD COLUMN key_id TEXT;

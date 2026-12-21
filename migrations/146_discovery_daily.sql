-- #1556: AI-channel funnel counters per UTC day, signal and class code.
-- Counts only, never an id, slug, address, User-Agent string or free text.
-- Filled in memory by oncofiles.ai_channels (anonymous tools/list hits by
-- User-Agent class, OAuth client registrations and refusals, consent page
-- shown / accepted, grants issued, by client kind) and flushed in batches
-- (upsert). Kept 13 months (the #709 adoption retention loop,
-- ADOPTION_RETENTION_MODE). Not patient data. Additive only, no DML.
-- Rollback: ignore the table.
--
--   signal:     vocab domain discovery_signal (ai_channels.SIGNALS).
--   class_code: vocab domain discovery_class (ai_channels.CLASSES): a
--               User-Agent class or an OAuth client kind.
CREATE TABLE IF NOT EXISTS discovery_daily (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    usage_date  TEXT    NOT NULL,
    signal      TEXT    NOT NULL,
    class_code  TEXT    NOT NULL,
    event_count INTEGER NOT NULL,
    created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (usage_date, signal, class_code)
);

CREATE INDEX IF NOT EXISTS idx_discovery_daily_date ON discovery_daily(usage_date);

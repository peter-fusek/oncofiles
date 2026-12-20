-- Opt-in tips series per account (#1136 phase 2 part 2, maintainer approval
-- 2026-12-20): five short tips, at most one a week, only for an account that
-- ticks "Posielať mi tipy" in the dashboard. Additive only, no backfill, no
-- DML (a constant DEFAULT is a schema change only in SQLite). Default 0 =
-- no tips (opt-in). Rollback: ignore the columns.
ALTER TABLE account_preferences ADD COLUMN is_tips_opted_in INTEGER NOT NULL DEFAULT 0;
ALTER TABLE account_preferences ADD COLUMN tips_opt_in_at TEXT;

-- #1496 (maintainer request 2026-12-17): the care workspace, area one: the
-- agent rules of a patient (how an assistant should work with this patient's
-- record), moved from a dashboard artifact into Oncofiles with the outreach
-- mechanics (#1175). Rules: oncofiles.care_workspace; tools:
-- oncofiles.tools.care_workspace.
--
--   * patient scoped; an id of another patient is simply not found;
--   * external_id: the caller's id, [a-z0-9._-]{1,64}, UNIQUE per patient;
--   * version: optimistic-locking counter (+1 on every update);
--   * nothing is deleted (#734): a rule is archived with archive_reason;
--   * every write leaves one care_events row (area, action, actor label, the
--     verified agent, the item's version, the NAMES of the changed fields).
-- Additive only, no backfill (the one-off import is agent_rules_import).
--
-- agent_rules:
--   section:          a short heading the rule belongs to.
--   sort_order:       the rule's order inside its section.
--   title / rule_text: the rule as written by the caregiver or the agent.
--   valid_from_date:  the day the rule applies from (optional).
--   status:           active | archived (vocab care_item_status).
--   updated_by:       the verified agent (fact_review._review_agent), never an e-mail;
--   updated_via:      agent | dashboard | chat (the caller's label, vocab care_actor).
CREATE TABLE IF NOT EXISTS agent_rules (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id      TEXT    NOT NULL REFERENCES patients(patient_id),
    external_id     TEXT    NOT NULL,
    section         TEXT,
    sort_order      INTEGER,
    title           TEXT,
    rule_text       TEXT    NOT NULL,
    valid_from_date TEXT,
    status          TEXT    NOT NULL CHECK (status IN ('active', 'archived')),
    archive_reason  TEXT,
    version         INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_by      TEXT    NOT NULL,
    updated_via     TEXT    NOT NULL CHECK (updated_via IN ('agent', 'dashboard', 'chat'))
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_rules_external
    ON agent_rules(patient_id, external_id);
CREATE INDEX IF NOT EXISTS idx_agent_rules_order
    ON agent_rules(patient_id, status, section, sort_order);

-- care_events: who changed which care workspace item and when (append-only).
--   area:        the item's table (vocab care_area: agent_rules for now; the
--                later areas of #1496 add theirs, validated in Python).
--   item_id:     the item's id in that table.
--   action:      created | updated | archived (vocab care_event_action).
--   actor:       agent | dashboard | chat (the caller's label).
--   actor_hash:  the verified agent, never an e-mail.
--   version:     the item's version after the change.
--   fields_json: the NAMES of the changed fields only, never their values.
CREATE TABLE IF NOT EXISTS care_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id  TEXT    NOT NULL REFERENCES patients(patient_id),
    area        TEXT    NOT NULL,
    item_id     INTEGER NOT NULL,
    action      TEXT    NOT NULL CHECK (action IN ('created', 'updated', 'archived')),
    actor       TEXT    NOT NULL CHECK (actor IN ('agent', 'dashboard', 'chat')),
    actor_hash  TEXT    NOT NULL,
    version     INTEGER,
    fields_json TEXT,
    created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_care_events_item
    ON care_events(patient_id, area, item_id, id);

# Store map (#1052)

Where each kind of data is **authoritative**, what it is rebuilt from, how long
it is kept and what an export (#856) or an erasure does with it. The rule of
the curated design: **the patient's Google Drive is the record**; the database
is a read model of it plus the few things that exist nowhere else.

The table-level half is machine-checked: `src/oncofiles/store_map.py` classifies
every DB table as `authoritative_db`, `read_model` or `operational`, and
`tests/test_1052_store_map.py` fails on an unclassified table (a new table is
classified in the same PR, here and in `data_rights.REGISTRY` /
`NOT_PATIENT_DATA`). Export and erasure per table: `src/oncofiles/data_rights.py`
is the one source, not repeated here.

## Drive (authoritative; the patient's own account)

| Data | Notes | Retention | Export / erasure |
|---|---|---|---|
| Original files | Curated tree; never deleted, trashed or overwritten by us (originals invariant) | The patient's | Not copied into the export (README says so); erasure never touches Drive |
| Sidecars (`<name>.md`) | Text + front matter; the source of `document_pages`, facts and metadata | The patient's | As above |
| README contract + vocabulary | §2 folder set, §3 vocabularies incl. the auto-vocabulary block (#854); parsed from Drive on every run, not stored in the DB | The patient's | As above |
| Month-precision dates | Day-zero filename token + sidecar `doc_date` / `doc_date_precision` (#919); DB copy: `documents.document_date` NULL + `structured_metadata` `doc_month` | The patient's | As above |
| Review overrides | Sidecar `review_override` (#900, #919 confirm); DB copy: `curated.review_override` boolean | The patient's | As above |
| Run journals, logs, re-OCR backups / candidates | `_healthcheck.tmp`, `_actions.jsonl`, `_changelog.md`, logs folder | The patient's; never deleted by us | As above |

## Database (`DATABASE_PATH`, one SQLite file on the volume)

- **`read_model`** (rebuilt): `documents` curated rows (`gdrive:`) and
  `document_pages` (curated indexer, #603); facts in `clinical_records`, the
  hard-data tables (`conditions`, `procedures`, `treatment_*`, `medication_events`,
  …) and `encounters` / `practitioners` / `organizations` (re-derived by the
  rule parsers or the local extraction jobs from the sidecar text);
  `email_entries` (Gmail: since #1316 only messages of the ONE label the caregiver
  chose, as ids, date, a keyed sender hash, counts and filed ids) / `calendar_entries`
  (Calendar, legacy); `encounters` rows with `source = 'calendar'` (copied from the
  caregiver's chosen Google calendars by the `calendar_import` loop, #1317; a
  cancelled event is marked, never deleted); `fact_codes` and `exercise_codes`
  (migrations); the FTS tables (triggers).
- **Verification and corrections of facts** (`clinical_records.verification`,
  `clinical_record_audit`, `fact_rereads`): for curated facts they are
  **journaled into the Drive sidecar** (front-matter key `fact_review`,
  #1052 option A, maintainer decision 2026-11-28) through `drive_ops`, queued in
  `fact_review_outbox` while the patient is busy or Drive is unavailable, and a
  re-index restores them (a verification only while the value is unchanged).
  Legacy (non-curated) rows stay DB-only and count as authoritative here.
- **Device-measured facts** (#1304, `clinical_records` rows with
  `extracted_by = device:<source>`, verification `device`): written only by
  `device_store`; there is no Drive copy, so they are authoritative in the DB
  (a connector re-delivers them idempotently: same measurement = no-op, a
  changed day aggregate = a new version, the old row soft-deleted with an
  audit row). Exported and erased with the patient through `clinical_records`.
  The `devices` row they name is shared reference data (a device model, never
  a serial number).
- **Administrative events** (#1674): `admin_events` is authoritative (sick
  leave, benefit decisions and similar, as the person asked an assistant to
  save them; text AES-GCM sealed, withdrawn = status). Since when and until
  when something holds is derived at read time (`admin_events.periods`).
  Exported (text decrypted) and erased with the patient. Events the local model
  reads from documents wait in `admin_event_suggestions` (one row per event with
  all its documents) and are no part of the record: only a person's confirmation
  on the dashboard card writes one into `admin_events`.
- **Health facts saved from AI chats** (#1558, epic #1552): `chat_statements`
  is authoritative (what the person asked an assistant to save, tidied; every
  free-text field AES-GCM sealed; idempotent per grant + external id; retract
  = status, nothing deleted). Coded lab / vital / biomarker statements are
  derived into `clinical_records` (`source = chat-statement`, `extracted_by =
  assistant:<client kind>`, unverified `said_in_chat` until a person confirms
  on the statement) and `chat_store.rebuild` re-derives them at any time; a
  printed value of the same code on a day of its span always wins. Exported
  (text decrypted, hashes never) and erased with the patient.
- **`authoritative_db`** (nothing else holds it): `patients`, `patient_context`,
  `patient_consents`, `curated_settings`, `calendar_sources` (the calendars the
  caregiver chose per patient and their Calendar API sync tokens, #1317; a
  deselection keeps the row), `clinical_record_audit`,
  `clinical_record_notes`, `lesion_link_reviews` (a person's confirm /
  reject of a lesion link across imaging examinations, #1102; when the later
  lesion's document is curated the decision is also journaled into its sidecar,
  front-matter key `lesion_link_review`, through `fact_review_outbox`, and a
  re-index / clinical extraction restores it, #1108), `outreach_leads`,
  `outreach_messages`, `outreach_events` (the outreach CRM written through MCP,
  #1175; Oncofiles is its system of record, nothing is deleted),
  `agent_rules`, `doctor_questions`, `care_options`, `care_runs`, `care_events`
  (the care workspace, #1496: the agent rules a caregiver writes for this
  patient's assistant, the caregiver's questions for the doctor with their
  answers, the care options considered with the searches that found them, the
  signals noted with the sources watched for them (`care_signals`,
  `care_sources`), and the change
  history of every care workspace item, written through MCP; archived, never
  deleted; the questions' text is never a fact source),
  `artifacts`, `artifact_versions` (the artifact registry, #1408: builders'
  artifacts per patient written through MCP, versions append-only, source
  text AES-GCM sealed, archive = status; nothing is deleted),
  `genetic_test_snapshots`, `genetic_predispositions`,
  `genetic_predisposition_history` (direct-to-consumer genetics, #1455 / #1456,
  personal use only: each imported capture AES-GCM sealed whole, rsIDs and
  genotypes only inside it, never read by a model; results as printed, one
  live row per provider code; history append-only; nothing is deleted),
  `exercise_prescriptions`, `exercise_sources` (rehab exercise programs as
  the therapist said them, a person's verification / corrections and the
  linked demo videos with their time range, #1353; soft delete only; the
  shared `exercise_codes` vocabulary is listed with the read models above),
  `clinical_analyses`, `treatment_events`,
  `document_references`, `research_entries`, `agent_state`,
  `conversation_entries` (diary, local only, never Drive), `chat_messages`
  (AES-GCM; 90 days → trash → purged 30 days later, loop ships off, #1022),
  `chat_turn_traces` (AES-GCM debugging trace per chat answer, caregiver
  only, deleted after 7 days by the same loop, `CHAT_TRACE_MODE` default off,
  #1049),
  `signal_bindings` / `signal_link_codes` (#1032; nothing deleted, revoke =
  inactive), `inbound_addresses`, `inbound_quarantine` (#950, row kept as
  `purged`), `trial_accounts`, `patient_members` (#1173 read-only
  invitations; address as keyed hash + AES-GCM, accepting Google account as
  a keyed `sub` hash, per-invite AI-connector flag and access end #1217 /
  #1219; nothing deleted, revoke = status), `public_links` (#1173 public
  read-only links; the token only as a keyed hash, nothing deleted, revoke =
  `revoked_at`), `device_ingest_tokens` (#1305 Apple Health push token;
  only a keyed hash, nothing deleted, revoke = `revoked_at`),
  `device_source_settings` (#1305 source switch, metric selection, last
  import counts; disconnect = `enabled = 0`, measurements kept),
  `withings_connections` (#1306 Withings grant, personal use only: tokens
  AES-GCM sealed, pull checkpoints; disconnect = status + sealed tokens
  cleared, row and measurements kept), and the
  credentials `oauth_tokens`,
  `patient_tokens`, `mcp_oauth_clients`, `mcp_oauth_tokens`, `mcp_oauth_revocations`, plus
  `newsletter_subscribers`.
- **`operational`**: `inbound_jobs` (durable mail queue #952; no row deleted
  yet, a lifecycle entry is a maintainer TODO), `inbound_claimed_jobs`,
  `fact_review_outbox` (fact_review journal writes waiting for Drive, #1052),
  `auto_extract_state` (which documents the automatic post-filing extraction
  handled, #1137; never deleted),
  `gmail_import_settings` (the chosen Gmail label id, never its name, and the
  history / listing checkpoints of the #1316 label import; never deleted),
  `inbound_quarantine_tokens`, `patient_member_mails` (#1173 invitation
  e-mail throttle: keyed hashes and instants, never deleted),
  `lifecycle_mail_log` (lifecycle e-mail throttle
  state per patient and kind, #1136), `curated_runs`, `sync_history`,
  `onboarding_events`, `activity_log` (raw rows 180 days, #709 retention job), `usage_daily`
  (daily usage counters per patient and signal, 13 months, #709), `llm_usage_daily` /
  `llm_usage_system_daily` (local-model calls and tokens per day, model, caller and patient /
  of no patient, 13 months, #1423), `discovery_daily` (AI-channel funnel counts per day,
  signal and class code, no patient, 13 months, #1556), `prompt_log` (90 days),
  `dashboard_access_log` (90 days, #868), `patient_selection`,
  `session_revocations`, `signal_sender_limits`, `schema_migrations`,
  `ocr_cache_entries` (#1137: encrypted OCR readings kept from the curated
  preview to the real run, keyed by patient + source sha256 + OCR key; deleted
  once a successful real run consumed them, else after three days; erased with
  the patient, never exported).

Export / erasure: every patient table is in `data_rights.REGISTRY` (erased in
one transaction; exported where `export` is set, secrets never).

## Local encrypted files (`DATA_DIR`)

| Store | Authoritative for | Retention | Export / erasure |
|---|---|---|---|
| Holding store `holding/<uuid>.bin` (#950) | A trial's documents before Drive is connected; after the verified move the Drive copy is read | Nothing deleted yet (removal after the move / end of trial is a maintainer TODO) | Exported (held originals exist nowhere else); erased after the DB commit |
| Quarantine `quarantine/<item>/<n>.bin` (#950) | Attachments of other senders until approved (approval copies them through the phase-one path) | Rejected / expired: 30-day trash, then files purged; approved copies only with `QUARANTINE_PURGE_APPROVED` | Not exported; erased with the patient |
| Pre-store copies `pre-store/*.db` | Safety copy of the whole DB before a writing job | Newest 5 in total; erase copies 30 days | Erased data stays until rotated |

## Memory (gone on restart)

Curated probe counters and the inbox snapshot (#665, #921), unmatched-mail
lists and alert counters (#950), job registries and patient locks, the delivery
ledger cache. Nothing here is a record; it is rebuilt by the next probe / run.

## Logs and backups

- App log `APP_LOG_DIR` (#706): daily rotation, 7 days, ids / counts / codes only.
- Backups: infra, private RUNBOOK (daily, encrypted). Erased data can remain in
  them for up to 6 months, as `/privacy` states.

## Delivery ledger (operator `/readiness.delivery_ledger`)

Per patient id prefix: `received` (inbound jobs pending / processing),
`stored_locally` (holding not moved, of which awaiting the move; quarantine
pending), `drive_inbox` (probe `pending_inbox_count`, review-held, oldest age),
`failed` (inbound failed in 7 days, holding `move_error`), plus `alerts` past
`LEDGER_ALERT_RECEIVED_S` (2 h), `LEDGER_ALERT_HOLDING_S` (24 h),
`LEDGER_ALERT_INBOX_S` (24 h). "Filed but not indexed" is not reported (no cheap
signal). Code: `src/oncofiles/delivery_ledger.py`. Never on `/health`.

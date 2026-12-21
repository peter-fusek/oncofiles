# Oncofiles for AI builders: backend system of record for artifacts

Status: plan of 2026-12-13, decided by the maintainer's lead session after a four-role panel (product, UX, DevOps/security,
architecture; two rounds). Follows the same approach as the sister product DingoDot (MCP-first, contract first, demo cell).
Epic: see the issue linked from the PR that added this file.

## 1. What and for whom

A *builder* is a person who builds their own tool with AI: a Claude artifact that calls the Oncofiles connector live, a
small app, a Claude Code script. Oncofiles is that tool's backend **system of record**: it reads facts with their source
(document, page, evidence, stable fact id, verification state) and, later, stores what the tool records. The tool itself
holds no health data.

The first builders are the maintainer and his family: their Claude artifacts already read Oncofiles live
(`dashboard_feed`, #726). Phase 1 builders are signed-in people building over patients they are a caregiver of.
Building apps over **other people's** records is not offered (controller / medical-device questions, lawyer first).

Not offered: interpretation (Oncofiles stays facts-only, #1249), a REST API or SDK (the contract is MCP), prices on the
web (free within the existing AI-cost budget until a paid builder tier is decided), public promotion before the Google
OAuth verification (#413): the builder docs are listed in `llms.txt`, not linked from the landing navigation.

## 2. Tenancy model

- **The tenant stays the patient.** No account or workspace table now; a "family" is the set of patients a signed-in
  person is caregiver of (`_resolve_patient_id`). An account layer comes only with per-person billing or keys that span
  patients.
- **Patient kind** (new column `patients.kind`): `real` | `demo` | `sandbox`. Trial stays in `trial_accounts` (a trial
  patient is `real`). `sandbox` (a builder's own invented patient with writes) is built only on real demand, then in the
  main DB with code-level bans (no Drive, mail, model).
- **Cell** (new column `patients.cell`): `prod` | `play`. `play` is the only real boundary: its own process (container),
  its own read-only SQLite file, no secrets, no route or credentials to the production store, anonymous and read-only.
  One routing check (`cells.py`) answers `CELL_MISMATCH`.

## 3. Contract (stage 0, before any new surface)

- **Error envelope**, the same shape as DingoDot: a tool error has `isError: true`, and both the text and
  `structuredContent` carry `{"error": {"code", "message", "retryable", "hint", "docs_url", "correlation_id"}}`.
  Codes are a closed UPPER_SNAKE list in `mcp_errors.py`; message and hint are fixed per code (never exception text,
  paths or SQL); the correlation id is also the `x-request-id` response header and is on the log line. The limiter's
  429 on `/mcp` joins the envelope. The 401 keeps FastMCP's OAuth body (clients refresh on it); hidden routes,
  capability links and the `/health` contract stay byte-identical. One switch in stage 0 for all of `/mcp`, with the
  in-process chat adapted in the same PR; existing `{"error": "<code>"}` returns move into the envelope with the old
  code kept as `reason`.
- **What an agent may never complete** (`HUMAN_ONLY`, published and enforced): creating or revoking keys, invitations
  and public links; connecting or disconnecting Drive; erasure; confirming an agent-written record; changing a
  patient's cell. With a builder key, and later for every artifact, `verify_fact`, `unverify_fact`, `correct_fact` and
  `confirm_lesion_link` answer `HUMAN_APPROVAL_REQUIRED` with a dashboard link. Until then they stay callable from chat,
  recorded truthfully as "via assistant", never as "by a person".
- **Generated tool reference**: from the live user surface (`tool_surface`, titles, hints, schemas) plus who may call
  each tool (caregiver, viewer, key scope, demo), with a CI drift check; every hand-written tool count is generated or
  checked too.
- **Docs**: `oncofiles.com/docs/builders` with its Zdravomat twin through `site_lang.PAGES`, a `.md` copy, a date on
  each page, only what is live. Examples repo `peter-fusek/oncofiles-examples` with invented data only.
  Registry name stays `io.github.peter-fusek/oncofiles`.

## 4. Fixes found by the panel (stage 0, independent of the rest)

1. A record an assistant adds with `add_clinical_record` / `add_treatment_event` is stored with the column default
   `verification = 'machine'` (migration 072), i.e. labelled like a fact checked against its document. It must be
   `unverified` with an actor label (assistant / person, which client).
2. `verify_fact` / `correct_fact` called through MCP are audited as a person's check; record the channel.
3. `app_log.RedactFilter` masks `onco_` tokens but not the `ah_` Apple Health ingest tokens.
4. The Connect AI modal shows a one-time code the page has already redeemed, and hardcodes `oncofiles.com/mcp` on the
   Slovak site (should be `zdravomat.sk/mcp`, #1310).
5. A caregiver cannot revoke an `onco_` token in the dashboard (the docs say "ask the maintainer").

## 5. Stages

**Stage 0 (no new infra):** the fixes of section 4; the error envelope; `HUMAN_ONLY`; the generated reference and the
builder docs; a deterministic `demo_seed` (the play DB written in CI by the real DB writers from the `demo_dashboard`
constants, so `/demo` and the demo MCP show one invented patient with stable fact ids; identical dump on two builds;
passes the synthetic-fixture test). Running the family's existing artifact as a read-only viewer and recording what the
server sees is the first acceptance check.

**Stage 1:**
- **Play cell / demo MCP** at `demo.oncofiles.com/mcp` (**live**, checked 2026-12-21; described for builders and
  agents in the builder docs and `llms.txt`, #1588): a second container of the same image (run by the infra
  session, which owns containers, networks and the RUNBOOK; see `docs/ops/play_cell.md`): boot guard that refuses to
  start with any production secret, read-only DB built from code at start, fixed-patient scope, anonymous
  `initialize` allowed there only, its own rate limits, no outbound network, an external scheduled probe. Write tools
  stay listed and answer `demo_read_only`, so an artifact built on the demo moves to real data unchanged (only URL
  and auth change).
- **Builder keys** (built behind `BUILDER_KEYS_ENABLED`, migration 132, `builder_keys.py`): a new family `ofk_live_` / `ofk_test_` with a checksum (stored in the `patient_tokens` table,
  keyed HMAC at rest, key id, scope, expiry at most 90 days, `last_used_at`, soft revoke, creator hash), scope `read` =
  the viewer tool set (later `propose`; no key ever approves), one rate bucket per key, key id in `activity_log`. Minted
  only in the dashboard, shown once. `onco_*` tokens are frozen as legacy: listed with Revoke, none minted.
- **Dashboard "Apps and keys" panel**: connectors with Disconnect, keys created like read-only links, older tokens with
  Revoke, and a per-connection **read-only switch** the caregiver sets for an OAuth connection (e.g. a family member's
  artifact).
- **Artifact registry** (`artifacts` + append-only `artifact_versions`): title, URL, client or key, fact ids shown
  (stable `fhir_id`), versions, soft delete; source encrypted at rest. The artifact id an artifact sends is attribution
  and a kill switch, never access control: access always comes from the token or the OAuth grant.

**Stage 2 (after the registry, with the maintainer's privacy-text approval):** agent- or person-authored records, one
typed table per kind on shared plumbing (outreach #1175 is the template), state `review_state`, unverified until the
caregiver confirms in the dashboard ("Waiting for your confirmation" card, confirm-all per app behind two-click arming);
a lock test that no extractor or indexer reads them; person-entered measurements later in `clinical_records` as
`patient_reported`. The first kind is chosen by a real family artifact (exercise adherence is the candidate, #1353).

## 6. Every new table

Lands in `data_rights.REGISTRY` and `store_map.TABLES` in the same PR and follows `data_model_conventions.md`.
Drive stays authoritative for originals, sidecars and curated fact reviews; the DB is authoritative for keys, artifacts
and authored records; the play DB is rebuilt from code.

## 7. Risks

- The single DB connection under artifacts that call `dashboard_feed` on every open: measure p95 before promoting.
- Prompt injection through authored text: authored records never reach a model as facts; only stage 2, behind the lock.
- The new error envelope changes what an artifact sees on an error: today only the family's artifacts exist, so now is
  the cheap moment; update them in the same week.
- FastMCP 4's structured-content API must be checked before the envelope work starts.

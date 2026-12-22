# Play cell: anonymous read-only demo MCP

Status: **live** at `https://demo.oncofiles.com/mcp` (checked 2026-12-21: `/health` answers `cell: play`, an
anonymous `initialize` and `tools/list` answer, reads return the one invented patient, tools that write are
refused with a read-only error). Part of epic #1386, stage 1. This file began as the proposal for the infra session, which owns
containers, networks, DNS and the RUNBOOK; it stays the in-repo description of what the demo must be, and host
details stay in the RUNBOOK. The in-repo part (`src/oncofiles/cells.py`, `src/oncofiles/play_server.py`) is OFF
unless a process is started with `ONCOFILES_CELL=play`; production is unchanged.

Where people and agents find it (#1588): the builder docs (`/docs/builders`, section "Try it without signing in",
with a tested curl example), `/llms.txt` and `/llms-sk.txt`, and the README.

## What runs

- Its **own Coolify application** (one container, its own `.env` and deploy token; never a service of the
  production app, whose `.env` every container would share) running the **same image** as production (same GHCR
  tag). Start command (the DB is built at every start, infra review of #1411):
  `python -m oncofiles.demo_seed --db /run/play/play.db --replace && exec oncofiles-play`
  with `/run/play` on a tmpfs. `--replace` builds `play.db.building` and moves it atomically onto the target.
- Host `demo.oncofiles.com`, path `/mcp` (streamable HTTP) and `/health`. Every other path answers 404.
  Its own host on purpose: on `oncofiles.com` it would receive the dashboard session cookie and sit under the
  production OAuth discovery, and production must keep answering 401 to an anonymous `initialize`.
- Not listed in the MCP registry or a connector directory; named in the builder docs, both `llms` files and the
  README only (as text: the host is never a resource a page loads, so no CSP names it).

## Environment (only these)

| Variable | Value |
| --- | --- |
| `ONCOFILES_CELL` | `play` |
| `PLAY_DB_PATH` | path of the demo DB inside the container |
| `ONCOFILES_DATA_DIR` | a writable tmpfs path (the config module creates the directory at import) |
| `ONCOFILES_GIT_SHA` | build commit (shown on `/health`) |
| `MCP_PORT` / `MCP_HOST` | as for production |
| `TRUSTED_PROXIES` | the proxy's network in CIDR form (no host names: no DNS lookups needed) |
| `PLAY_RATE_LIMIT_*` | optional overrides of the demo's anonymous `mcp` buckets |
| `ARTIFACT_REGISTRY_ENABLED` | `true` while production has it on, so the demo lists the same tools (#1588) |

The process **refuses to start** (exit code 2, variable names only) when any production secret or setting is
present: `MCP_BEARER_TOKEN`, `HOLDING_STORE_SECRET`, `DATABASE_PATH`, any `GOOGLE_*`, `BREVO*`, `SMTP_*`,
`MAIL_*`, `LOCAL_LLM_*`, `LLM_*`, `TURSO_*`, `INBOUND_*`, `SIGNAL_*`, `CURATED_*`, any `*_SECRET`, `*_TOKEN`,
`*_API_KEY`, `*_PASSWORD` (full list: `cells.FORBIDDEN_ENV_*`). Do not copy the production env template.

## The demo DB

- Built at start by `python -m oncofiles.demo_seed --db /run/play/play.db --replace` (deterministic, invented
  patient, #1393; a few seconds; leaves no `-wal` / `-shm`). No baked file, no mount, no volume. The process then
  opens it `mode=ro&immutable=1` + `query_only`.
- At start it must hold exactly one active patient and no row in any credential / grant table, and no non-empty
  `-wal` file next to it; otherwise the process does not start.
- No volume with data, no backup needed: it is rebuilt from code.

## What a client sees (#1588)

- **Tool list = production's anonymous `tools/list`**: the user surface with the same feature gating
  (`tool_surface.feature_hidden`). The artifact tools follow `ARTIFACT_REGISTRY_ENABLED` of THIS container (set
  it as production has it); the health-facts tools are never in an anonymous catalogue, so never here.
- **Errors = production's envelope** (`docs/errors.md`): `isError`, `error.code`, `correlation_id`, and the
  `x-request-id` header on every `/mcp` answer (the 429 too). A listed tool the demo does not run answers
  `TOOL_NOT_AVAILABLE` with reason `demo_read_only`, its own hint and the builder docs link.
- `whoami` and `list_patients` answer a fixed demo answer (`demo: true`, one invented record, no account, how
  to connect the real thing).
- `dashboard_url` opens the public demo page (`https://oncofiles.com/demo#doc=<id>`), never the sign-in.
  Document 13 (diagnosis and treatment plan) exists only in the play database; the web demo page does not
  show it yet (its payload is locked), so that one link opens the demo's "document not found" notice.
- **"Today" is pinned** to `demo_data.DEMO_TODAY` (the record is dated 2027), so `visit_brief` finds the last
  visit and shows the April lab sheets as new. `patient_overview.upcoming` still reads the real clock
  (not changed here); it shows the planned date until that day passes.
- `serverInfo.version` is the app version (as `/health`).
- **Host root:** `GET /` on the demo host is the proxy's business. The app answers a plain JSON 404 for every
  path but `/mcp` and `/health`; today the proxy answers 503 there. A small static JSON at `/` (what this
  host is, `/mcp`, the builder docs link) served by the proxy would help people who open the host in a
  browser. Not implemented in the app.

## Network and resources

- Internal network of its own, reachable only from the proxy. **No outbound egress**: from inside the container
  `oncofiles.com`, the production container, `host.lima.internal`, the LiteLLM / LM Studio host, the Coolify API
  and the internet must all fail (acceptance check).
- Own network `net-oncofiles-play` with the proxy attached; a host firewall rule drops every NEW connection from
  that subnet (only ESTABLISHED replies pass).
- Hardening: non-root user, read-only root filesystem, all capabilities dropped, no-new-privileges, a pids limit,
  tmpfs (about 64 MB) for `/run/play` and `ONCOFILES_DATA_DIR`.
- Resource limits to measure: start with about 0.5 CPU and 384 MB, then adjust from real numbers.
- No `.well-known/oauth-*` routes exist on this host (no auth provider).

## Probes and monitoring

- Coolify health check: `GET /health` (no DB, compact JSON with `"commit"` and `"curated_run_active":false`).
- An **external scheduled probe** (outside the home network, e.g. a scheduled GitHub Actions run): an anonymous
  `initialize`, then `tools/call patient_overview` (or `fact_series`) must return a known invented value of the
  seed (HGB 127.0 sampled 2027-04-13; a test keeps it true); on failure it opens an issue.
- An uptime monitor on `/health` (the standing rule for every public project).
- A separate deploy job with its own kill switch, never blocking the production deploy; its smoke test is the
  same probe.

## Not in scope

Writes of any kind (every write tool answers `demo_read_only`), sign-in, sandboxes, keys, any route to Drive, the
local model, mail or the production DB.

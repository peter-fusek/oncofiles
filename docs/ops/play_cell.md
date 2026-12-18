# Play cell: anonymous read-only demo MCP (infra proposal)

Status: proposal for the infra session (it owns containers, networks, DNS and the RUNBOOK). Part of epic #1386,
stage 1. The in-repo part (`src/oncofiles/cells.py`, `src/oncofiles/play_server.py`) is OFF unless a process is
started with `ONCOFILES_CELL=play`; production is unchanged.

## What runs

- Its **own Coolify application** (one container, its own `.env` and deploy token; never a service of the
  production app, whose `.env` every container would share) running the **same image** as production (same GHCR
  tag). Start command (the DB is built at every start, infra review of #1411):
  `python -m oncofiles.demo_seed --db /run/play/play.db --replace && exec oncofiles-play`
  with `/run/play` on a tmpfs. `--replace` builds `play.db.building` and moves it atomically onto the target.
- Host `demo.oncofiles.com`, path `/mcp` (streamable HTTP) and `/health`. Every other path answers 404.
  Its own host on purpose: on `oncofiles.com` it would receive the dashboard session cookie and sit under the
  production OAuth discovery, and production must keep answering 401 to an anonymous `initialize`.
- Not listed in the MCP registry or a connector directory; linked from the builder docs and `llms.txt` only.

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
  seed; on failure it opens an issue.
- An uptime monitor on `/health` (the standing rule for every public project).
- A separate deploy job with its own kill switch, never blocking the production deploy; its smoke test is the
  same probe.

## Not in scope

Writes of any kind (every write tool answers `demo_read_only`), sign-in, sandboxes, keys, any route to Drive, the
local model, mail or the production DB.

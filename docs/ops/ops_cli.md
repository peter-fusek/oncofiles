# Operator CLI (`python -m oncofiles.ops`)

A short guide for running operator tools on the production server. The code
is the source of truth: `src/oncofiles/ops.py`.

## Why a separate CLI

The public `/mcp` endpoint (Claude.ai, ChatGPT) lists and serves only user
tools. Operator tools (curated runs, re-OCR, re-read, extraction, backfills,
audits, repairs, token admin, `query_db`, `system_health` …) are served by the
same process on `/ops/mcp`, which:

- answers only to a direct loopback peer (the same machine). Any other
  peer, including traffic through the reverse proxy, gets the ordinary 404 of
  an unknown path;
- accepts only the static operator bearer (`MCP_BEARER_TOKEN`). Anything else
  gets 401.

So operator tools run from inside the app container, where loopback reaches
the server. `python -m oncofiles.ops` is a thin MCP client for that endpoint.

## What the CLI does and does not do

- It reads the bearer from its own environment (`MCP_BEARER_TOKEN`). Nothing
  secret goes on the command line, so the token never shows in `ps` or shell
  history. The CLI never prints the token and never logs the arguments.
- It never opens the database and never runs tool code itself. Job
  registries, run locks and patient locks live in the server process memory;
  a second process would race with running curated jobs. Every call goes
  through the server, so the same admin checks, audit rows and rate limits
  apply as for any MCP call.
- Endpoint: `/ops/mcp` on the loopback address, port `MCP_PORT` (else `PORT`,
  default 8000).
  `ONCOFILES_OPS_URL` in the environment, or `--url`, overrides it.

## Commands

`<app>` is the app container.

List the tools the endpoint serves (each line: name, then `user` or
`operator`):

```sh
docker exec <app> python -m oncofiles.ops list
```

Call a tool:

```sh
docker exec <app> python -m oncofiles.ops curated_reocr \
  --patient example-patient --json '{"dry_run": true, "limit": 2}'
```

Poll the status of the patient's last job of a kind:

```sh
docker exec <app> python -m oncofiles.ops --status reocr --patient example-patient
docker exec <app> python -m oncofiles.ops --status run --patient example-patient
docker exec <app> python -m oncofiles.ops --status clinical_preview \
  --patient example-patient --run-row-id 123
```

The job kinds, where each one is reported and how to read the answer are in
[status_kinds.md](status_kinds.md).

## Flags

| Flag | Meaning |
|---|---|
| `tool` (positional) | Tool name, or `list`. Not needed with `--status`. |
| `--json '{...}'` | Tool arguments as one JSON object. |
| `--patient <slug>` | Adds `patient_slug` to the arguments. Admin tools need it. |
| `--status <kind>` | Status of the patient's last job of that kind. Needs `--patient`. `run` or `curated_run` calls `curated_folder_status`; every other kind calls `curated_reocr_status` with that `kind`. A tool name given with it is ignored. |
| `--run-row-id <n>` | With `--status` only: read one stored job row by id (an older batch). |
| `--url <url>` | Endpoint URL, overrides the default. |
| `--timeout <seconds>` | Seconds per request (default 120). |

## Output and exit codes

- stdout: the tool's own JSON text (the curated tools answer in counts and
  codes). stderr: errors and notes, e.g. a note when `--status <kind>` found
  a job of another kind.
- Exit code zero: success. One: the tool reported an error. Two: a usage,
  connection or auth problem (bearer not set, bad `--json`, HTTP 401, server
  not reachable).

Most long jobs (re-OCR, re-read, extraction, scorecards) run in the background
on the server: the call returns at once, then poll with `--status <kind>`. A client timeout ends only the CLI's wait, not
the job.

## Dry run first, real run only with the maintainer's OK

- Most write-capable operator tools default to `dry_run=true`: they report
  what they would do and change nothing. Start every job with a dry run and
  read its counts.
- A real run (`"dry_run": false`) changes patient data, Drive or the index.
  Run it only with the maintainer's explicit OK for that patient and that
  job, and check its status and report afterwards.
- Do not start a real run while CI deploys: write-capable work makes the
  deploy job wait, and a deploy cuts dry jobs (see the deploy section of
  [status_kinds.md](status_kinds.md)).

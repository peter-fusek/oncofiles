# AGENTS.md: rules for autonomous coding agents

Oncofiles stores real patients' medical records. These rules apply to any automated or unattended coding agent working in this repository: a local model agent, a night agent, CI bots. `CLAUDE.md` holds the full architecture and invariants. Read it before changing anything, and when the two files disagree, the stricter rule wins.

## Hard rules

1. **Pull requests only.** Never push to `main`. Merge or deploy only if the repository's automation explicitly allows that path for that change (see "Auto-merge" below). Never trigger a Coolify or manual deploy.
2. **Never use `--no-verify`**, and never skip, disable or work around a hook, a lint or a test. If the local fixture guard refuses a line, rewrite the line.
3. **Never edit, delete, skip or loosen a lock test or an allowlist.** That includes `xfail`, `skip`, widening an allowlist, or lowering a threshold. If a change needs it, stop and leave a comment on the issue instead.
4. **Never edit your own rules:** `AGENTS.md`, `CLAUDE.md` and `.claude/**`.
5. **Synthetic data only.** Test data, fixtures and examples use invented names, institutions and Drive ids, and invented dates in 2031 or later. Never copy a line from a real document, sidecar, log or database, even without a name. Never write an e-mail address, IP address, token or real patient identifier into code, tests, commit messages, issues or PR text.
6. **No network in tests.** `tests/network_guard.py` blocks it. Stub the client or use `127.0.0.1`.
7. **No new dependencies**, and never edit `pyproject.toml` or `uv.lock`.
8. **Every PR** runs `uv run ruff check src tests`, `uv run ruff format --check src tests` and the full suite `uv run pytest -q`. Its description states the pass/fail counts, the exit code, and `git diff --stat origin/main...HEAD` (three dots).
9. **Work only from a fresh clone of the GitHub repository.** Never use a copy of a maintainer's working tree. Never touch production data, the production database, Google Drive, secrets, Keychain or the hosting.

## Out of scope: comment on the issue, never open a PR

An agent must not change these areas. If an issue needs them, leave a comment saying so and stop.

- Database migrations and schema (`migrations/**`, table definitions).
- Access control and identity: ACL helpers, OAuth, sessions, patient tokens, `secrets_keys`, rate limiting, CSP and security headers.
- The curated Drive write path: `curated/drive_ops.py`, `contract_writes()`, `curated/runner.py`, `curated/normalise.py`, `curated/bootstrap.py`, `curated/inbox_upload.py`, `curated/confirm_review.py`, `curated/fact_review_journal.py`.
- Deletion paths and the #734 allowlists, data rights, export and erasure.
- Inbound e-mail, DKIM, the quarantine and the holding store.
- Chat grounding, citations and prompts (`src/oncofiles/chat/**`).
- Extractor prompts, verifier rules, `fact_codes` data, and anything that needs an `INDEX_VERSION` or `EXTRACTOR_VERSION` bump.
- CI, deploy and environment: `.github/**`, `deploy/**`, `Dockerfile`, `scripts/**`, `server.json`, runtime env names.

## In scope, as a pull request for human or Claude Code review

- New tests for existing behaviour.
- Documentation fixes.
- Small refactors inside one module that already has lock tests, and that change no behaviour.
- Dashboard copy and i18n strings, always both `data-sk` and `data-en`.
- Small bugs from an issue with a clear reproduction, outside the areas above.

## Auto-merge (only where the hosting automation enables it)

Only a diff where **every** changed path is one of the following may be merged without review, after green CI:
- an edit to `docs/**/*.md`, except `docs/migration/**` and `docs/architecture/**`;
- an edit to `README.md` or `CONTRIBUTING.md`;
- a **new** `tests/test_*.py` file. Never an edit to an existing test, to `tests/conftest.py`, to helpers or to fixtures.

Every other change waits for review. Every merge goes through the operator's snapshot and post-deploy check.

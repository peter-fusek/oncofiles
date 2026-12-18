# Contributing to Oncofiles

Thanks for your interest in contributing!

## Development setup

```bash
git clone https://github.com/peter-fusek/oncofiles.git
cd oncofiles
uv sync --extra dev
```

## Running tests

```bash
uv run pytest
uv run ruff check
uv run ruff format --check
```

## Writing tests

- **Synthetic data only.** Use invented names, institutions and values, dates in 2027 or later, and e-mails on `example.test`. Never copy a line from a real document: a lab value with its sampling date is identifying health data, and the repo is public. `tests/test_synthetic_fixtures.py` enforces this.
- **No network.** `tests/network_guard.py` (installed by `tests/conftest.py`) blocks every connection except loopback, and there is no opt-out. Stub the client, or start a server on `127.0.0.1`.
- **Listing tools.** Use `await server.mcp.list_tools()`, not `Client(server.mcp)`. A `Client` starts the server lifespan, whose log redaction filter breaks later `caplog` tests in the same process. `tests/test_1256_tool_titles.py` shows the pattern.
- **Cross-patient tests.** These need the `admin_scope` fixture (`tests/conftest.py`). The `db` fixture binds the primary test patient, so naming another patient's slug is otherwise refused by the access check.
- **A new DB table.** Classify it in `data_rights` (`REGISTRY` or `NOT_PATIENT_DATA`) and in `store_map.TABLES` in the same PR. Otherwise `tests/test_856_data_rights.py` and `tests/test_1052_store_map.py` fail.
- **Never `git commit --no-verify` or `git push --no-verify`.** A failing hook means a real problem: fix it instead.
- **Before pushing.** Run `uv run ruff check`, `uv run ruff format --check` and `uv run pytest -q`. CI runs the same lint and tests.

## Adding a new MCP tool

- **Classify the tool** in `src/oncofiles/tool_surface.py` as `USER_TOOLS` or `OPERATOR_TOOLS`. `tests/test_tool_surface.py` fails on an unclassified name — unclassified tools are hidden from `/mcp`.
- **Title and annotations.** A user tool needs a title in `USER_TOOL_TITLES` and explicit `readOnlyHint`, `destructiveHint`, `openWorldHint`. Register it with `mcp.tool(annotations={...})(fn)` inside `register(mcp)`. A tool that writes a cache (e.g. `view_document`) is not read-only. Enforced by `tests/test_1256_tool_titles.py` and `tests/test_1256_anon_tools_list_annotations.py`.
- **Return the JSON text, no output schema.** Tools return `json.dumps(...)` (`-> str`). `_OncofilesMCP.tool` registers every tool without an output schema, so a call answers one text block and no `structuredContent` (MCP spec: structured content must match the text). Do not pass `output_schema` unless the tool returns a real object whose text block is its serialisation. Enforced by `tests/test_1256_tool_result_envelope.py`.
- **Patient-scoped tools.** Take `patient_slug: str | None = None` and resolve through `_resolve_patient_id` (ACL gate). Tests that use another patient's slug need `admin_scope`.
- **Test listing.** In tests, list tools with `await server.mcp.list_tools()`, not `Client(server.mcp)`.
- **Server instructions.** Only user tools may be named in the server instructions (`tests/test_1283_instructions_name_only_user_tools.py`).
- **Post-deploy.** After the deploy, Claude.ai users must click Settings → Connectors → Oncofiles → Refresh tools list; mention this on the issue.

## Code style

- Python 3.12+, async-first
- Ruff for linting and formatting
- Pydantic for data models
- Type hints on all public functions

## Pull requests

1. Fork the repo and create a branch from `main`
2. Add tests for new functionality
3. Ensure all tests pass and linting is clean
4. Submit a pull request with a clear description

## Reporting issues

Open an issue on [GitHub](https://github.com/peter-fusek/oncofiles/issues) with:
- Steps to reproduce
- Expected vs actual behavior
- Python version and OS

## License

By contributing, you agree that your contributions will be licensed under the MIT License.

# oncofiles

[![Python](https://img.shields.io/badge/python-3.12+-blue)]()
[![MCP](https://img.shields.io/badge/protocol-MCP-purple)]()
[![Claude](https://img.shields.io/badge/Claude-MCP-cc785c)](https://claude.ai)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)

Find any result in your medical reports in seconds, with the report and page it is from. Oncofiles reads the documents in your own Google Drive folder, files them, and remembers where every value came from. You ask in the Oncofiles dashboard or in Claude.

**[oncofiles.com](https://oncofiles.com)** | [Demo with an invented patient](https://oncofiles.com/demo) | [Privacy Policy](https://oncofiles.com/privacy) | Slovak edition: [zdravomat.sk](https://zdravomat.sk)

## What is this?

Oncofiles is an [MCP server](https://modelcontextprotocol.io/) with a web dashboard, built for cancer patients, their caregivers and people who want their everyday findings in order. You connect one Google Drive folder with your medical documents (lab results, CT reports, pathology, discharge summaries, prescriptions). Oncofiles reads them, gives them standard names, sorts them into subfolders and keeps a text transcript next to each file. Every lab value keeps its sample date, source document, page and line.

**Built from real need:** created by a caregiver managing his wife's cancer treatment: hundreds of documents, dozens of doctors, lab results that change every few weeks.

**Where your data is:** the originals and their transcripts stay in your Google Drive, and the folder stays readable without Oncofiles. The document list, the text read from the documents and the values with their source are in a database on our own server in the EU (Slovakia). Documents are read by a local model on that server; their content is not sent to a cloud AI in background processing. An AI assistant you connect gets only what you ask it about. Details: [Privacy Policy](https://oncofiles.com/privacy).

Oncofiles does not replace a doctor, does not diagnose and does not propose treatment.

## Features

- **Documents in your own Drive**: standard file names, subfolders by document type, a `.md` transcript next to each file. Nothing is deleted, at most moved to the trash.
- **Values with their source**: each lab value has its sample date, document, page and line, and a verification state (machine-verified, unverified, or confirmed in review).
- **Read by a local model**: OCR, classification and extraction of labs, diagnoses, treatment, procedures and imaging conclusions run on a local model on our own server.
- **Dashboard chat**: answers only from the patient's documents, with sources, on the same local model.
- **Before a doctor's visit**: a one-page brief of what is new since the last visit.
- **Ways to add documents**: the Drive folder, upload in the dashboard, or e-mail to the patient's private address.
- **Apple Health import**, **FHIR R4** read, search and export, and a ZIP download of all data.
- **MCP connector** for Claude.ai, the Claude desktop and mobile apps and Claude Code: 106 MCP tools ([generated reference](docs/mcp-reference.md)), for example `fact_series` (a lab value over time, each point with its source) and `visit_brief`. ChatGPT is coming soon: its connection has not been re-verified on the current server yet. Maintenance tools run only on the operator endpoint.
- **Several patients per account**: a caregiver sees only their own patients.
- **Free up to 500 documents per patient.**

## Patients and access

One instance holds many patients, each isolated from the others:

- **Sign-in with Google.** In the dashboard, a signed-in account sees only the patients it is the caregiver of.
- **AI clients sign in the same way** (OAuth): Claude.ai and Claude Code open the Oncofiles consent page and act for the signed-in account. Creating a patient creates no token.
- **Clients without OAuth** can use an access token that the caregiver creates on request in the dashboard ("Connect AI"). It gives access to that one patient and can be revoked.
- **Google Drive is connected per patient**, to the one folder the caregiver picks.

### Adding a patient

1. Sign in with Google at [oncofiles.com/dashboard](https://oncofiles.com/dashboard) and follow the "New patient" wizard.
2. Pick the Google Drive folder that holds the documents (or let the wizard create one).
3. Add documents: put them into the folder, upload them in the dashboard, or send them by e-mail.
4. Processing starts by itself; the dashboard shows the state of each document.

## Architecture

```
┌──────────────────┐  MCP (streamable HTTP)  ┌───────────────────┐
│ Claude and other │◄───────────────────────►│     Oncofiles     │
│   MCP clients    │                         │ MCP server + web  │
└──────────────────┘                         └─────────┬─────────┘
                                                       │
                              ┌────────────────────────┼────────────────────────┐
                              │                        │                        │
                       ┌──────▼──────┐        ┌────────▼────────┐      ┌────────▼────────┐
                       │   SQLite    │        │  Google Drive   │      │   Local model   │
                       │ (local file)│        │ (the patient's  │      │ (same server,   │
                       │             │        │   own folder)   │      │  no cloud AI)   │
                       └─────────────┘        └─────────────────┘      └─────────────────┘
```

**Stack:** Python 3.12+ · FastMCP · Pydantic · SQLite (local file) · a local model behind an OpenAI-compatible endpoint (for example LM Studio) · self-hosted on our own server

## Quick start

```bash
# Clone and install
git clone https://github.com/peter-fusek/oncofiles.git
cd oncofiles
uv sync --extra dev

# Run locally (stdio mode for Claude Desktop)
uv run oncofiles-mcp

# Run tests
uv run pytest

# Lint
uv run ruff check
```

### Environment variables

```bash
# Required
DATABASE_PATH=data/oncofiles.db

# There is no cloud database option: any TURSO_* variable stops startup (#617).

# Optional — Google Drive sync
GOOGLE_DRIVE_FOLDER_ID=...
GOOGLE_OAUTH_CLIENT_ID=...
GOOGLE_OAUTH_CLIENT_SECRET=...

# Optional — remote access
MCP_TRANSPORT=streamable-http  # default: stdio
MCP_HOST=0.0.0.0
MCP_PORT=8080
MCP_BEARER_TOKEN=...
```

### Try the demo server (no sign-in)

`https://demo.oncofiles.com/mcp` is a public, read-only demo of the same MCP server with one invented patient: every name, value and date in it is made up. It needs no account: `claude mcp add --transport http oncofiles-demo https://demo.oncofiles.com/mcp`, or plain curl. Read tools answer; tools that write are refused with a read-only error. Curl example and the step to your own records: **[docs/builders.md](docs/builders.md#try-it-without-signing-in)**.

### Connect to Claude Desktop

The hosted server is a remote connector: add `https://oncofiles.com/mcp` as a custom connector in Claude.ai (it then also works in the Claude desktop and mobile apps) or in Claude Code. Sign in with Google. Step-by-step setup and troubleshooting: **[docs/connectors.md](docs/connectors.md)**.

Oncofiles is listed in the Claude connector directory as a community connector: https://claude.ai/directory/connectors/oncofiles.

To run your own copy locally over stdio, add it to your Claude Desktop config (`~/Library/Application Support/Claude/claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "oncofiles": {
      "command": "uv",
      "args": ["run", "oncofiles-mcp"],
      "cwd": "/path/to/oncofiles"
    }
  }
}
```

### ChatGPT (coming soon)

The ChatGPT connection has not been re-verified on the current server yet, so we do not list it as working. The planned steps (Developer mode connector, the same URL, OAuth sign-in) are in [docs/connectors.md](docs/connectors.md#chatgpt).

### Deploy

Production runs on our own server with [Coolify](https://coolify.io). The image is built from the [`Dockerfile`](Dockerfile) by CI and pushed to GHCR; the server only pulls it ([`deploy/Dockerfile.coolify`](deploy/Dockerfile.coolify)).

To run your own copy:

1. Build the image from the `Dockerfile` (or run `uv run oncofiles-mcp` directly), port `MCP_PORT`.
2. Set environment variables at runtime only, never at build time; see `.env.example`.
3. Mount a persistent volume for the SQLite file and point `DATABASE_PATH` at it.
4. Point `LOCAL_LLM_BASE_URL` / `LOCAL_LLM_MODEL` at a local model with an OpenAI-compatible endpoint; documents are read by it.
5. Health check: `GET /health` (liveness only, never touches the DB).

CI (`.github/workflows/ci.yml`) runs lint and tests on every push and PR. After a green push to `main` it builds the image and triggers the deploy (gated by the `DEPLOY_ENABLED` repo variable).

Live instance: [oncofiles.com](https://oncofiles.com)

## Project structure

```
src/oncofiles/
├── server.py             # FastMCP server, auth, web routes, background loops
├── database/             # DB layer (local SQLite file, aiosqlite)
├── tools/                # MCP tool modules (user tools: docs/mcp-reference.md)
├── tool_surface.py       # which tools the public connector lists
├── curated/              # the document pipeline: OCR, classification and
│                         # extraction on the local model, Drive filing
├── chat/                 # dashboard chat: answers from one patient's documents
├── fhir/                 # FHIR R4 read, search and export
├── dashboard.html/.js    # the web dashboard (also served as /demo)
├── landing.html          # oncofiles.com / zdravomat.sk
├── patient_middleware.py # per-request patient resolution and isolation
└── models.py             # Pydantic models
```

## MCP Registry

Listed on the [MCP Registry](https://registry.modelcontextprotocol.io/) as `io.github.peter-fusek/oncofiles`.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines.

## License

[MIT](LICENSE)

---

## Who's Behind This

### The People

<table>
<tr>
<td width="50%">

**Peter Fusek** — CEO & Founder

Serial entrepreneur and AI strategist. 4 years at Tatra banka. Co-founded marketlocator (exit to Deutsche Telekom). Advisor to VÚB Bank CEO. 18+ years building technology products.

Built Oncofiles from personal need — managing his wife's cancer treatment across hundreds of documents, dozens of doctors, and constantly changing lab results.

[LinkedIn](https://www.linkedin.com/in/peterfusek/) · peter.fusek@instarea.sk

</td>
<td width="50%">

**Peter Čapkovič** — CTO & Co-founder

Senior IT architect with 20+ years in enterprise banking (VÚB). Expert in .NET, Python, SQL, and systems architecture. Led architecture across all Instarea products.

Architecture, development, operations — everything under one roof.

[LinkedIn](https://www.linkedin.com/in/peter-capkovic/)

</td>
</tr>
</table>

### The Company

**[Instarea](https://www.instarea.com)** — 18 years, 23 products shipped. From telecom analytics and enterprise clients (Callinspector) to mobile-first fintech (InventButton), big data exits (marketlocator → Deutsche Telekom), IoT platforms, and AI-first products (PulseShape, ReplicaCity, HomeGrif).

Oncofiles is Instarea's latest — built with the same engineering discipline that delivered enterprise-grade products for banking, telecom, and data industries.

10+ verified, synchronized team members available across front-end, back-end, integration, data science, UX/UI, marketing, and cloud ops.

> *"We take it personally, with our own faces, like family and at work."*

Built by [Instarea](https://www.instarea.com) | Aligned with [EHDS](https://health.ec.europa.eu/ehealth-digital-health-and-care/european-health-data-space_en) principles

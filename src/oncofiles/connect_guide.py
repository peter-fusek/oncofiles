"""The ONE source of the "connect your AI assistant" guide text (#1172).

The dashboard's Connect AI modal (``dashboard.html`` / ``dashboard.js``, #1181)
holds the current per-client guides. Every other surface that repeats the
instructions uses the strings here: ``/llms.txt`` and ``/llms-sk.txt`` render
:func:`llms_lines`, the share-link redemption (``/api/share-link/{code}``)
renders :func:`share_instructions`. The static pages (the landing ``#connect``
section and its FAQ, the visible FAQ's JSON-LD twins, the dashboard modal and
``dashboard.js``) cannot import Python, so ``tests/test_1172_connect_guide.py``
checks that each of them contains these exact strings and none of the retired
forms (``claude mcp add oncofiles`` without the http transport, "Developer
Mode" under "Settings, Connectors, Advanced", "Project Settings").

Only menu names the dashboard modal already states are used; third-party app
menus are never invented here. Change the modal and this module together.

The public demo MCP server (#1411, #1588) is named here too
(:data:`DEMO_MCP_URL`, :func:`demo_llms_lines`): the builder docs
(``builders_docs.py``) and both llms files take the address, the Claude Code
command and the facts from this module. The demo host is only ever text or a
link, never a resource a page loads, so it is in no CSP.
"""

from __future__ import annotations

from dataclasses import dataclass

MCP_URL = "https://oncofiles.com/mcp"
# The same server on the Slovak site (#1310); the Slovak texts name this one.
SK_MCP_URL = "https://zdravomat.sk/mcp"

# Claude Code: a remote server needs the http transport; without a token
# Claude Code signs in through /mcp (OAuth).
CLAUDE_CODE_CMD = f"claude mcp add --transport http oncofiles {MCP_URL}"
SK_CLAUDE_CODE_CMD = f"claude mcp add --transport http zdravomat {SK_MCP_URL}"

# The Claude Connectors Directory listing (community connector, approved 2026-12-22, #1256).
CLAUDE_DIRECTORY_URL = "https://claude.ai/directory/connectors/oncofiles"

# The public demo: anonymous, read-only, ONE invented patient (the play cell,
# #1411). No sign-in follows the Claude Code command.
DEMO_MCP_URL = "https://demo.oncofiles.com/mcp"
DEMO_CLAUDE_CODE_CMD = f"claude mcp add --transport http oncofiles-demo {DEMO_MCP_URL}"
DEMO_READ_ONLY_CODE = "demo_read_only"
# Headers of the streamable HTTP transport (with ``Accept: application/json``
# alone the server answers 406).
MCP_HEADERS = ("Content-Type: application/json", "Accept: application/json, text/event-stream")
# Read tools named as examples wherever the demo is described.
DEMO_EXAMPLE_TOOLS = (
    "patient_overview",
    "fact_series",
    "timeline",
    "dashboard_feed",
    "search_documents",
)

# Claude.ai custom connector (dashboard modal, Claude.ai tab).
CLAUDE_AI_PATH = {"en": "Settings → Connectors", "sk": "Settings (Nastavenia) → Connectors"}
CLAUDE_AI_BUTTON = "Add custom connector"

# ChatGPT connector (dashboard modal, ChatGPT tab).
CHATGPT_PATH = {
    "en": "Settings → Apps or Connectors → Advanced settings",
    "sk": "Settings (Nastavenia) → Apps alebo Connectors → Advanced settings",
}
CHATGPT_TOGGLE = "Developer mode"

# The ONE client-status table (#1591): ``key`` = the ``data-client`` /
# ``data-client-ref`` value of the templates, ``live`` = the connection works in
# production. A client that is not live reads ``SOON`` on every public page;
# a live one never does (drift test: tests/test_1591_client_status.py). ChatGPT
# and Gemini CLI turn live only by the maintainer's decision.
SOON = {"en": "coming soon", "sk": "pripravujeme"}


@dataclass(frozen=True)
class Client:
    key: str
    name: str
    live: bool


CLIENTS = (
    Client("claude", "Claude", True),
    Client("claude-code", "Claude Code", True),
    Client("chatgpt", "ChatGPT", False),
    Client("gemini-cli", "Gemini CLI", False),
)

# Strings that must not come back on any guide surface.
RETIRED = (
    "claude mcp add oncofiles",
    "Developer Mode",
    "Settings › Connectors › Advanced",
    "Settings, Connectors, Advanced",
    "Project Settings",
    "Add MCP server",
)


def llms_lines(lang: str) -> list[str]:
    """Connect steps for /llms.txt (``en``) and /llms-sk.txt (``sk``)."""
    if lang == "sk":
        return [
            f"- Claude.ai: {CLAUDE_AI_PATH['sk']} → „{CLAUDE_AI_BUTTON}“, Remote MCP server URL",
            f"  {SK_MCP_URL}, polia OAuth nechajte prázdne, Add, potom Connect",
            "  a prihlásenie cez Google.",
            "  Konektor pridaný na claude.ai funguje aj v aplikácii Claude v počítači a v mobile.",
            "  Zdravomat nájdete v adresári konektorov Claude ako komunitný konektor:",
            f"  {CLAUDE_DIRECTORY_URL}",
            f"- Claude Code: {SK_CLAUDE_CODE_CMD}",
            "  a potom /mcp a prihlásenie cez Google v prehliadači.",
            "- Ostatné MCP klienty: pozri https://zdravomat.sk/dokumentacia/pre-tvorcov.md",
        ]
    return [
        f"- Claude.ai: {CLAUDE_AI_PATH['en']} → “{CLAUDE_AI_BUTTON}”, Remote MCP server URL",
        f"  {MCP_URL}, leave the OAuth fields blank, Add, then Connect and sign in with Google.",
        "  A connector added on claude.ai also works in the Claude desktop and mobile apps.",
        "  Oncofiles is listed in the Claude connector directory as a community connector:",
        f"  {CLAUDE_DIRECTORY_URL}",
        f"- Claude Code: {CLAUDE_CODE_CMD}",
        "  then type /mcp and sign in with Google in the browser.",
        "- Other MCP clients: see https://oncofiles.com/docs/builders.md",
    ]


def demo_llms_lines(lang: str) -> list[str]:
    """The "try without sign-in" block of /llms.txt (``en``) and /llms-sk.txt (``sk``).

    Says only what the builder docs say (``builders_docs.py``)."""
    tools = ", ".join(DEMO_EXAMPLE_TOOLS)
    if lang == "sk":
        return [
            f"- Ukážkový MCP server bez prihlásenia a bez účtu: {DEMO_MCP_URL}",
            "  (streamable-http). Je v ňom jedna vymyslená pacientka: všetky mená, hodnoty",
            "  a dátumy sú vymyslené (z roku 2027). Je len na čítanie a nič neukladá.",
            "- Odpovedá na initialize, tools/list a na nástroje na čítanie, napríklad",
            f"  {tools}.",
            "  Nástroje, ktoré zapisujú, odmietne chybou, že ukážka je len na čítanie",
            f"  ({DEMO_READ_ONLY_CODE}); nič sa nezmení.",
            f"- Hlavičky požiadavky: {MCP_HEADERS[0]}",
            f"  a {MCP_HEADERS[1]}. Každá požiadavka je samostatná.",
            f"- Claude Code: {DEMO_CLAUDE_CODE_CMD}",
            f"- Skutočné záznamy: {SK_MCP_URL} (po anglicky {MCP_URL}).",
            "  Tam bez prihlásenia odpovie len tools/list; initialize a každé volanie nástroja",
            "  vyžadujú prihlásenie (cez Google so stránkou súhlasu, alebo prístupový token).",
            "- Príklad cez curl a podrobnosti: https://zdravomat.sk/dokumentacia/pre-tvorcov.md",
        ]
    return [
        f"- Demo MCP server, no sign-in and no account: {DEMO_MCP_URL}",
        "  (streamable-http). It holds one invented patient: every name, value and date",
        "  in it is made up (dated 2027). It is read-only and stores nothing.",
        "- It answers initialize, tools/list and read tools such as",
        f"  {tools}.",
        f"  Tools that write are refused with a read-only error ({DEMO_READ_ONLY_CODE});",
        "  nothing changes.",
        f"- Request headers: {MCP_HEADERS[0]}",
        f"  and {MCP_HEADERS[1]}. Each request stands alone.",
        f"- Claude Code: {DEMO_CLAUDE_CODE_CMD}",
        f"- Real records: {MCP_URL} (Slovak: {SK_MCP_URL}).",
        "  There only tools/list answers without sign-in; initialize and every tool call",
        "  need sign-in (Google sign-in with a consent page, or an access token).",
        "- Curl example and details: https://oncofiles.com/docs/builders.md",
    ]


def share_instructions(mcp_url: str, bearer_token: str) -> dict[str, object]:
    """Per-client instructions returned with a redeemed share code."""
    return {
        "claude_ai": (
            f"In Claude.ai: {CLAUDE_AI_PATH['en']} > {CLAUDE_AI_BUTTON} > paste the URL above, "
            "leave the OAuth fields blank and sign in with Google."
        ),
        "chatgpt": (
            f"In ChatGPT: {CHATGPT_PATH['en']} > turn on {CHATGPT_TOGGLE} > Create > "
            "paste the URL above, Authentication: OAuth, sign in with Google."
        ),
        "claude_desktop": {
            "mcpServers": {
                "oncofiles": {
                    "url": mcp_url,
                    "headers": {"Authorization": f"Bearer {bearer_token}"},
                }
            }
        },
        "claude_code": (
            f"claude mcp add --transport http oncofiles {mcp_url} "
            f"--header 'Authorization: Bearer {bearer_token}'"
        ),
    }

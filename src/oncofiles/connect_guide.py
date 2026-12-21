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
"""

from __future__ import annotations

MCP_URL = "https://oncofiles.com/mcp"
# The same server on the Slovak site (#1310); the Slovak texts name this one.
SK_MCP_URL = "https://zdravomat.sk/mcp"

# Claude Code: a remote server needs the http transport; without a token
# Claude Code signs in through /mcp (OAuth).
CLAUDE_CODE_CMD = f"claude mcp add --transport http oncofiles {MCP_URL}"
SK_CLAUDE_CODE_CMD = f"claude mcp add --transport http zdravomat {SK_MCP_URL}"

# Claude.ai custom connector (dashboard modal, Claude.ai tab).
CLAUDE_AI_PATH = {"en": "Settings → Connectors", "sk": "Settings (Nastavenia) → Connectors"}
CLAUDE_AI_BUTTON = "Add custom connector"

# ChatGPT connector (dashboard modal, ChatGPT tab).
CHATGPT_PATH = {
    "en": "Settings → Apps or Connectors → Advanced settings",
    "sk": "Settings (Nastavenia) → Apps alebo Connectors → Advanced settings",
}
CHATGPT_TOGGLE = "Developer mode"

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
            f"- Claude Code: {SK_CLAUDE_CODE_CMD}",
            "  a potom /mcp a prihlásenie cez Google v prehliadači.",
            "- Ostatné MCP klienty: tá istá adresa s prístupovým tokenom z prehľadu po prihlásení.",
            "- ChatGPT (pripravujeme, spojenie sme ešte znova neoverili; plánovaný postup):",
            f"  {CHATGPT_PATH['sk']} → zapnite {CHATGPT_TOGGLE};",
            "  Create, MCP server URL ako vyššie, Authentication: OAuth, prihlásenie cez Google.",
        ]
    return [
        f"- Claude.ai: {CLAUDE_AI_PATH['en']} → “{CLAUDE_AI_BUTTON}”, Remote MCP server URL",
        f"  {MCP_URL}, leave the OAuth fields blank, Add, then Connect and sign in with Google.",
        "  A connector added on claude.ai also works in the Claude desktop and mobile apps.",
        f"- Claude Code: {CLAUDE_CODE_CMD}",
        "  then type /mcp and sign in with Google in the browser.",
        "- Other MCP clients: the same address with an access token from the dashboard.",
        "- ChatGPT (coming soon, the connection is not re-verified yet; planned steps):",
        f"  {CHATGPT_PATH['en']} → turn on {CHATGPT_TOGGLE};",
        "  Create, MCP server URL as above, Authentication: OAuth, sign in with Google.",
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

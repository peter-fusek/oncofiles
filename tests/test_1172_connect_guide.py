"""#1172: every "connect your AI assistant" surface uses the same guide text.

``oncofiles.connect_guide`` is the one source. The Python surfaces render it
(/llms.txt, /llms-sk.txt, the share-link redemption); the static ones (landing
``#connect`` + its FAQ and JSON-LD, the Slovak JSON-LD, the dashboard Connect
AI modal and dashboard.js) are checked here for the identical strings and for
none of the retired forms.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from starlette.requests import Request

from oncofiles import connect_guide as cg
from oncofiles import server

SRC = Path(__file__).resolve().parents[1] / "src" / "oncofiles"
from tests import site_source  # noqa: E402  (landing-v2: the shipped site)

LANDING = site_source.landing()
ASK = site_source.page("ask")  # landing-v2: the connect steps live on /ask#connect
FAQ = site_source.page("faq")
DASH_HTML = (SRC / "dashboard.html").read_text(encoding="utf-8")
DASH_JS = (SRC / "dashboard.js").read_text(encoding="utf-8")


def _block(html: str, start: str, end: str) -> str:
    i = html.index(start)
    return html[i : html.index(end, i)]


CONNECT = _block(ASK, 'id="connect"', 'id="ask"')
MODAL = _block(DASH_HTML, 'id="share-overlay"', "share-token-box")


def _req(path: str) -> Request:
    return Request({"type": "http", "method": "GET", "path": path, "headers": []})


async def _llms() -> tuple[str, str]:
    en = (await server.llms_txt(_req("/llms.txt"))).body.decode()
    sk = (await server.llms_sk_txt(_req("/llms-sk.txt"))).body.decode()
    return en, sk


def _faq_answers() -> dict[str, str]:
    """The connect FAQ answer (/faq, connect-claude) in every form: visible
    data-en / data-sk and the English and Slovak FAQPage JSON-LD."""
    out = {}
    m = re.search(
        r'<details class="qa" id="connect-claude">.*?<p data-sk="([^"]*)" data-en="([^"]*)"',
        FAQ,
        flags=re.S,
    )
    assert m, "visible connect FAQ not found"
    out["visible sk"], out["visible en"] = m.group(1), m.group(2)
    for lang in ("en", "sk"):
        raw = re.search(
            rf'<script type="application/ld\+json" data-ld-lang="{lang}">(.*?)</script>', FAQ, re.S
        ).group(1)
        for item in json.loads(raw):
            for q in item.get("mainEntity", []):
                if q["name"] in (
                    "How do I connect Oncofiles to Claude?",
                    "Ako prepojím Zdravomat s Claude?",
                ):
                    out[f"json-ld {lang}"] = q["acceptedAnswer"]["text"]
    assert len(out) == 4, list(out)
    return out


def test_claude_code_command_is_the_same_everywhere():
    assert (
        cg.CLAUDE_CODE_CMD == "claude mcp add --transport http oncofiles https://oncofiles.com/mcp"
    )
    # /ask#connect (#1645, U-054): the directory first, the manual Claude.ai
    # steps folded; the Claude Code command lives in the builder docs
    assert cg.CLAUDE_CODE_CMD not in CONNECT and cg.SK_CLAUDE_CODE_CMD not in CONNECT
    assert CONNECT.index(cg.CLAUDE_DIRECTORY_URL) < CONNECT.index('<details class="by-hand"')
    assert 'data-en-href="/docs/builders"' in CONNECT
    # the dashboard dialog builds the same two commands from one name + address
    assert "'claude mcp add --transport http ' + mcpName() + ' ' + mcpUrl()" in DASH_JS
    assert "dashLang === 'sk' ? 'zdravomat' : 'oncofiles'" in DASH_JS
    for url in (cg.MCP_URL, cg.SK_MCP_URL):
        assert f"'{url}'" in DASH_JS
    for name, answer in _faq_answers().items():
        want = cg.SK_CLAUDE_CODE_CMD if name.endswith("sk") else cg.CLAUDE_CODE_CMD
        assert want in answer, name


def test_connect_steps_show_the_address_of_each_site_and_no_chatgpt_steps():
    assert f'data-sk="{cg.SK_MCP_URL}" data-en="{cg.MCP_URL}"' in CONNECT
    for lang in ("en", "sk"):
        assert cg.CLAUDE_AI_PATH[lang] in CONNECT
        assert cg.CHATGPT_PATH[lang] not in CONNECT  # C16: no ChatGPT steps on public pages
    for name, answer in _faq_answers().items():
        lang = "sk" if name.endswith("sk") else "en"
        assert cg.CLAUDE_AI_PATH[lang] in answer and cg.CLAUDE_AI_BUTTON in answer
        assert cg.CHATGPT_PATH[lang] not in answer and cg.CHATGPT_TOGGLE not in answer
        assert ("pripravujeme" if lang == "sk" else "coming soon") in answer
        assert (cg.SK_MCP_URL if lang == "sk" else cg.MCP_URL) in answer
    # the home page only points to the steps
    home = _block(LANDING, 'id="connect"', 'id="faq"')
    assert 'data-en-href="/ask#connect"' in home and cg.CHATGPT_PATH["en"] not in home


def test_claude_ai_and_chatgpt_paths_match_the_dashboard_modal():
    # the modal is the reference (#1181); ChatGPT is "coming soon" there too
    # (#1645 U-002): its tab keeps no steps
    for lang in ("en", "sk"):
        assert cg.CLAUDE_AI_PATH[lang] in MODAL
        assert cg.CHATGPT_PATH[lang] not in MODAL
    assert cg.CLAUDE_AI_BUTTON in MODAL and cg.CHATGPT_TOGGLE not in MODAL
    assert 'data-en="ChatGPT (coming soon)"' in MODAL


async def test_llms_texts_render_the_shared_guide():
    en, sk = await _llms()
    for line in cg.llms_lines("en"):
        assert line in en
    for line in cg.llms_lines("sk"):
        assert line in sk
    assert cg.CLAUDE_CODE_CMD in en
    assert cg.CHATGPT_PATH["en"] not in en and cg.CHATGPT_PATH["sk"] not in sk
    # #1591: the Slovak file names the Slovak connector address and command
    assert cg.SK_CLAUDE_CODE_CMD == (
        "claude mcp add --transport http zdravomat https://zdravomat.sk/mcp"
    )
    assert cg.SK_CLAUDE_CODE_CMD in sk and cg.CLAUDE_CODE_CMD not in sk
    assert f"Adresa konektora (streamable-http): {cg.SK_MCP_URL}" in sk
    assert f"Remote MCP server URL\n  {cg.SK_MCP_URL}," in sk


async def test_llms_texts_do_not_contradict_themselves_about_chatgpt():
    """#1591 / landing-v2 (C16): ChatGPT is "coming soon" in one line; no
    planned steps an agent could recommend; no line starts with "- ChatGPT:"."""
    en, sk = await _llms()
    # U-077: ChatGPT is stated once per file, with no history of an old server
    assert en.count("ChatGPT") == 1 and sk.count("ChatGPT") == 1
    assert "- ChatGPT is coming soon; we will announce it in What's new when it works." in en
    assert "- ChatGPT pripravujeme; keď bude fungovať, oznámime to v Novinkách." in sk
    assert "new server" not in en and "novom serveri" not in sk
    assert "planned steps" not in en and "plánovaný postup" not in sk
    assert "Gemini" not in en + sk
    assert "Claude.ai, ChatGPT and Claude Code sign in" not in en
    connect = en[en.index("## Connect") :]
    assert "- Claude Code:" in connect and "ChatGPT" not in connect
    assert not re.search(r"^- ChatGPT:", en + sk, flags=re.M)
    assert "- Other MCP clients: see https://oncofiles.com/docs/builders.md" in en
    assert "- Ostatné MCP klienty: pozri https://zdravomat.sk/dokumentacia/pre-tvorcov.md" in sk


def test_share_link_instructions_use_the_shared_guide():
    out = cg.share_instructions("https://oncofiles.com/mcp", "onco_test")
    assert out["claude_code"].startswith(cg.CLAUDE_CODE_CMD + " --header ")
    assert cg.CHATGPT_PATH["en"] in out["chatgpt"]
    assert cg.CLAUDE_AI_PATH["en"] in out["claude_ai"]
    source = (SRC / "server.py").read_text(encoding="utf-8")
    assert '"instructions": share_instructions(mcp_url, entry["bearer_token"])' in source


async def test_no_surface_keeps_a_retired_form():
    en, sk = await _llms()
    surfaces = {
        "landing": LANDING,
        "ask": ASK,
        "faq": FAQ,
        "dashboard.html": DASH_HTML,
        "dashboard.js": DASH_JS,
        "llms.txt": en,
        "llms-sk.txt": sk,
        "share": json.dumps(cg.share_instructions("u", "t"), ensure_ascii=False),
        "server.py": (SRC / "server.py").read_text(encoding="utf-8"),
    }
    for name, text in surfaces.items():
        for old in cg.RETIRED:
            assert old not in text, (name, old)

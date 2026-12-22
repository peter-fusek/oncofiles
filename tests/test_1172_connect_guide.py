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
LANDING = (SRC / "landing.html").read_text(encoding="utf-8")
JSONLD_SK = (SRC / "landing_sk.jsonld").read_text(encoding="utf-8")
DASH_HTML = (SRC / "dashboard.html").read_text(encoding="utf-8")
DASH_JS = (SRC / "dashboard.js").read_text(encoding="utf-8")


def _block(html: str, start: str, end: str) -> str:
    i = html.index(start)
    return html[i : html.index(end, i)]


CONNECT = _block(LANDING, 'id="connect"', 'id="trust"')
MODAL = _block(DASH_HTML, 'id="share-overlay"', "share-token-box")


def _req(path: str) -> Request:
    return Request({"type": "http", "method": "GET", "path": path, "headers": []})


async def _llms() -> tuple[str, str]:
    en = (await server.llms_txt(_req("/llms.txt"))).body.decode()
    sk = (await server.llms_sk_txt(_req("/llms-sk.txt"))).body.decode()
    return en, sk


def _faq_answers() -> list[str]:
    """The connect FAQ answer in every form: EN JSON-LD, visible data-en/data-sk, SK JSON-LD."""
    out = []
    for raw in re.findall(
        r'<script type="application/ld\+json">(.*?)</script>', LANDING, flags=re.S
    ) + [JSONLD_SK]:
        data = json.loads(raw)
        for item in data if isinstance(data, list) else [data]:
            for q in item.get("mainEntity", []) if isinstance(item, dict) else []:
                if "Claude" in q.get("name", "") and "ChatGPT" in q.get("name", ""):
                    out.append(q["acceptedAnswer"]["text"])
    m = re.search(
        r'<h4 data-sk="Ako prepojím[^"]*"[^>]*>.*?<p data-sk="([^"]*)" data-en="([^"]*)"',
        LANDING,
        flags=re.S,
    )
    assert m, "visible connect FAQ not found"
    out += [m.group(1), m.group(2)]
    return out


def test_claude_code_command_is_the_same_everywhere():
    assert (
        cg.CLAUDE_CODE_CMD == "claude mcp add --transport http oncofiles https://oncofiles.com/mcp"
    )
    assert f"<code>{cg.CLAUDE_CODE_CMD}</code>" in CONNECT
    assert "'claude mcp add --transport http oncofiles ' + MCP_URL" in DASH_JS
    for answer in _faq_answers():
        assert cg.CLAUDE_CODE_CMD in answer


def test_claude_ai_and_chatgpt_paths_match_the_dashboard_modal():
    # the modal is the reference (#1181); the module states what it says
    for lang in ("en", "sk"):
        assert cg.CLAUDE_AI_PATH[lang] in MODAL
        assert cg.CHATGPT_PATH[lang] in MODAL
    assert cg.CLAUDE_AI_BUTTON in MODAL and cg.CHATGPT_TOGGLE in MODAL
    # the landing #connect section and every FAQ answer repeat them
    for lang in ("en", "sk"):
        assert cg.CLAUDE_AI_PATH[lang] in CONNECT
        assert cg.CHATGPT_PATH[lang] in CONNECT
    answers = _faq_answers()
    assert len(answers) == 4  # EN JSON-LD, SK JSON-LD, visible SK + EN
    for answer in answers:
        lang = "sk" if "otvorte" in answer else "en"
        assert cg.CLAUDE_AI_PATH[lang] in answer
        assert cg.CHATGPT_PATH[lang] in answer
        assert cg.CLAUDE_AI_BUTTON in answer and cg.CHATGPT_TOGGLE in answer


async def test_llms_texts_render_the_shared_guide():
    en, sk = await _llms()
    for line in cg.llms_lines("en"):
        assert line in en
    for line in cg.llms_lines("sk"):
        assert line in sk
    assert cg.CLAUDE_CODE_CMD in en and cg.CHATGPT_PATH["en"] in en
    assert cg.CHATGPT_PATH["sk"] in sk
    # #1591: the Slovak file names the Slovak connector address and command
    assert cg.SK_CLAUDE_CODE_CMD == (
        "claude mcp add --transport http zdravomat https://zdravomat.sk/mcp"
    )
    assert cg.SK_CLAUDE_CODE_CMD in sk and cg.CLAUDE_CODE_CMD not in sk
    assert f"Adresa konektora (streamable-http): {cg.SK_MCP_URL}" in sk
    assert f"Remote MCP server URL\n  {cg.SK_MCP_URL}," in sk


async def test_llms_texts_do_not_contradict_themselves_about_chatgpt():
    """#1591: the files said ChatGPT is coming soon and then listed it among
    the clients that sign in today. The ChatGPT steps are labelled as planned,
    after the working clients."""
    en, sk = await _llms()
    assert "ChatGPT and Gemini CLI are marked coming soon" in en
    assert "Claude.ai and Claude Code sign in with Google" in en
    assert "Claude.ai, ChatGPT and Claude Code sign in" not in en
    assert "- ChatGPT (coming soon, the connection is not re-verified yet; planned steps):" in en
    assert en.index("- Claude Code:") < en.index("- ChatGPT (coming soon")
    assert "Claude.ai a Claude Code sa prihlasujú cez Google" in sk
    assert "Claude.ai, ChatGPT a Claude Code" not in sk
    assert "- ChatGPT (pripravujeme, spojenie sme ešte znova neoverili; plánovaný postup):" in sk
    assert not re.search(r"^- ChatGPT:", en + sk, flags=re.M)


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
        "landing_sk.jsonld": JSONLD_SK,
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

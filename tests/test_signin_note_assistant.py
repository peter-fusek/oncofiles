"""The MCP sign-in step names the connecting assistant neutrally.

ChatGPT is "coming soon" on every public surface (#1591), so the session-less
sign-in step of the MCP OAuth flow (``/dashboard?next=/authorize…``) and the
``/authorize`` refusal must not present it as a working connector.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "oncofiles"

SK = (
    "Prihláste sa, aby sa váš AI asistent (napríklad Claude) prepojil s vaším účtom. "
    "Potom sa vrátite späť automaticky."
)
EN = (
    "Sign in so your AI assistant (for example Claude) is linked to your account. "
    "You will then return automatically."
)


def _note() -> str:
    html = (SRC / "dashboard.html").read_text(encoding="utf-8")
    match = re.search(r'<p id="auth-connect-note"[^>]*>.*?</p>', html, re.S)
    assert match, "sign-in note missing"
    return match.group(0)


def test_sign_in_note_names_the_assistant_neutrally():
    note = _note()
    assert f'data-sk="{SK}"' in note
    assert f'data-en="{EN}"' in note
    assert f">{EN}</p>" in note
    assert "ChatGPT" not in note


def test_authorize_refusal_does_not_present_chatgpt_as_working():
    from oncofiles.server import _send_authorize_refusal

    for sk in (False, True):
        sent: list[dict] = []

        async def send(message, sent=sent):
            sent.append(message)

        asyncio.run(_send_authorize_refusal(send, "test_code", sk=sk))
        body = b"".join(m.get("body", b"") for m in sent).decode("utf-8")
        assert "test_code" in body
        assert "ChatGPT" not in body
        assert "Claude.ai" in body


def _html() -> str:
    return (SRC / "dashboard.html").read_text(encoding="utf-8")


def test_connect_modal_shows_chatgpt_only_as_coming_soon():
    html = _html()
    tab = re.search(
        r'<button class="share-tab"[^>]*switchShareTab\|chatgpt[^>]*>[^<]*</button>', html
    )
    assert tab, "ChatGPT tab missing"
    assert 'data-en="ChatGPT (coming soon)"' in tab.group(0)
    assert 'data-sk="ChatGPT (pripravujeme)"' in tab.group(0)
    body = html[html.index('id="share-tab-chatgpt"') : html.index('id="share-tab-claude-desktop"')]
    assert "<ol" not in body and "Developer mode" not in body and "<img" not in body
    assert "does not work with Oncofiles yet" in body


def test_assistants_card_does_not_name_chatgpt():
    html = _html()
    start = html.index('id="assistants-card"')
    card = html[start : html.index("</section>", start)]
    assert "ChatGPT" not in card
    assert "nielen pre tohto pacienta" in card and "nie len" not in card

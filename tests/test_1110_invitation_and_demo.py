"""#1110 (external UX review): say "by invitation" before every sign-in action
while onboarding is not open; an unverified demo value shows its own reason;
/demo/assistant states the same document count as /demo."""

from __future__ import annotations

import re
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "oncofiles"
LANDING = (SRC / "landing.html").read_text(encoding="utf-8")
DASH_HTML = (SRC / "dashboard.html").read_text(encoding="utf-8")
DASH_JS = (SRC / "dashboard.js").read_text(encoding="utf-8")
DEMO_JS = (SRC / "demo.js").read_text(encoding="utf-8")

# The one contact link the landing already had (#join closed note); no new address.
MAILTO = re.search(r'<p class="trial-note" data-when="closed">.*?href="(mailto:[^"]+)"', LANDING)
assert MAILTO
MAILTO = MAILTO.group(1)


def _closed_tags() -> list[str]:
    return re.findall(r'<[a-z0-9]+\b[^>]*\sdata-when="closed"[^>]*>', LANDING)


def _closed_note_after(anchor: str, window: int = 2500) -> str:
    """The first data-when="closed" element after ``anchor`` (within ``window``)."""
    at = LANDING.index(anchor)
    pattern = r'<(p|a)\b[^>]*\sdata-when="closed"[^>]*>.*?</\1>'
    m = re.search(pattern, LANDING[at : at + window], re.S)
    assert m, anchor
    return m.group(0)


def test_every_closed_note_is_visible_by_default_and_uses_the_existing_mailto():
    tags = _closed_tags()
    assert len(tags) == 6
    assert not any(" hidden" in t for t in tags)
    mailtos = set(re.findall(r'href="(mailto:[^"]+)"', LANDING))
    assert mailtos == {MAILTO}


def test_nav_sign_in_has_a_compact_invitation_hint():
    nav = LANDING[LANDING.index('<nav class="top"') : LANDING.index("</nav>")]
    sign = nav.index('<a class="nav-signin"')
    hint = re.search(r'<a class="nav-invite"[^>]*>[^<]*</a>', nav[sign:])
    assert hint
    tag = hint.group(0)
    assert f'href="{MAILTO}"' in tag and 'data-when="closed"' in tag
    assert 'data-sk="na pozvanie" data-en="by invitation"' in tag
    assert 'data-en-title="Using your own documents is by invitation for now. Write to us."' in tag
    # it stays inside the disclosure panel, so narrow screens get it in the menu
    panel = nav[nav.index('id="nav-links"') : nav.index("</div>")]
    assert 'class="nav-invite"' in panel


def test_connect_faq_and_footer_sign_in_carry_the_note_with_demo_link():
    places = {
        "#connect step 1": (
            'data-en="Sign in with Google and pick the Google Drive folder'
            ' that already holds your documents."'
        ),
        "FAQ how do I start": 'data-en="How do I start with my own documents?"',
    }
    for name, anchor in places.items():
        note = _closed_note_after(anchor)
        assert 'data-en="Using your own documents is by invitation for now."' in note, name
        assert f'href="{MAILTO}"' in note and 'data-en="Write to us"' in note, name
        assert 'href="/demo"' in note, name
    footer = LANDING[LANDING.index("<footer") :]
    sign = footer.index('<a href="/dashboard" data-sk="Prihlásiť sa" data-en="Sign in">')
    hint = re.search(r'<a class="foot-invite"[^>]*>', footer[sign:])
    assert hint and 'data-when="closed"' in hint.group(0) and f'href="{MAILTO}"' in hint.group(0)


def test_closed_notes_are_bilingual():
    for m in re.finditer(r'<(p|a)\b[^>]*\sdata-when="closed"[^>]*>.*?</\1>', LANDING, re.S):
        block = m.group(0)
        assert len(re.findall(r"\sdata-sk=", block)) == len(re.findall(r"\sdata-en=", block)) > 0


def test_dashboard_sign_in_gate_says_by_invitation_before_the_button():
    start = DASH_HTML.index('<div id="auth-gate"')
    gate = DASH_HTML[start : DASH_HTML.index("<!-- Demo showcase -->")]
    assert gate.index('id="g_id_signin"') < gate.index('id="auth-invite-note"')
    note = re.search(r'<p id="auth-invite-note".*?</p>', gate, re.S).group(0)
    assert 'style="display:none"' in note  # never flashes on an open deployment
    assert 'data-en="Using your own documents is by invitation for now."' in note
    assert f'href="{MAILTO}"' in note and 'href="/demo"' in note
    assert len(re.findall(r"\sdata-sk=", note)) == len(re.findall(r"\sdata-en=", note))
    assert "on" + "click" not in note
    # the auth gate is app-only (the demo has no sign-in screen)
    before = DASH_HTML[: DASH_HTML.index('<div id="auth-gate"')]
    assert before.rindex("<!--app-only-->") > before.rindex("<!--/app-only-->")


def test_dashboard_gate_reads_the_public_config_and_fails_closed():
    fn = DASH_JS[DASH_JS.index("function loadGateInviteNote") :]
    fn = fn[: fn.index("\n    }\n") + 6]
    assert "fetch('/api/public-config'" in fn
    assert "cfg.onboarding_mode === 'open'" in fn
    assert ".catch(function() { note.style.display = 'block'; });" in fn
    assert "innerHTML" not in fn
    init = DASH_JS[DASH_JS.index("function initGoogleSignIn") :]
    assert "loadGateInviteNote();" in init[:300]


def test_demo_unverified_value_shows_its_own_reason():
    # no fallback from an unverified value to the machine-verified text
    assert "STATE_NOTE.machine)" not in DEMO_JS
    assert "noteKey(hit.p)" in DEMO_JS and "seriesName(hit.s) + ': '" in DEMO_JS
    assert "if (v.p.state === 'unverified') st.appendChild(el('span', 'st-why'" in DEMO_JS
    fn = DEMO_JS[DEMO_JS.index("function noteKey") :]
    fn = fn[: fn.index("\n  }\n")]
    assert "'unverified'" in fn and "p.note" in fn


async def test_demo_unverified_points_carry_a_reason_the_page_knows():
    from oncofiles import server

    payload = server._demo_payload()
    unverified = [p for s in payload["series"] for p in s["points"] if p["state"] == "unverified"]
    assert unverified
    for p in unverified:
        assert p["note"] and f"{p['note']}: [" in DEMO_JS  # STATE_NOTE and STATE_REASON entries
        assert p["date"] >= "2027-01-01"


async def test_demo_document_count_matches_the_dashboard_demo():
    from oncofiles import server

    payload = server._demo_payload()
    total = payload["dashboard"]["documents"]["summary"]["total"]
    assert total == len(payload["dashboard"]["documents"]["documents"])
    assert total > len(payload["documents"])
    # the assistant page derives its count from that summary, not from its own list
    assert "data.dashboard.documents.summary" in DEMO_JS
    assert "docTotal + ' dokumentov" in DEMO_JS and "docTotal + ' documents" in DEMO_JS
    assert "docs.length + ' dokumentov" not in DEMO_JS

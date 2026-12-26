"""#1110 (external UX review; maintainer decision 2026-12-03: onboarding is open).

The static HTML of the landing and the dashboard never says "by invitation":
readers and AI fetchers that flatten the HTML took the hidden closed-state text
as the current state. The closed state is the rollback switch only, and its text
is written in by the page script from the config. Also: an unverified demo value
shows its own reason, and /demo/assistant states the same document count as /demo.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "oncofiles"
from tests import site_source  # noqa: E402  (landing-v2: the shipped site)

LANDING = site_source.landing()
DASH_HTML = (SRC / "dashboard.html").read_text(encoding="utf-8")
DASH_JS = (SRC / "dashboard.js").read_text(encoding="utf-8")
DEMO_JS = (SRC / "demo.js").read_text(encoding="utf-8")

PAGES = {"landing.html": LANDING, "dashboard.html": DASH_HTML}
INVITE_WORDS = ("invitation", "pozvan", "pozvánk")


def _visible_text(html: str) -> str:
    """The text a flattening reader sees: no script/style blocks, no comments,
    no tags (so no attributes)."""
    html = re.sub(r"<script\b.*?</script\b[^>]*>", " ", html, flags=re.S | re.I)
    html = re.sub(r"<style\b.*?</style\b[^>]*>", " ", html, flags=re.S | re.I)
    html = re.sub(r"<!--.*?--!?>", " ", html, flags=re.S)
    return re.sub(r"<[^>]*>", " ", html)


def _landing_script() -> str:
    return LANDING[LANDING.rindex("<script>") :]


# ── no invitation wording in the static HTML ──────────────────────────────


@pytest.mark.parametrize("name", PAGES)
def test_static_text_never_says_invitation(name):
    text = _visible_text(PAGES[name]).lower()
    for word in INVITE_WORDS:
        assert word not in text, (name, word)


@pytest.mark.parametrize("name", PAGES)
def test_no_html_comment_says_invitation(name):
    for comment in re.findall(r"<!--(.*?)-->", PAGES[name], flags=re.S):
        low = comment.lower()
        assert "invitation" not in low and "pozvan" not in low, (name, comment[:80])


# ── landing: open by default, closed state only from the config ───────────


def test_open_elements_carry_no_hidden_and_closed_lines_are_empty():
    opens = re.findall(r'<[a-z0-9]+\b[^>]*\sdata-when="open"[^>]*>', LANDING)
    assert opens and not any(" hidden" in t for t in opens)
    closed = re.findall(r'<p\b([^>]*)\sdata-when="closed"([^>]*)>(.*?)</p>', LANDING, re.S)
    assert len(closed) == 2  # hero #top + #join
    for _before, after, inner in closed:
        assert inner == "" and " hidden" in after and "data-closed-note" in after
    # the demo CTA's static class is the open state's (the script sets it so when open)
    # landing-v2: the hero's demo link is a text link, every demo button is
    # drawn as the second action in the markup itself (no class toggling)
    for tag in re.findall(r"<a\b[^>]*\sdata-demo-cta[^>]*>", LANDING):
        assert 'class="btn btn-ghost"' in tag or 'class="text-link"' in tag or 'class="btn"' in tag
    assert "classList.toggle('btn-ghost'" not in _landing_script()


def test_landing_script_keeps_the_open_state_when_the_config_fails():
    script = _landing_script()
    trial = script[script.index("function applyTrialConfig") :]
    trial = trial[: trial.index("\n    }\n")]
    # closed only when the config ANSWERS with a mode other than open
    assert "!!cfg && typeof cfg.onboarding_mode === 'string'" in trial
    assert "cfg.onboarding_mode !== 'open'" in trial and "var open = !closed;" in trial
    # the mail path still needs the config
    assert "var mail = !!cfg && open && cfg.inbound_welcome_enabled === true" in trial
    # a failed or non-OK fetch keeps the static (open) page
    assert ".then(function (r) { return r.ok ? r.json() : null; })" in script
    assert ".catch(function () { /* keep the open state (the static page) */ });" in script
    assert "keep the closed state" not in script


def test_closed_note_is_built_from_text_nodes_with_the_existing_links():
    script = _landing_script()
    assert (
        "if (closed) document.querySelectorAll('[data-closed-note]').forEach(fillClosedNote);"
        in (script)
    )
    fill = script[script.index("function fillClosedNote") :]
    fill = fill[: fill.index("\n    }\n")]
    assert "document.createElement" in fill and "textContent" in fill
    assert "innerHTML" not in fill
    assert "setAttribute('data-sk'" in fill and "setAttribute('data-en'" in fill
    # the support alias of each brand (#1645, B2), plus the demo
    assert (
        "var SUPPORT_MAILTO = { sk: 'mailto:podpora@zdravomat.sk',"
        " en: 'mailto:support@oncofiles.com' };" in script
    )
    note = script[script.index("var CLOSED_NOTE") : script.index("function fillClosedNote")]
    assert "'support']" in note and "'/demo']" in note
    assert "'Using your own documents is by invitation for now.'" in note
    assert "'S vlastnými dokumentmi je to zatiaľ na pozvanie.'" in note
    # no other mailto in the static page than the support aliases
    assert set(re.findall(r'href="(mailto:[^"]+)"', LANDING)) <= {
        "mailto:podpora@zdravomat.sk",
        "mailto:support@oncofiles.com",
    }


# ── dashboard: the refusal overlay keeps its text in attributes only ──────


def test_onboarding_closed_overlay_has_no_inner_text_and_is_filled_before_showing():
    block = DASH_HTML[DASH_HTML.index('<div id="onboarding-closed-overlay"') :]
    block = block[: block.index('data-action="hideOnboardingClosed"')]
    for ident, tag in (
        ("onboarding-closed-title", "h2"),
        ("onboarding-closed-text", "p"),
        ("onboarding-closed-waitlist", "a"),
    ):
        m = re.search(rf'<{tag}\b[^>]*id="{ident}"[^>]*>(.*?)</{tag}>', block, re.S)
        assert m and m.group(1) == "", ident
        assert 'data-sk="' in m.group(0) and 'data-en="' in m.group(0)
    # not app-only: /demo serves the same block, so the rule holds there too
    before = DASH_HTML[: DASH_HTML.index('<div id="onboarding-closed-overlay"')]
    assert before.rfind("<!--app-only-->") < before.rfind("<!--/app-only-->")
    show = DASH_JS[DASH_JS.index("function showOnboardingClosed") :]
    show = show[: show.index("openDialog('onboarding-closed-overlay')")]
    for ident in (
        "onboarding-closed-title",
        "onboarding-closed-text",
        "onboarding-closed-waitlist",
    ):
        assert f"'{ident}'" in show
    assert "setI18n(el, el.getAttribute('data-sk'), el.getAttribute('data-en'))" in show
    # applyDashLang fills every [data-sk][data-en] element on load as well
    assert "\n    // Apply language on load\n    applyDashLang();" in DASH_JS


def test_no_pre_sign_in_invitation_note_on_the_gate():
    assert "auth-invite-note" not in DASH_HTML and "loadGateInviteNote" not in DASH_JS


# ── demo: an unverified value shows its own reason ────────────────────────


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


# ── demo: one document count ──────────────────────────────────────────────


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

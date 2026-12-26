"""#1591: public surfaces say only what is live.

* The landing and ``/demo/assistant`` templates print no "coming soon" label
  for a verified client (a crawler or text reader without JavaScript and CSS
  read Claude as unavailable); unverified clients keep theirs. The verified
  client is the tab the assistant demo opens on.
* The public ``/demo`` shows an optional card only while its production
  switch is on (environment only, no database).
* Invented demo labels have English twins; the demo pages' meta description
  has an English twin.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from oncofiles import config, demo_dashboard, site_lang

SRC = Path(__file__).resolve().parents[1] / "src" / "oncofiles"
from tests import site_source  # noqa: E402  (landing-v2: the shipped site)

LANDING = site_source.landing()
DEMO_HTML = (SRC / "demo.html").read_text(encoding="utf-8")
JS = (SRC / "dashboard.js").read_text(encoding="utf-8")

SOON = ("coming soon", "pripravujeme")


# ── verified clients carry no "coming soon" in the static markup ──────────────


def _frames(html: str) -> dict[str, tuple[str, str]]:
    """client → (verified flag, the frame's markup up to the next frame)."""
    starts = list(re.finditer(r'<div class="cw [^"]*" id="(chat-[a-z]+)"[^>]*>', html))
    out = {}
    for i, m in enumerate(starts):
        end = starts[i + 1].start() if i + 1 < len(starts) else html.index("</section>", m.end())
        client = re.search(r'data-client="([^"]+)"', m.group(0)).group(1)
        flag = re.search(r'data-verified="([^"]+)"', m.group(0)).group(1)
        out[client] = (flag, m.group(1), html[m.start() : end])
    return out


def _tab(html: str, frame_id: str) -> str:
    return re.search(rf'<button [^>]*aria-controls="{frame_id}"[^>]*>.*?</button>', html).group(0)


def _client_ref(html: str, client: str) -> str | None:
    m = re.search(rf'<div [^>]*data-client-ref="{client}"[^>]*>.*?</div>', html, flags=re.S)
    return m.group(0) if m else None


def _check_labels(html: str, *, refs: bool, clients=("claude", "chatgpt", "gemini-cli")) -> None:
    frames = _frames(html)
    assert set(frames) == set(clients)
    assert frames["claude"][0] == "true"
    for client, (flag, frame_id, frame) in frames.items():
        parts = [frame]
        tab = re.search(rf'<button [^>]*aria-controls="{frame_id}"[^>]*>.*?</button>', html)
        if tab:
            parts.append(tab.group(0))
        if refs and _client_ref(html, client):
            parts.append(_client_ref(html, client))
        for part in parts:
            labelled = 'class="soon"' in part
            assert labelled == (flag != "true"), (client, flag, part[:120])
            if flag == "true":
                text = re.sub(r"<[^>]+>", " ", part).lower()
                assert not any(word in text for word in SOON), (client, part[:120])
                assert not any(f'="{word}"' in part for word in SOON), client


def test_templates_print_no_coming_soon_for_a_verified_client():
    # landing-v2: only the Claude frame survives, on /ask (ChatGPT and Gemini
    # mocks are gone); the home page names ChatGPT with its "coming soon" chip
    ask = site_source.page("ask")
    _check_labels(ask, refs=True, clients=("claude",))
    assert _client_ref(ask, "claude") and "<h3>Claude.ai</h3>" in _client_ref(ask, "claude")
    chip = re.search(r'<p class="soon-line" data-client-ref="chatgpt"[^>]*>.*?</p>', LANDING, re.S)
    assert chip and 'class="soon"' in chip.group(0) and 'data-verified="false"' in chip.group(0)
    assert "Gemini" not in site_source.everything()
    _check_labels(DEMO_HTML, refs=False)


@pytest.mark.parametrize("host,lang", [("oncofiles.com", "en"), ("zdravomat.sk", "sk")])
@pytest.mark.parametrize("path,template", [("/ask", "ask"), ("/demo/assistant", "demo.html")])
def test_rendered_pages_on_both_hosts_say_the_same(monkeypatch, host, lang, path, template):
    monkeypatch.setattr(config, "SK_SITE_URL", "https://zdravomat.sk")
    if lang == "sk" and path == "/ask":
        path = "/pytajte-sa"
    action = site_lang.resolve("GET", host, path, "")
    assert action.kind == "serve" and action.lang == lang
    src = (
        site_source.page("ask")
        if template == "ask"
        else (SRC / template).read_text(encoding="utf-8")
    )
    html = site_lang.render_page(src, action)
    if template == "ask":
        _check_labels(html, refs=True, clients=("claude",))
        home = site_lang.render_page(LANDING, site_lang.resolve("GET", host, "/", ""))
        word = "coming soon" if lang == "en" else "pripravujeme"
        assert f'data-en="coming soon">{word}</span>' in home
        return
    _check_labels(html, refs=False)
    word = "coming soon" if lang == "en" else "pripravujeme"
    assert f">{word}</span>" in _tab(html, "chat-gpt")


def test_the_assistant_demo_opens_on_the_verified_client():
    frames = _frames(DEMO_HTML)
    for client, (flag, frame_id, frame) in frames.items():
        tab = _tab(DEMO_HTML, frame_id)
        head = frame[: frame.index(">") + 1]
        shown = flag == "true"
        assert ('aria-selected="true"' in tab) == shown, client
        assert (" hidden>" in head) != shown, client
    tabs = re.findall(r'role="tab" id="(tab-[a-z]+)"', DEMO_HTML)
    assert tabs[0] == "tab-claude"


def test_demo_pages_have_an_english_description():
    for name in ("demo.html", "demo_head.html"):
        tag = re.search(r'<meta name="description"[^>]*>', (SRC / name).read_text("utf-8")).group(0)
        sk = re.search(r'data-sk="([^"]+)"', tag).group(1)
        en = re.search(r'data-en="([^"]+)"', tag).group(1)
        assert sk == re.search(r'content="([^"]+)"', tag).group(1)
        assert "Zdravomat" in sk and "Oncofiles" in en and "Zdravomat" not in en
        assert en.endswith("No sign-in, no real data.")


async def test_the_english_demo_serves_the_english_description(monkeypatch):
    monkeypatch.setattr(config, "SK_SITE_URL", "https://zdravomat.sk")
    from oncofiles import server

    for path, html in (
        ("/demo", server._load_demo_dashboard_html()),
        ("/demo/assistant", DEMO_HTML),
    ):
        for host, brand in (("oncofiles.com", "Oncofiles"), ("zdravomat.sk", "Zdravomat")):
            page = site_lang.render_page(html, site_lang.resolve("GET", host, path, ""))
            tag = re.search(r'<meta name="description"[^>]*>', page).group(0)
            assert brand in re.search(r'content="([^"]+)"', tag).group(1), (path, host)


# ── /demo follows the production switches ──────────────────────────────────


OFF = {
    "members": {"enabled": False},
    "public_links": {"enabled": False},
    "builder_keys": {"enabled": False},
    "gmail_labels": None,
    "calendar_calendars": {"enabled": False},
    "genetics": {"available": False},
    "health_facts_pending": None,
}
ENVS = (
    "SHARING_ENABLED",
    "PUBLIC_LINKS_ENABLED",
    "BUILDER_KEYS_ENABLED",
    "DTC_GENETICS_ENABLED",
    "DTC_GENETICS_ALLOWED_PATIENTS",
    "HEALTH_FACTS_ENABLED",
    "HEALTH_FACTS_ALLOWED_EMAILS",
)


@pytest.fixture
def all_off(monkeypatch):
    for name in ENVS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOLDING_STORE_SECRET", "synthetic-holding-secret-1591")
    monkeypatch.setattr(config, "GMAIL_CALENDAR_ENABLED", False)
    return monkeypatch


def test_every_optional_card_is_off_while_its_switch_is_off(all_off):
    assert demo_dashboard.live_features() == dict.fromkeys(demo_dashboard.FEATURES, False)
    built = demo_dashboard.build([], "0")
    for key, shape in OFF.items():
        assert built[key] == shape, key
    # what is live in production stays
    assert built["apple_health"]["enabled"] is True
    assert built["artifacts"]["enabled"] is True
    assert built["connected_assistants"]["grants"]
    assert built["inbound_address"]["enabled"] is True
    assert built["patients"]["chat_enabled"] is True
    assert "withings_patients" not in built["patients"]
    assert "genetics_patients" not in built["patients"]


def _turn_on(mp, feature: str) -> None:
    if feature == "sharing":
        mp.setenv("SHARING_ENABLED", "true")
    elif feature == "public_links":
        mp.setenv("PUBLIC_LINKS_ENABLED", "true")
    elif feature == "builder_keys":
        mp.setenv("BUILDER_KEYS_ENABLED", "true")
    elif feature == "gmail_calendar":
        mp.setattr(config, "GMAIL_CALENDAR_ENABLED", True)
    elif feature == "genetics":
        mp.setenv("DTC_GENETICS_ENABLED", "true")
        mp.setenv("DTC_GENETICS_ALLOWED_PATIENTS", demo_dashboard.DEMO_SLUG)
    elif feature == "health_facts":
        mp.setenv("HEALTH_FACTS_ENABLED", "true")


CARDS = {
    "sharing": ("members",),
    "public_links": ("public_links",),
    "builder_keys": ("builder_keys",),
    "gmail_calendar": ("gmail_labels", "calendar_calendars"),
    "genetics": ("genetics",),
    "health_facts": ("health_facts_pending",),
}


@pytest.mark.parametrize("feature", demo_dashboard.FEATURES)
def test_each_switch_turns_on_only_its_own_card(all_off, feature):
    _turn_on(all_off, feature)
    live = demo_dashboard.live_features()
    assert live == {name: name == feature for name in demo_dashboard.FEATURES}
    built = demo_dashboard.build([], "0")
    for name, keys in CARDS.items():
        for key in keys:
            assert (built[key] != OFF[key]) == (name == feature), (feature, key)


def test_a_feature_limited_to_listed_accounts_or_patients_is_not_public(all_off):
    # health facts from chats: on, but only for listed accounts
    all_off.setenv("HEALTH_FACTS_ENABLED", "true")
    all_off.setenv("HEALTH_FACTS_ALLOWED_EMAILS", "owner@example.com")
    # consumer DNA tests: on, but the demo patient is not on the list
    all_off.setenv("DTC_GENETICS_ENABLED", "true")
    all_off.setenv("DTC_GENETICS_ALLOWED_PATIENTS", "someone-else")
    live = demo_dashboard.live_features()
    assert live["health_facts"] is False and live["genetics"] is False
    # the key secret is part of the sharing / links switches, as in the routes
    all_off.setenv("SHARING_ENABLED", "true")
    all_off.setenv("PUBLIC_LINKS_ENABLED", "true")
    all_off.delenv("HOLDING_STORE_SECRET")
    live = demo_dashboard.live_features()
    assert live["sharing"] is False and live["public_links"] is False


def test_explicit_features_never_read_the_environment(all_off):
    on = demo_dashboard.build([], "0", features=demo_dashboard.ALL_FEATURES_ON)
    for key, shape in OFF.items():
        assert on[key] != shape, key
    off = demo_dashboard.build([], "0", features={})
    assert all(off[key] == shape for key, shape in OFF.items())


async def test_the_served_demo_payload_follows_the_switches(all_off):
    from starlette.requests import Request

    from oncofiles import server

    req = Request({"type": "http", "method": "GET", "path": "/api/demo-data", "headers": []})
    dash = json.loads((await server.api_demo_data(req)).body)["dashboard"]
    for key, shape in OFF.items():
        assert dash[key] == shape, key
    all_off.setenv("BUILDER_KEYS_ENABLED", "true")
    dash = json.loads((await server.api_demo_data(req)).body)["dashboard"]
    assert dash["builder_keys"]["enabled"] is True and dash["members"] == {"enabled": False}


def test_live_features_reads_no_database_or_google_client():
    """``/api/demo-data`` stays a constant-cost public route: the switches are
    read from the environment / config, never through a module that holds a
    Google client (the unauth cost lock covers the import graph)."""
    src = (SRC / "demo_dashboard.py").read_text(encoding="utf-8")
    body = src[src.index("def live_features(") : src.index("def _cite(")]
    code = "\n".join(line for line in body.splitlines() if not line.strip().startswith("#"))
    assert "calendar_import" not in code and "await" not in code
    assert "config.gmail_calendar_enabled()" in code


# ── invented labels have English twins ──────────────────────────────────────


def test_every_invented_label_has_an_english_twin():
    built = demo_dashboard.build([], "0", features=demo_dashboard.ALL_FEATURES_ON)
    assert built["text_en"] == demo_dashboard.TEXT_EN
    labels = [a["title"] for a in built["artifacts"]["artifacts"]]
    labels += [g["client_name"] for g in built["connected_assistants"]["grants"]]
    labels += [k["label"] for k in built["builder_keys"]["keys"]]
    labels += [link["label"] for link in built["public_links"]["links"]]
    labels += [lb["name"] for lb in built["gmail_labels"]["labels"]]
    labels += [c["name"] for c in built["calendar_calendars"]["calendars"]]
    for label in labels:
        if label and label != "Claude":
            assert label in demo_dashboard.TEXT_EN, label
    for sk, en in demo_dashboard.TEXT_EN.items():
        assert sk in labels and en and en != sk
        assert "ukážka" not in en.lower()


def _js_fn(name: str) -> str:
    m = re.search(rf"\n    (?:async )?function {name}\(", JS)
    assert m, name
    end = re.compile(r"\n    (?:async )?function \w+\(|\n    // ── ").search(JS, m.end())
    return JS[m.start() : end.start()]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_demo_en_translates_only_in_the_demo():
    script = f"""
var DEMO = true;
var demoData = {{ dashboard: {{ text_en: {json.dumps(demo_dashboard.TEXT_EN)} }} }};
{_js_fn("demoEn")}
var out = [demoEn('Zdravie'), demoEn('onkológ (ukážka)'), demoEn('My own label'), demoEn(null),
  demoEn('toString')];
DEMO = false;
out.push(demoEn('Zdravie'));
console.log(JSON.stringify(out));
"""
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout) == [
        "Health",
        "oncologist (demo)",
        "My own label",
        "",
        "toString",
        "Zdravie",
    ]


def test_demo_labels_are_rendered_in_both_languages():
    for call in (
        "setI18n(anchor, String(a.title || ''), demoEn(a.title));",
        "setI18n(name, String(a.title || ''), demoEn(a.title));",
        "demoEn(g.client_name)",
        "setI18n(name, l.label || '–', demoEn(l.label || '–'));",
        "demoEn(k.label || '–')",
    ):
        assert call in JS, call


def test_slovak_dashboard_text_names_zdravomat():
    html = (SRC / "dashboard.html").read_text(encoding="utf-8")
    # the two approved exceptions, both of which explain the English name:
    # the oncofiles.com domain of the document address (#1645 U-053) and the
    # listing in the Claude directory, which is under Oncofiles (U-054)
    explained = 'data-sk="Adresa končí na oncofiles.com: Oncofiles je anglický názov Zdravomatu."'
    assert html.count(explained) == 1
    listed = 'data-sk="Najrýchlejšie: otvorte Oncofiles (anglický názov Zdravomatu) v adresári '
    assert html.count(listed) == 1
    rest = html.replace(explained, "").replace(listed, "")
    assert not re.findall(r'data-sk="[^"]*Oncofiles[^"]*"', rest)
    assert "Oncofiles cviky" not in (SRC / "demo_data.py").read_text(encoding="utf-8")

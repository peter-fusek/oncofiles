"""The welcome's two pictures from our own site (unslop U-010: at most two,
below the action block).

Every picture URL in a mail is on the fixed allowlist and is actually served
(route test), the same for every recipient (no query, no per-recipient part),
with alt text in the mail's language; the text part keeps both steps. The
dashboard chat picture (a crop of the /demo chat) appears only when the chat
is open to the recipient (``MailContext.chat``), else a Claude conversation.
Synthetic only (invented addresses, 2031+); no network.
"""

from __future__ import annotations

import re
import struct
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from oncofiles import lifecycle_mail, mail_assets, server

IMG = re.compile(r'<img src="([^"]+)" width="(\d+)" alt="([^"]*)"')
MAX_TOTAL_BYTES = 600_000  # all five step pictures at twice the shown size (retina)


@pytest.fixture(autouse=True)
def _site(monkeypatch):
    monkeypatch.setattr("oncofiles.config.SK_SITE_URL", "")


def _client() -> TestClient:
    app = Starlette(routes=[Route("/mail-assets/{name}", server.mail_asset)])
    return TestClient(app)


def _welcome(lang: str, **ctx):
    c = lifecycle_mail.MailContext(recipient="jana.visual@example.test", **ctx)
    return lifecycle_mail.render("welcome", lang, c)


@pytest.mark.parametrize("chat", [False, True])
@pytest.mark.parametrize("lang", ["sk", "en"])
@pytest.mark.parametrize("sk_site", ["", "https://zdravomat.sk"])
def test_every_image_is_allowlisted_served_and_small(lang, sk_site, chat, monkeypatch):
    monkeypatch.setattr("oncofiles.config.SK_SITE_URL", sk_site)
    mail = _welcome(lang, chat=chat)
    pics = IMG.findall(mail.html)
    assert len(pics) == 2  # U-010: at most two pictures
    assert any("/step-chat-" in u for u, *_ in pics) is chat
    assert any("/step-ask-" in u for u, *_ in pics) is not chat
    assert any("/step-values-" in u for u, *_ in pics)
    host = "https://zdravomat.sk" if (lang == "sk" and sk_site) else "https://oncofiles.com"
    client = _client()
    total = 0
    for url, width, alt in pics:
        assert url.startswith(host + mail_assets.ROUTE) and "?" not in url and "#" not in url
        name = url.rpartition("/")[2]
        assert name in mail_assets.MAIL_IMAGES and name.endswith(f"-{lang}.jpg")
        assert int(width) <= 600 and len(alt) > 20
        resp = client.get(mail_assets.ROUTE + name)
        assert resp.status_code == 200 and resp.headers["content-type"] == "image/jpeg"
        assert resp.content[:3] == b"\xff\xd8\xff"  # a JPEG
        total += len(resp.content)
    assert total < MAX_TOTAL_BYTES


def test_route_refuses_everything_off_the_allowlist():
    client = _client()
    for name in ("step-ask-de.jpg", "..%2Fserver.py", "mail_assets.py", "x.png", ""):
        assert client.get(mail_assets.ROUTE + name).status_code == 404


LOGO = re.compile(r'<img src="([^"]+)" alt="([^"]*)" width="(\d+)" height="(\d+)"')


@pytest.mark.parametrize("kind", lifecycle_mail.KINDS)
@pytest.mark.parametrize("lang", ["sk", "en"])
@pytest.mark.parametrize("sk_site", ["", "https://zdravomat.sk"])
def test_every_mail_carries_its_wordmark_picture(kind, lang, sk_site, monkeypatch):
    monkeypatch.setattr("oncofiles.config.SK_SITE_URL", sk_site)
    mail = lifecycle_mail.render(kind, lang, lifecycle_mail.PREVIEW_CONTEXT)
    [(url, alt, width, height)] = LOGO.findall(mail.html)
    host = "https://zdravomat.sk" if (lang == "sk" and sk_site) else "https://oncofiles.com"
    assert url == f"{host}{mail_assets.ROUTE}logo-{lang}.png"
    assert alt == f"{lifecycle_mail.LOGO[lang]}."  # blocked images still show the name
    assert (int(width), int(height)) == mail_assets.LOGO_SIZE[lang]
    resp = _client().get(mail_assets.ROUTE + f"logo-{lang}.png")
    assert resp.status_code == 200 and resp.headers["content-type"] == "image/png"
    assert resp.content[:8] == b"\x89PNG\r\n\x1a\n"
    # drawn at twice the size the mail shows, for sharp high-density screens
    w, h = struct.unpack(">II", resp.content[16:24])
    assert (w, h) == (2 * int(width), 2 * int(height))
    assert len(resp.content) < 20_000


def test_allowlist_matches_the_files_and_sizes():
    files = {p.name for p in mail_assets.DIR.iterdir() if p.is_file()}
    assert files == set(mail_assets.MAIL_IMAGES)
    for lang in ("sk", "en"):
        size = sum(
            (mail_assets.DIR / mail_assets.name(s, lang)).stat().st_size for s in mail_assets.STEPS
        )
        assert size < MAX_TOTAL_BYTES


def test_same_urls_for_every_recipient():
    a = IMG.findall(_welcome("sk").html)
    b = IMG.findall(
        lifecycle_mail.render(
            "welcome", "sk", lifecycle_mail.MailContext(recipient="fero.visual@example.test")
        ).html
    )
    assert [u for u, *_ in a] == [u for u, *_ in b]


def test_alt_text_is_in_the_mail_language():
    sk_alts = " ".join(alt for *_, alt in IMG.findall(_welcome("sk").html))
    en_alts = " ".join(alt for *_, alt in IMG.findall(_welcome("en").html))
    assert "vymyslen" in sk_alts and "Laboratórne hodnoty" in sk_alts
    assert "invented" in en_alts and "Lab values" in en_alts


@pytest.mark.parametrize("lang", ["sk", "en"])
def test_steps_link_to_the_subpages_and_read_without_images(lang, monkeypatch):
    monkeypatch.setattr("oncofiles.config.SK_SITE_URL", "https://zdravomat.sk")
    mail = _welcome(lang)
    # U-100: the sections live on subpages since the landing-v2 split
    if lang == "sk":
        urls = (
            "https://zdravomat.sk/ako-to-funguje#provenance",
            "https://zdravomat.sk/pytajte-sa#ask",
        )
    else:
        urls = ("https://oncofiles.com/how-it-works#provenance", "https://oncofiles.com/ask#ask")
    for url in urls:
        assert url in mail.html and url in mail.text
    assert "/#" not in mail.text
    # text/plain keeps the two numbered steps with their links
    for n in (1, 2):
        assert re.search(rf"^{n}\. \S", mail.text, re.M)
    assert not re.search(r"^3\. ", mail.text, re.M)
    assert "mail-assets" not in mail.text
    # with images blocked every step still has its title, text and link
    blocked = re.sub(r"<img [^>]*>", "", mail.html)
    assert blocked.count('<table role="presentation" width="100%"') >= 2


@pytest.mark.parametrize("lang", ["sk", "en"])
def test_step_badge_and_title_sit_in_two_cells(lang):
    """U-143: a long title wraps beside the badge, never under it."""
    html = _welcome(lang).html
    assert re.search(r'<td width="28"[^>]*><span style="[^"]*">1</span></td><td style=', html)


CHAT_TITLE = {"sk": "Pýtajte sa v chate v Zdravomate", "en": "Ask in the chat in the dashboard"}
CLAUDE_TITLE = {"sk": "Pýtajte sa v Claude", "en": "Ask in Claude"}


@pytest.mark.parametrize("lang", ["sk", "en"])
def test_chat_picture_only_when_the_chat_is_open(lang):
    off, on = _welcome(lang), _welcome(lang, chat=True)
    dash = lifecycle_mail.links(lang).dashboard
    # off: no chat step, no picture of it, no example question of the chat
    for part in (off.text, off.html):
        assert CHAT_TITLE[lang] not in part and CLAUDE_TITLE[lang] in part
        assert "step-chat" not in part
        assert lifecycle_mail.CHAT_EXAMPLES[lang][0] not in part
    # on: step 2 = the dashboard chat with the dashboard link, one example above
    assert re.search(rf"^2\. {re.escape(CHAT_TITLE[lang])}$", on.text, re.M)
    for part in (on.text, on.html):
        assert CHAT_TITLE[lang] in part and CLAUDE_TITLE[lang] not in part
        assert lifecycle_mail.CHAT_EXAMPLES[lang][0] in part
    step = on.text.partition(CHAT_TITLE[lang])[2]
    assert f": {dash}" in step and "mail-assets" not in on.text
    html_step = on.html.partition(CHAT_TITLE[lang])[2]
    assert f'href="{dash}"' in html_step.replace("&amp;", "&")
    assert mail_assets.url("step-chat", lang) in on.html


def test_chat_step_alt_text_in_both_languages():
    sk = dict((u.rpartition("/")[2], a) for u, _, a in IMG.findall(_welcome("sk", chat=True).html))
    en = dict((u.rpartition("/")[2], a) for u, _, a in IMG.findall(_welcome("en", chat=True).html))
    assert "vymyslen" in sk["step-chat-sk.jpg"] and "Chat" in sk["step-chat-sk.jpg"]
    assert "invented" in en["step-chat-en.jpg"] and "chat" in en["step-chat-en.jpg"]


def test_only_the_welcome_carries_pictures():
    for kind in lifecycle_mail.KINDS:
        n = len(IMG.findall(lifecycle_mail.render(kind, "en", lifecycle_mail.PREVIEW_CONTEXT).html))
        # the welcome: two pictures (U-010); every other mail none
        assert n == (2 if kind == "welcome" else 0), kind


def test_render_script_uses_only_the_demo_pages():
    src = (Path(__file__).resolve().parent.parent / "scripts/mail_images/render.py").read_text()
    assert "invented" in src.lower() or "INVENTED" in src
    shots = re.findall(r'\("(step-[a-z]+)", "([^"]+)", "([^"]+)"', src)
    assert {stem for stem, *_ in shots} == set(mail_assets.STEPS)
    for stem, path, selector in shots:
        # U-142: the home page keeps only teasers, the sections are on subpages
        assert path in ("/dashboard", "/demo", "/how-it-works", "/ask")
        # /demo (invented patient, scripted answers) only for the chat card
        assert (path == "/demo") is (stem == "step-chat")
        if path == "/demo":
            assert selector == "#chat-card"

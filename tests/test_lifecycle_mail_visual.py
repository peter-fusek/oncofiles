"""The welcome's step-by-step guide with pictures from our own site.

Every picture URL in a mail is on the fixed allowlist and is actually served
(route test), the same for every recipient (no query, no per-recipient part),
with alt text in the mail's language; the text part keeps every step. The
dashboard chat step (a crop of the /demo chat) appears only when the chat is
open to the recipient (``MailContext.chat``). Synthetic only (invented
addresses, 2031+); no network.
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
MAX_TOTAL_BYTES = 600_000  # five pictures at twice the shown size (retina)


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
    assert len(pics) == (5 if chat else 4)
    assert any("/step-chat-" in u for u, *_ in pics) is chat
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
    assert "vymyslen" in sk_alts and "Prihlásiť" in sk_alts
    assert "invented" in en_alts and "Sign in with Google" in en_alts


@pytest.mark.parametrize("lang", ["sk", "en"])
def test_steps_link_to_the_site_sections_and_read_without_images(lang, monkeypatch):
    monkeypatch.setattr("oncofiles.config.SK_SITE_URL", "https://zdravomat.sk")
    mail = _welcome(lang)
    base = "https://zdravomat.sk" if lang == "sk" else "https://oncofiles.com"
    for anchor in ("folder", "provenance", "ask"):
        assert f"{base}/#{anchor}" in mail.html and f"{base}/#{anchor}" in mail.text
    # text/plain keeps the four numbered steps with their links
    for n in range(1, 5):
        assert re.search(rf"^{n}\. \S", mail.text, re.M)
    assert "mail-assets" not in mail.text
    # with images blocked every step still has its title, text and link
    blocked = re.sub(r"<img [^>]*>", "", mail.html)
    assert blocked.count('<table role="presentation" width="100%"') >= 4


CHAT_TITLE = {
    "sk": "Pýtajte sa priamo v Zdravomate, ChatGPT nepotrebujete",
    "en": "Ask right in Oncofiles, no ChatGPT needed",
}
OPTIONAL_TITLE = {
    "sk": "Pripojte Claude alebo ChatGPT (voliteľné, pre pokročilých)",
    "en": "Connect Claude or ChatGPT (optional, for advanced users)",
}


@pytest.mark.parametrize("lang", ["sk", "en"])
def test_chat_step_only_when_the_chat_is_open(lang):
    off, on = _welcome(lang), _welcome(lang, chat=True)
    dash = lifecycle_mail.links(lang).dashboard
    # off: today's four steps, no chat step, no picture of it, no optional label
    for part in (off.text, off.html):
        assert CHAT_TITLE[lang] not in part and OPTIONAL_TITLE[lang] not in part
        assert "step-chat" not in part
        for q in lifecycle_mail.CHAT_EXAMPLES[lang]:
            assert q not in part
    assert not re.search(r"^5\. ", off.text, re.M)
    # on: step 4 = the dashboard chat (examples + dashboard link), step 5 = optional
    assert re.search(rf"^4\. {re.escape(CHAT_TITLE[lang])}$", on.text, re.M)
    assert re.search(rf"^5\. {re.escape(OPTIONAL_TITLE[lang])}$", on.text, re.M)
    for part in (on.text, on.html):
        assert CHAT_TITLE[lang] in part and OPTIONAL_TITLE[lang] in part
        for q in lifecycle_mail.CHAT_EXAMPLES[lang]:
            assert q in part
        assert part.index(CHAT_TITLE[lang]) < part.index(OPTIONAL_TITLE[lang])

    def between(part: str) -> str:
        after_chat = part.partition(CHAT_TITLE[lang])[2]
        return after_chat.partition(OPTIONAL_TITLE[lang])[0]

    assert f": {dash}" in between(on.text) and "mail-assets" not in on.text
    html_step = between(on.html)
    assert f'href="{dash}"' in html_step.replace("&amp;", "&")
    assert mail_assets.url("step-chat", lang) in html_step
    assert len(lifecycle_mail.CHAT_EXAMPLES[lang]) in (2, 3)


def test_chat_step_alt_text_in_both_languages():
    sk = dict((u.rpartition("/")[2], a) for u, _, a in IMG.findall(_welcome("sk", chat=True).html))
    en = dict((u.rpartition("/")[2], a) for u, _, a in IMG.findall(_welcome("en", chat=True).html))
    assert "vymyslen" in sk["step-chat-sk.jpg"] and "Chat" in sk["step-chat-sk.jpg"]
    assert "invented" in en["step-chat-en.jpg"] and "chat" in en["step-chat-en.jpg"]


def test_only_the_welcome_carries_pictures():
    for kind in lifecycle_mail.KINDS:
        n = len(IMG.findall(lifecycle_mail.render(kind, "en", lifecycle_mail.PREVIEW_CONTEXT).html))
        # the preview context has the chat on: four steps + the chat step
        assert n == (5 if kind == "welcome" else 0), kind


def test_render_script_uses_only_the_demo_pages():
    src = (Path(__file__).resolve().parent.parent / "scripts/mail_images/render.py").read_text()
    assert "invented" in src.lower() or "INVENTED" in src
    shots = re.findall(r'\("(step-[a-z]+)", "([^"]+)", "([^"]+)"', src)
    assert {stem for stem, *_ in shots} == set(mail_assets.STEPS)
    for stem, path, selector in shots:
        assert path in ("/", "/dashboard", "/demo")
        # /demo (invented patient, scripted answers) only for the chat card
        assert (path == "/demo") is (stem == "step-chat")
        if path == "/demo":
            assert selector == "#chat-card"

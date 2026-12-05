"""The welcome's step-by-step guide with pictures from our own site.

Every picture URL in a mail is on the fixed allowlist and is actually served
(route test), the same for every recipient (no query, no per-recipient part),
with alt text in the mail's language; the text part keeps every step.
Synthetic only (invented addresses, 2031+); no network.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from oncofiles import lifecycle_mail, mail_assets, server

IMG = re.compile(r'<img src="([^"]+)" width="(\d+)" alt="([^"]*)"')
MAX_TOTAL_BYTES = 300_000


@pytest.fixture(autouse=True)
def _site(monkeypatch):
    monkeypatch.setattr("oncofiles.config.SK_SITE_URL", "")


def _client() -> TestClient:
    app = Starlette(routes=[Route("/mail-assets/{name}", server.mail_asset)])
    return TestClient(app)


def _welcome(lang: str, **ctx):
    c = lifecycle_mail.MailContext(recipient="jana.visual@example.test", **ctx)
    return lifecycle_mail.render("welcome", lang, c)


@pytest.mark.parametrize("lang", ["sk", "en"])
@pytest.mark.parametrize("sk_site", ["", "https://zdravomat.sk"])
def test_every_image_is_allowlisted_served_and_small(lang, sk_site, monkeypatch):
    monkeypatch.setattr("oncofiles.config.SK_SITE_URL", sk_site)
    mail = _welcome(lang)
    pics = IMG.findall(mail.html)
    assert len(pics) == 4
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


def test_chat_step_mentions_the_dashboard_chat_only_when_on():
    assert "chate v prehľade" not in _welcome("sk").text
    assert "chate v prehľade" in _welcome("sk", chat=True).text
    assert "dashboard chat" in _welcome("en", chat=True).text


def test_only_the_welcome_carries_pictures():
    for kind in lifecycle_mail.KINDS:
        n = len(IMG.findall(lifecycle_mail.render(kind, "en", lifecycle_mail.PREVIEW_CONTEXT).html))
        assert n == (4 if kind == "welcome" else 0), kind


def test_render_script_uses_only_the_demo_pages():
    src = (Path(__file__).resolve().parent.parent / "scripts/mail_images/render.py").read_text()
    assert "invented" in src.lower() or "INVENTED" in src
    for path in re.findall(r'\("step-[a-z]+", "([^"]+)"', src):
        assert path in ("/", "/dashboard")

"""Head tags, icons and the manifest of the public pages (#1645, WP12)."""

from __future__ import annotations

import html as html_mod
import json
import re

import pytest

from oncofiles import site_icons, site_lang, site_pages
from oncofiles.connect_guide import CLAUDE_DIRECTORY_URL
from tests import site_source
from tests.test_redirect_location import production_http_app
from tests.test_site_lang import EN_URL, SK_URL, get, off, on  # noqa: F401

HOST = {"en": "oncofiles.com", "sk": "zdravomat.sk"}
PAGES = [p for p in site_lang.PAGES if p.render]


@pytest.fixture(autouse=True)
def _no_rate_limit(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")


def _meta(page: str, name: str) -> str:
    m = re.search(rf'<meta (?:name|property)="{re.escape(name)}" content="([^"]*)"', page)
    return html_mod.unescape(m.group(1)) if m else ""


@pytest.mark.parametrize("site", ["en", "sk"])
async def test_every_page_has_full_preview_tags(monkeypatch, on, site):  # noqa: F811
    app = production_http_app(monkeypatch)
    for page in PAGES:
        path = page.path(site)
        if not path or page.key in ("llms", "oncoteam"):
            continue
        r = await get(app, HOST[site], path)
        if "text/html" not in r.headers.get("content-type", ""):
            continue
        assert r.status_code == 200, path
        title = html_mod.unescape(re.search(r"<title[^>]*>([^<]*)</title>", r.text).group(1))
        description = _meta(r.text, "description")
        assert 10 < len(title) <= 60 and "–" not in title and "—" not in title, (path, title)
        assert 40 < len(description) <= 160, (path, len(description))
        for tag in ("og:title", "og:description", "og:image", "og:site_name", "og:locale"):
            assert _meta(r.text, tag), (path, tag)
        assert _meta(r.text, "twitter:card") == "summary_large_image", path
        assert _meta(r.text, "og:site_name") == ("Zdravomat" if site == "sk" else "Oncofiles")
        assert "canonical" in r.text and 'hreflang="x-default"' in r.text, path


@pytest.mark.parametrize("name", sorted(site_icons.ICONS))
async def test_each_host_serves_its_own_icon(monkeypatch, on, name):  # noqa: F811
    app = production_http_app(monkeypatch)
    en, sk = [await get(app, HOST[s], f"/{name}") for s in ("en", "sk")]
    for r in (en, sk):
        assert r.status_code == 200 and r.headers["content-type"] == site_icons.ICONS[name]
    assert en.content != sk.content
    size = re.search(r"\d+", name)
    if name.endswith(".png"):
        want = int(size.group()) if size else 180
        for r in (en, sk):
            assert r.content[:8] == b"\x89PNG\r\n\x1a\n"
            assert int.from_bytes(r.content[16:20], "big") == want
            assert int.from_bytes(r.content[20:24], "big") == want


async def test_icons_with_the_slovak_site_off_are_the_oncofiles_ones(monkeypatch, off):  # noqa: F811
    app = production_http_app(monkeypatch)
    r = await get(app, "zdravomat.sk", "/favicon.ico")
    assert r.content == (site_icons._PKG / "favicon.ico").read_bytes()


async def test_manifest_follows_the_dashboard_language(monkeypatch, on):  # noqa: F811
    app = production_http_app(monkeypatch)
    for query, name, tail in (("", "Oncofiles", ""), ("?lang=sk", "Zdravomat", "-sk")):
        m = json.loads((await get(app, "oncofiles.com", "/manifest.json" + query)).text)
        assert (m["name"], m["short_name"], m["theme_color"]) == (name, name, "#000059")
        assert {i["purpose"] for i in m["icons"]} == {"any", "maskable"}
        for icon in m["icons"]:
            assert icon["src"].endswith(f"{tail}.png")
            assert (await get(app, "oncofiles.com", icon["src"])).status_code == 200
    sk = (await get(app, "oncofiles.com", "/dashboard?lang=sk")).text
    en = (await get(app, "oncofiles.com", "/dashboard")).text
    assert 'href="/manifest.json?lang=sk"' in sk and 'href="/manifest.json"' in en


def test_touch_icon_and_logo_are_square_pngs():
    for key in site_pages.SHELL_PAGES:
        assert 'rel="apple-touch-icon" href="/apple-touch-icon.png"' in site_source.page(key)
    logos = re.findall(r'"logo":\s*"([^"]+)"', site_source.landing())
    assert logos and all(u.endswith("/icon-512.png") for u in logos)


def test_footer_links_the_claude_directory_without_a_badge_word():
    foot = site_source.landing().split('class="site-foot')[1]
    assert f'href="{CLAUDE_DIRECTORY_URL}"' in foot
    assert "Oncofiles in the Claude connector directory" in foot
    assert "Konektor Oncofiles v adresári Claude" in foot
    for word in ("verified", "official", "overený", "oficiáln"):
        assert word not in foot.lower(), word


def test_link_cards_say_the_h1_of_the_home_page():
    """The og cards and the h1 are changed together (scripts/og_image/render.py)."""
    h1 = re.search(r"<h1[^>]*>", site_source.landing()).group().replace("\N{NO-BREAK SPACE}", " ")
    twins = dict(re.findall(r'data-(sk|en)="([^"]*)"', h1))
    for name, lang in (("og-image-sk.svg", "sk"), ("og-image.svg", "en")):
        svg = (site_icons._PKG / name).read_text(encoding="utf-8")
        words = " ".join(re.findall(r'<tspan x="80"[^>]*>([^<]+)</tspan>', svg))
        assert words == twins[lang].rstrip("."), name

"""The Slovak version is Zdravomat (maintainer decision 2026-12-03).

The Slovak copy and its assets name the product Zdravomat; the English copy
stays Oncofiles, unchanged. The domain mechanism (zdravomat.sk host routing,
Slovak URLs, logo, hreflang, per-language JSON-LD) is built separately; this
file locks what the Slovak COPY promises:

- every Slovak landing string says Zdravomat, Oncofiles only in the one
  sentence that names the origin;
- ``landing_sk.jsonld`` (the Slovak structured data the zdravomat.sk page
  serves instead of the English block) carries the visible Slovak FAQ word for
  word, names Zdravomat with alternateName Oncofiles and points at zdravomat.sk;
- the social meta tags have Slovak twins; /llms-sk.txt describes Zdravomat;
- the Slovak legal pages name the service and its origin;
- the Slovak link card and favicon twin exist.
"""

from __future__ import annotations

import json
import re
import struct
from html.parser import HTMLParser
from pathlib import Path

from oncofiles import server

SRC = Path(server.__file__).parent
from tests import site_source  # noqa: E402  (landing-v2: the shipped site)

LANDING = site_source.landing()
SK_SITE = "https://zdravomat.sk"


def _rendered_sk_jsonld() -> list[dict]:
    """landing-v2: the Slovak graph is generated from the page (data-ld-lang
    blocks) and rendered for zdravomat.sk by site_lang."""
    from unittest.mock import patch

    from oncofiles import config, site_lang

    with patch.object(config, "SK_SITE_URL", SK_SITE):
        html = site_lang.render_page(
            LANDING,
            site_lang.Action("serve", "sk", page=site_lang.PAGE_BY_KEY["landing"], lang="sk"),
        )
    blocks = re.findall(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', html, re.S)
    return [i for b in blocks for i in json.loads(b)]


JSONLD_SK = _rendered_sk_jsonld()
ORIGIN = "Zdravomat je slovenská verzia služby Oncofiles"


def _sk_values(text: str) -> list[str]:
    return re.findall(r'\sdata-sk(?:-[a-z]+)?="([^"]*)"', text)


class _SkFaq(HTMLParser):
    """Slovak question/answer pairs of the visible FAQ (data-sk); a link
    contributes "label: absolute URL" on the Slovak site."""

    def __init__(self):
        super().__init__()
        self.items: list[list] = []
        self.where = ""

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "details" and "qa" in (a.get("class") or "").split():
            self.items.append(["", []])
        elif tag == "summary":
            self.where = "q"
        elif tag == "div" and a.get("class") == "a":
            self.where = "a"
        if "data-sk" not in a or not self.items:
            return
        if self.where == "q" and tag in ("h3", "h4"):
            self.items[-1][0] = a["data-sk"]
        elif self.where == "a":
            text = a["data-sk"]
            if tag == "a":
                url = a.get("data-sk-href") or a["href"]
                text += ": " + (SK_SITE + url if url.startswith("/") else url)
            self.items[-1][1].append(text)


def _visible_sk_faq() -> list[tuple[str, str]]:
    parser = _SkFaq()
    parser.feed(LANDING[LANDING.index('<details class="qa"') : LANDING.rindex("</details>") + 10])
    return [(q, " ".join(parts)) for q, parts in parser.items]


def _item(kind: str) -> dict:
    return next(i for i in JSONLD_SK if i["@type"] == kind)


# ── landing copy ─────────────────────────────────────────────────────────


def test_slovak_landing_strings_say_zdravomat():
    # landing-v2: the whole site (home + subpages) speaks of Zdravomat
    values = _sk_values(site_source.everything())
    assert sum("Zdravomat" in v for v in values) >= 30
    with_origin = [v for v in values if "Oncofiles" in v]
    # the self-host answer names the origin; the sign-in answer names the English address;
    # the release note on the Claude directory listing (#1624) names the listing's own name
    assert with_origin and all(
        v.startswith("Áno. " + ORIGIN)
        or v.startswith("Oncofiles je anglická adresa")
        or v == "Zdravomat (v angličtine Oncofiles) je v adresári konektorov Claude"
        # #1645 (U-053, U-054): the first oncofiles address and the directory name
        or v.startswith(" (Oncofiles je anglický názov Zdravomatu;")
        or v == "Konektor Oncofiles v adresári Claude"  # the listing's own name (U-148)
        or v.startswith("Najrýchlejšie: otvorte Oncofiles (anglický názov Zdravomatu)")
        for v in with_origin
    ), with_origin
    assert "Zdravomat" in " ".join(_sk_values(LANDING))


def test_english_landing_strings_still_say_oncofiles():
    english = re.findall(r'\sdata-en(?:-[a-z]+)?="([^"]*)"', LANDING)
    assert not any("Zdravomat" in v for v in english)
    assert (
        'data-en="Find results in your medical reports, with the page each one came from."'
        in LANDING
    )


def test_social_meta_tags_have_slovak_twins():
    for prop in ("og:title", "og:description", "og:image:alt"):
        tag = re.search(rf'<meta property="{prop}"[^>]*>', LANDING).group(0)
        content = re.search(r'content="([^"]*)"', tag).group(1)
        sk = re.search(r'data-sk="([^"]*)"', tag).group(1)
        assert f'data-en="{content}"' in tag, prop  # static card stays English
        assert "Oncofiles" not in sk, prop
        if prop != "og:description":
            assert "Zdravomat" in sk, prop
    description = re.search(r'<meta name="description"[^>]*>', LANDING).group(0)
    for phrase in ("Pre onkologických pacientov", "Google Drive", "pýtajte sa", "správu a stranu"):
        assert phrase in description, phrase


# ── Slovak structured data ───────────────────────────────────────────────


def test_slovak_json_ld_faq_equals_the_visible_slovak_faq():
    visible = _visible_sk_faq()
    structured = [(q["name"], q["acceptedAnswer"]["text"]) for q in _item("FAQPage")["mainEntity"]]
    assert len(visible) == 6  # landing-v2: the short home FAQ; all 23 are on /otazky
    assert visible == structured


def test_slovak_json_ld_names_zdravomat_on_its_own_domain():
    for kind in ("SoftwareApplication", "Organization", "WebSite"):
        item = _item(kind)
        assert item["name"] == "Zdravomat" and item["alternateName"] == "Oncofiles", kind
        assert item["url"] == f"{SK_SITE}/", kind
    for kind in ("WebSite", "WebPage"):
        assert _item(kind)["inLanguage"] == "sk", kind
    assert "https://oncofiles.com/" in _item("Organization")["sameAs"]
    # every URL is the Slovak site, the code repository or the English site
    for url in re.findall(r"https?://[^\s\"']+", json.dumps(JSONLD_SK, ensure_ascii=False)):
        assert url.startswith(
            (SK_SITE, "https://github.com/peter-fusek", "https://oncofiles.com", "https://schema")
        ) or url.startswith("https://opensource.org/"), url
    assert _item("SoftwareApplication")["offers"]["price"] == "0"
    assert "500 dokumentov na pacienta" in _item("SoftwareApplication")["offers"]["description"]


# ── llms-sk.txt ──────────────────────────────────────────────────────────


async def test_llms_sk_describes_zdravomat_and_its_origin():
    text = (await server.llms_sk_txt(None)).body.decode()
    assert text.startswith("# Zdravomat\n")
    assert "Zdravomat je slovenská verzia služby Oncofiles (https://oncofiles.com)." in text
    for path in ("/", "/demo", "/ochrana-sukromia", "/podmienky"):
        assert f"{SK_SITE}{path}\n" in text, path
    for claim in (
        "lokálny model na našom serveri",
        "Zadarmo do 500 dokumentov na pacienta",
        "Nenahrádza lekára",
        "overené strojom, neoverené alebo potvrdené podľa zdroja",
        "vymyslenou pacientkou",
    ):
        assert claim in text, claim
    # every product mention is Zdravomat; Oncofiles only as the origin
    for line in text.splitlines():
        if "Oncofiles" in line:
            assert "oncofiles.com" in line, line


# ── legal pages ──────────────────────────────────────────────────────────


async def test_slovak_legal_pages_name_the_service_and_its_origin():
    for route in (server.privacy_policy_sk, server.terms_of_service_sk):
        html = " ".join((await route(None)).body.decode().split())
        assert "Zdravomat (slovenská verzia služby Oncofiles)" in html or (
            "služby Zdravomat" in html and "slovenskej verzie služby Oncofiles" in html
        )
        assert "| Zdravomat</title>" in html
        assert "Instarea s.r.o." in html  # the operator is unchanged
        body = site_source.main_of(html)
        mentions = re.findall(r"[^.]*Oncofiles[^.]*", body)
        assert mentions and all("verzi" in m or "po anglicky" in m for m in mentions), mentions


async def test_english_legal_pages_keep_oncofiles():
    for route in (server.privacy_policy, server.terms_of_service):
        html = (await route(None)).body.decode()
        assert "Zdravomat" not in html and "| Oncofiles</title>" in html


# ── e-mails ──────────────────────────────────────────────────────────────


def test_slovak_mails_say_zdravomat_english_mails_oncofiles():
    """#1262: one language per mail, so one brand per mail; the subject has no
    brand prefix (the From name carries it)."""
    from collections import Counter

    from oncofiles import inbound_email, inbound_welcome, mail_text, trial_funnel

    def mails(lang):
        return [
            inbound_email.receipt_text(1, Counter(), lang),
            inbound_welcome.welcome_text(1, Counter(), "jana-abc123@docs.example", lang),
            inbound_welcome.trial_ended_text(lang),
            trial_funnel.ready_text(2, lang),
            trial_funnel.end_text(lang),
        ]

    for lang, brand, other in (("sk", "Zdravomat", "Oncofiles"), ("en", "Oncofiles", "Zdravomat")):
        for subject, body in mails(lang):
            assert " / " not in subject and ": " not in subject
            assert "Zdravomat" not in subject and "Oncofiles" not in subject
            assert "\n---\n" not in body
            # B5: the one note at an oncofiles.com address is the only exception
            assert other not in body.replace(mail_text.SK_BRAND_NOTE, "")
            assert body.endswith(f"\n\n{brand}\n")


def test_the_reply_to_a_stranger_keeps_both_languages():
    """#1262: nothing is known about a stranger at welcome@, so that one reply
    stays in both languages, Slovak first; its subject has no brand prefix."""
    from oncofiles import inbound_welcome

    subject, body = inbound_welcome.not_open_text()
    sk_subject, en_subject = subject.split(" / ")
    assert "Zdravomat" not in subject and "Oncofiles" not in subject
    assert sk_subject and en_subject
    sk_half, en_half = body.split("\n\n---\n\n")
    assert "Dobrý deň" in sk_half and "Oncofiles" not in sk_half
    assert "Hello" in en_half
    assert "Zdravomat" not in en_half.replace("Zdravomat / Oncofiles", "")


# ── assets ───────────────────────────────────────────────────────────────


def test_slovak_link_card_and_favicon_exist():
    png = (SRC / "og-image-sk.png").read_bytes()
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", png[16:24])
    assert (width, height) == (1200, 630)
    assert len(png) < 60_000  # small, like og-image.png
    svg = (SRC / "og-image-sk.svg").read_text(encoding="utf-8")
    assert 'width="1200" height="630"' in svg and "zdravomat<tspan" in svg
    assert "font/woff2;base64," in svg and "url(/" not in svg  # fonts embedded
    assert "Oncofiles" not in svg.replace("the Slovak version of Oncofiles", "")
    favicon = (SRC / "favicon-sk.svg").read_text(encoding="utf-8")
    original = (SRC / "favicon.svg").read_text(encoding="utf-8")
    for shared in ('fill="#000059"', 'fill="#ff4646"', 'viewBox="0 0 32 32"'):
        assert shared in favicon and shared in original

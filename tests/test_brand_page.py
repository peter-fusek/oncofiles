"""One look for the small pages and for every mail (#1262).

The pages a person reaches from an e-mail link or from an assistant's
connection flow use ``brand_page`` (the mails' look: navy band, wordmark, our
fonts), and every mail the app sends carries an HTML part in that look.
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from oncofiles import brand_page, mail_kit, public_links, server

SRC = Path(__file__).resolve().parents[1] / "src" / "oncofiles"

# A mail sent as text only, with the reason. May only shrink.
TEXT_ONLY_MAILS = {
    # its links are single-use approval links: see the quarantine notes (#950)
    ("inbound_quarantine.py", "notify_due"),
}


def test_tokens_are_the_mails_tokens():
    for name in ("NAVY", "CORAL", "SLATE", "MUTED", "RULE", "PAGE", "WHITE"):
        assert getattr(brand_page, name) == getattr(mail_kit, name), name
    assert brand_page.FONT_DISPLAY == mail_kit.FONT_DISPLAY
    assert brand_page.FONT_TEXT == mail_kit.FONT_TEXT


def test_fonts_are_our_own_files_that_exist():
    faces = brand_page.FONT_FACES
    assert faces.count("@font-face") == 4  # Outfit bold + DM Sans, latin and latin-ext
    import re

    urls = re.findall(r"url\(([^)]+)\)", faces)
    assert len(urls) == 4
    for url in urls:
        assert url.startswith("/fonts/") and url.endswith(".woff2"), url
        assert (SRC / "fonts" / url.rsplit("/", 1)[1]).is_file(), url
    assert "http" not in brand_page.STYLE  # nothing external


@pytest.mark.parametrize(("lang", "mark"), [("sk", "zdravomat"), ("en", "oncofiles")])
def test_page_has_the_wordmark_of_its_language(lang, mark):
    page = brand_page.page(lang, "A <title>", "<h1>x</h1>")
    assert f'<html lang="{lang}">' in page
    assert f'<span class="bp-logo">{mark}<span>.</span></span>' in page
    assert "<title>A &lt;title&gt;</title>" in page
    assert "<script" not in page and "<img" not in page and "<a " not in page


def test_an_unknown_language_or_brand_falls_back_to_english():
    page = brand_page.page("de", "t", "", brand="Somebody")
    assert '<html lang="en">' in page and ">oncofiles<span>" in page


@pytest.mark.parametrize(("lang", "mark"), [("sk", "zdravomat"), ("en", "oncofiles")])
def test_mail_link_pages_are_branded(lang, mark):
    for response in (server._quarantine_neutral(lang), server._quarantine_page("<h1>x</h1>", lang)):
        body = response.body.decode()
        assert f">{mark}<span>.</span></span>" in body
        assert "system-ui" not in body
        policy = response.headers["content-security-policy"]
        assert policy == server._QUARANTINE_PAGE_CSP and "font-src 'self'" in policy


@pytest.mark.parametrize(
    ("brand", "mark"), [("Zdravomat", "zdravomat"), ("Oncofiles", "oncofiles")]
)
def test_consent_page_is_branded_by_host(brand, mark):
    client = SimpleNamespace(client_name="Example app", client_id="abc")
    page = server._consent_html(
        client,
        "http://localhost:1234/cb",
        "person@example.invalid",
        "q=1",
        "n",
        lang="sk",
        brand=brand,
    ).decode()
    assert f">{mark}<span>.</span></span>" in page
    assert "system-ui" not in page
    csp = dict(server._CONSENT_HEADERS)[b"content-security-policy"].decode()
    assert "font-src 'self'" in csp and "default-src 'none'" in csp


@pytest.mark.parametrize(("lang", "mark"), [("sk", "zdravomat"), ("en", "oncofiles")])
def test_read_only_link_page_is_branded(lang, mark):
    page = public_links.gone_page(lang)
    assert f">{mark}<span>.</span></span>" in page
    assert "@font-face" in page and "font-src 'self'" in public_links.PAGE_CSP
    assert "<a " not in page and "<img" not in page and "<script" not in page


def _send_mail_calls():
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for node in ast.walk(fn):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "send_mail"
                ):
                    yield path.name, fn.name, {k.arg for k in node.keywords}


def test_every_mail_has_an_html_part():
    calls = list(_send_mail_calls())
    assert len(calls) >= 10  # the scan finds the call sites
    text_only = {(f, fn) for f, fn, kw in calls if "html" not in kw}
    assert text_only == TEXT_ONLY_MAILS


def test_operator_note_keeps_its_words_in_the_html_part():
    text = "New patient: patient-synthetic\n\n  patient_slug:    patient-synthetic\n"
    html = mail_kit.plain_mail_html("en", "[Oncofiles] New patient", text)
    assert "patient-synthetic" in html and 'alt="oncofiles."' in html

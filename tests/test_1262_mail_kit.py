"""The mail renderer lives in one module (#1262 phase 1).

``mail_kit`` holds the tokens, the content model and the renderer that
``lifecycle_mail`` used privately; the lifecycle mails render through it.
Synthetic data only.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from oncofiles import lifecycle_mail, mail_assets, mail_kit

SRC = Path(mail_kit.__file__)

MOVED = (
    "NAVY", "CORAL", "SLATE", "MUTED", "RULE", "PAGE", "WHITE",
    "FONT_DISPLAY", "FONT_TEXT", "FONT_NUM", "FONT_MONO",
    "A", "Code", "Step",
    "_p", "_h", "_ul", "_button", "_counts", "_box", "_steps",
    "_text_block", "_html_block", "_html_page",
)  # fmt: skip


@pytest.mark.parametrize("name", MOVED)
def test_lifecycle_mail_uses_the_kit_objects_not_copies(name):
    assert getattr(lifecycle_mail, name) is getattr(mail_kit, name)


@pytest.mark.parametrize("kind", lifecycle_mail.KINDS)
@pytest.mark.parametrize("lang", lifecycle_mail.LANGS)
def test_every_lifecycle_mail_is_rendered_by_the_kit(kind, lang):
    mail = lifecycle_mail.render(kind, lang, lifecycle_mail.PREVIEW_CONTEXT)
    ln = lifecycle_mail.links(lang)
    subject, preheader, blocks = lifecycle_mail._BUILDERS[kind](
        lang, lifecycle_mail.PREVIEW_CONTEXT, ln
    )
    footer = lifecycle_mail._footer(lang, kind, ln)
    text, html = mail_kit.render_parts(
        lang,
        subject,
        preheader,
        blocks,
        footer,
        logo=lifecycle_mail.LOGO[lang],
        logo_img=mail_assets.logo(lang),
    )
    assert (mail.subject, mail.text, mail.html) == (subject, text, html)


def test_the_wordmark_is_a_parameter():
    blocks = [mail_kit._p("Ahoj.")]
    _, html = mail_kit.render_parts("sk", "Predmet", "Úvod", blocks, [], logo="znacka")
    assert ">znacka<" in html and 'lang="sk"' in html
    _, other = mail_kit.render_parts("en", "Subject", "Intro", blocks, [], logo="brand")
    assert ">brand<" in other and "znacka" not in other


def test_text_and_html_carry_the_same_links():
    url = "https://example.test/dashboard"
    blocks = [mail_kit._p("Open ", mail_kit.A("the app", url), "."), mail_kit._button("Go", url)]
    text, html = mail_kit.render_parts("en", "S", "P", blocks, [], logo="x")
    assert text.count(url) == 2 and html.count(f'href="{url}"') == 2


def test_the_kit_imports_only_the_standard_library_and_our_mail_assets():
    tree = ast.parse(SRC.read_text(encoding="utf-8"))
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    assert modules <= {"__future__", "html", "re", "dataclasses", "oncofiles"}, modules
    froms = {
        (n.module, a.name)
        for n in ast.walk(tree)
        if isinstance(n, ast.ImportFrom) and n.module == "oncofiles"
        for a in n.names
    }
    assert froms <= {("oncofiles", "mail_assets")}, froms


def test_the_wordmark_picture_keeps_its_text_as_alt():
    blocks = [mail_kit._p("Ahoj.")]
    src = "https://example.test/mail-assets/logo-sk.png"
    _, html = mail_kit.render_parts(
        "sk", "Predmet", "Úvod", blocks, [], logo="znacka", logo_img=(src, 148, 36)
    )
    assert f'<img src="{src}" alt="znacka." width="148" height="36"' in html
    assert ">znacka<" not in html  # the text mark is replaced, not doubled

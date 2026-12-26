"""Public site structure locks (landing-v2: the landing split into subpages).

Was ``test_landing_structure.py`` (#849 one-pager). The home page now holds five
chapters (problem, how it works, use cases, trust, setup) and seven subpages of
one shared shell carry the detail (``site_pages``). Every section id of the old
one-pager is linked from outside (LinkedIn posts, docs, mails, release notes),
so each one stays a real block on the home page that links on to the same id
on its subpage. The locks keep their intent on the page that now carries them.
"""

from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

from tests import site_source

SRC = Path(__file__).parent.parent / "src" / "oncofiles"
LANDING = site_source.landing()
STYLE = site_source.CSS
SCRIPT = site_source.JS
SUB = site_source.subpages()
ALL_PAGES = {"landing": LANDING, **SUB}

CHAPTERS = ["problem", "how-it-works", "use-cases", "trust", "setup"]
CHAPTER_OF = {
    "top": "problem",
    "photos": "problem",
    "email": "how-it-works",
    "folder": "how-it-works",
    "reading": "how-it-works",
    "ask": "how-it-works",
    "chat-app": "how-it-works",
    "vision": "how-it-works",
    "provenance": "how-it-works",
    "visit-brief": "use-cases",
    "dashboard": "use-cases",
    "atlas": "use-cases",
    "more-than-labs": "use-cases",
    "privacy": "trust",
    "family": "trust",
    "roadmap": "trust",
    "faq": "setup",
    "connect": "setup",
    "join": "setup",
}
# §4.7: id kept on the home page → (subpage key, id there)
KEEP = {
    "email": ("how_it_works", "email"),
    "folder": ("how_it_works", "folder"),
    "reading": ("how_it_works", "reading"),
    "ask": ("ask", "ask"),
    "chat-app": ("ask", "chat-app"),
    "vision": ("ask", "vision"),
    "provenance": ("how_it_works", "provenance"),
    "visit-brief": ("use_cases", "visit-brief"),
    "dashboard": ("use_cases", "dashboard"),
    "atlas": ("use_cases", "atlas"),
    "more-than-labs": ("how_it_works", "more-than-labs"),
    "privacy": ("your_data", "privacy"),
    "no-lock-in": ("your_data", "no-lock-in"),
    "family": ("about", "family"),
    "roadmap": ("about", "roadmap"),
    "connect": ("ask", "connect"),
}
# Anchors linked from outside the page before the split: all still on home.
PUBLIC = [
    *CHAPTERS,
    *CHAPTER_OF,
    "waitlist",
    "no-lock-in",
    "google-data",
    "google-consent",
    "trial",
    "hero-title",
]


def _at(anchor: str, text: str = LANDING) -> int:
    return text.index(f'id="{anchor}"')


def _block(anchor: str, text: str = LANDING) -> str:
    start = text.rindex("<", 0, _at(anchor, text))
    tag = re.match(r"<([a-z0-9]+)", text[start:]).group(1)
    depth, pos = 0, start
    pat = re.compile(rf"<(?P<close>/?){tag}\b[^>]*>")
    for m in pat.finditer(text, start):
        depth += -1 if m.group("close") else 1
        if depth == 0:
            return text[start : m.end()]
        pos = m.end()
    return text[start:pos]


def _main(text: str) -> str:
    return text[text.index('<main id="main">') : text.index("</main>")]


# ── Home: ids, chapters, order ─────────────────────────────────────────────


@pytest.mark.parametrize("anchor", PUBLIC)
def test_every_public_anchor_exists_exactly_once_on_home(anchor):
    assert len(re.findall(rf'\sid="{re.escape(anchor)}"', LANDING)) == 1


@pytest.mark.parametrize("key,text", list(ALL_PAGES.items()))
def test_ids_are_unique(key, text):
    ids = re.findall(r'\sid="([^"]+)"', text[text.index("<body") :])
    assert len(ids) == len(set(ids)), (key, sorted(i for i in set(ids) if ids.count(i) > 1))


def test_chapters_are_sections_in_story_order():
    order = [_at(c) for c in CHAPTERS]
    assert order == sorted(order)
    for chapter in CHAPTERS:
        tag = LANDING[LANDING.rindex("<", 0, _at(chapter)) : LANDING.index(">", _at(chapter))]
        assert tag.startswith('<section class="chapter'), tag


@pytest.mark.parametrize("anchor", list(CHAPTER_OF))
def test_kept_block_sits_in_its_chapter(anchor):
    chapter = CHAPTER_OF[anchor]
    start = _at(chapter)
    nxt = CHAPTERS.index(chapter) + 1
    end = _at(CHAPTERS[nxt]) if nxt < len(CHAPTERS) else LANDING.index("</main>")
    assert start <= _at(anchor) < end


@pytest.mark.parametrize("anchor", list(KEEP))
def test_kept_block_links_on_to_its_subpage_and_the_target_exists(anchor):
    """No script forwards an old anchor: the block itself is real content and
    links to the same id on the page that holds the detail (spec C7)."""
    from oncofiles import site_lang

    key, target = KEEP[anchor]
    page = site_lang.PAGE_BY_KEY[key]
    block = _block(anchor)
    want = f'data-en-href="{page.en}#{target}"'
    assert want in block, (anchor, want)
    assert f'data-sk-href="{page.sk}#{target}"' in block, anchor
    assert len(re.findall(rf'\sid="{re.escape(target)}"', SUB[key])) == 1, (key, target)


def test_faq_and_google_consent_link_on():
    assert 'data-en-href="/faq"' in _block("faq")
    assert 'data-en-href="/start#google-consent"' in _block("top")
    assert 'id="google-consent"' in SUB["start"]


def test_exactly_one_h1_on_home_and_it_states_the_problem():
    h1 = re.findall(r"<h1\b[^>]*>", LANDING)
    assert len(h1) == 1
    # a no-break space keeps the one-letter word off the line end
    assert 'data-sk="Výsledky z lekárskych správ nájdete aj so stranou, z ktorej sú."' in h1[
        0
    ].replace("\N{NO-BREAK SPACE}", " ")
    assert (
        'data-en="Find results in your medical reports, with the page each one came from."' in h1[0]
    )
    hero = LANDING[_at("top") : _at("photos")]
    # unslop (#1645, U-004): the h1 opens the hero; no eyebrow, pill or EU line
    assert hero.index("<h1") < hero.index('class="lede"')
    for gone in ('class="tagline"', 'class="badge"', 'class="eu-line"', "Live since November"):
        assert gone not in hero, gone
    assert 'data-en="For patients and families: send reports, lab results' in hero


@pytest.mark.parametrize("key,text", list(ALL_PAGES.items()))
def test_one_h1_per_page_and_headings_never_skip_a_level(key, text):
    main = _main(text)
    assert len(re.findall(r"<h1\b", text)) == 1, key
    if key == "landing":
        main = text[text.index("<h1") : text.index("</main>")]
    # headings drawn inside a mock (a figure of invented data) are part of the
    # picture, not of the page outline
    main = re.sub(r"<figure\b.*?</figure>", "", main, flags=re.S)
    levels = [int(n) for n in re.findall(r"<h([1-6])\b", main)]
    for prev, cur in zip(levels, levels[1:], strict=False):
        assert cur <= prev + 1, (key, prev, cur)


def test_home_heading_levels_for_chapters_blocks_and_cards():
    for chapter in CHAPTERS:
        nxt = CHAPTERS.index(chapter) + 1
        end = _at(CHAPTERS[nxt]) if nxt < len(CHAPTERS) else LANDING.index("</main>")
        # the problem chapter's h2 is the paper-pile heading below the hero h1
        assert len(re.findall(r"<h2\b", LANDING[_at(chapter) : end])) == 1, chapter
    for card in ("email", "folder", "chat-app", "vision", "dashboard", "atlas", "more-than-labs"):
        assert re.search(r"<h4\b", _block(card)), card


@pytest.mark.parametrize("key,text", list(ALL_PAGES.items()))
def test_every_bilingual_attribute_has_its_twin(key, text):
    for tag in re.findall(r"<[a-zA-Z][^>]*\sdata-(?:sk|en)[=-][^>]*>", text):
        for kind in ("", "-label", "-alt", "-title", "-href", "-src", "-poster"):
            sk = re.search(rf'\sdata-sk{kind}="', tag) is not None
            en = re.search(rf'\sdata-en{kind}="', tag) is not None
            assert sk == en, (key, tag[:160])


# ── Navigation ─────────────────────────────────────────────────────────────


def _nav(text: str = LANDING) -> str:
    return text[text.index('<nav class="top"') : text.index("</nav>")]


def test_nav_order_desktop():
    """Ako to funguje · Pýtajte sa · Vaše údaje · Otázky | Ukážka · Prihlásiť sa
    · language | Vyskúšať (no builders item)."""
    nav = _nav()
    marks = [
        'data-en-href="/how-it-works"',
        'data-en-href="/ask"',
        'data-en-href="/your-data"',
        'data-en-href="/faq"',
        'class="nav-demo desk-only" href="/demo"',
        'class="nav-signin" href="/dashboard"',
        'id="lang-toggle"',
        'class="btn btn-nav desk-only"',
    ]
    at = [nav.index(m) for m in marks]
    assert at == sorted(at)
    for sk, en in (
        ("Ako to funguje", "How it works"),
        ("Pýtajte sa", "Ask"),
        ("Vaše údaje", "Your data"),
        ("Otázky", "FAQ"),
    ):
        assert f'data-sk="{sk}" data-en="{en}"' in nav
    assert "builders" not in nav and "pre-tvorcov" not in nav
    assert "tabindex" not in nav


def test_phone_panel_has_try_demo_pages_news_about_sign_in():
    nav = _nav()
    panel = nav[nav.index('id="nav-links"') :]
    cta = re.search(r'<div class="panel-cta mob-only">.*?</div>', panel, re.S).group(0)
    assert 'data-en-href="/start"' in cta and 'href="/demo"' in cta
    for en in ("/use-cases", "/changelog", "/about"):
        assert f'data-en-href="{en}"' in panel
    assert "otvorí sa oncofiles.com, anglická adresa tej istej služby" in panel


@pytest.mark.parametrize("key", list(SUB))
def test_current_page_is_marked_in_the_nav(key):
    nav = _nav(SUB[key])
    from oncofiles import site_pages

    if site_pages.SHELL_PAGES[key].nav is None:  # topic pages: linked from the footer only
        assert 'aria-current="page"' not in nav
        return
    assert nav.count('aria-current="page"') >= 1, key
    if key != "start":
        assert f'data-nav="{key}" aria-current="page"' in nav


def test_menu_is_a_disclosure_without_inline_handlers():
    nav = _nav()
    button = re.search(r'<button id="menu-toggle"[^>]*>', nav).group(0)
    assert 'aria-expanded="false"' in button and 'aria-controls="nav-links"' in button
    assert 'data-action="toggleMenu"' in button and 'type="button"' in button
    assert '<div class="nav-links" id="nav-links">' in nav
    assert "toggleMenu: toggleMenu" in SCRIPT
    assert "menuBtn.setAttribute('aria-expanded', open ? 'true' : 'false');" in SCRIPT
    assert "if (e.key === 'Escape') { closeBug(); closeMenu(true); }" in SCRIPT
    assert "el.setAttribute('inert', '')" in SCRIPT
    # wide screens show the links in the bar and hide the button (C21: 1024 px)
    assert "@media (min-width: 1024px) {\n  .menu-btn { display: none; }" in STYLE
    assert ".nav-links { display: none; position: absolute;" in STYLE
    assert ".nav-links.open { display: flex; }" in STYLE
    assert "html:not(.js) .nav-links" in STYLE
    for text in ALL_PAGES.values():
        assert not re.search(r"\son[a-z]+=", text[text.index("<body") :])


def test_footer_carries_demo_try_and_the_agent_door():
    footer = LANDING[LANDING.index("<footer") : LANDING.index("</footer>")]
    assert '<a href="/demo" data-sk="Ukážka" data-en="Demo">' in footer
    assert 'data-en-href="/start"' in footer
    assert 'data-en-href="/ask#developers"' in footer
    assert "Technický stav (JSON)" in footer
    assert "-dev" not in footer and "/releases" not in footer


def test_skip_link_and_focus_styles():
    for text in ALL_PAGES.values():
        body = text[text.index("<body") :]
        assert body.index('class="skip" href="#main"') < body.index("<header")
        assert '<main id="main">' in text
    assert ":focus-visible { outline: 3px solid var(--focus)" in STYLE
    assert "outline: none" not in STYLE and "outline: 0" not in STYLE


def test_sticky_bar_is_hidden_markup_on_the_listed_pages_only():
    with_bar = {k for k, t in ALL_PAGES.items() if 'id="sticky-cta"' in t}
    assert with_bar == {"landing", "how_it_works", "ask", "use_cases", "your_data", "faq"}
    for key in with_bar:
        tag = re.search(r'<div class="sticky-cta"[^>]*>', ALL_PAGES[key]).group(0)
        assert " hidden" in tag and 'aria-label="Rýchle akcie"' in tag
    assert "env(safe-area-inset-bottom)" in STYLE
    assert "@media (prefers-reduced-motion: reduce) { .sticky-cta { transition: none; } }" in STYLE


# ── Visual identity (site.css) ─────────────────────────────────────────────

BRAND = {
    "--navy": "#000059",
    "--navy-deep": "#000040",
    "--coral": "#ff4646",
    "--turq": "#33d6d6",
    "--peach": "#ffd0a8",
}


def test_brand_tokens_are_the_exact_instarea_values():
    for token, value in BRAND.items():
        assert f"{token}: {value};" in STYLE, token


def test_fonts_are_self_hosted_families_only():
    assert "--display: 'Outfit'," in STYLE and "--sans: 'DM Sans'," in STYLE
    assert "--num: 'IBM Plex Sans'," in STYLE
    for text in (STYLE, *ALL_PAGES.values()):
        for host in ("fonts.googleapis.com", "fonts.gstatic.com", "use.typekit", "cdn."):
            assert host not in text, host
    faces = re.findall(r"@font-face \{([^}]*)\}", STYLE)
    assert len(faces) == 4
    for face in faces:
        assert "Fallback';" in face and "size-adjust:" in face and "url(" not in face
    for text in ALL_PAGES.values():
        for href in re.findall(r'<link rel="preload" href="([^"]+)"', text):
            assert (SRC / "fonts" / href.removeprefix("/fonts/")).is_file(), href


@pytest.mark.parametrize("key,text", list(ALL_PAGES.items()))
def test_no_external_host_is_loaded(key, text):
    for attr, url in re.findall(r'\s(src|poster)="([^"]+)"', text):
        assert url.startswith("/"), (key, attr, url)
    for url in re.findall(r'<link[^>]+href="([^"]+)"', text):
        assert url.startswith(("/", "https://oncofiles.com/")), url
    assert not re.search(r"url\(\s*['\"]?https?:", text)


def test_flat_colour_only():
    for banned in ("gradient", "backdrop-filter", "blur(", "text-shadow"):
        assert banned not in STYLE, banned


def _luminance(colour: str) -> float:
    r, g, b = (channel / 0xFF for channel in bytes.fromhex(colour.removeprefix("#")))

    def lin(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def _contrast(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _tokens(rule_start: str) -> dict[str, str]:
    block = STYLE[STYLE.index(rule_start) :]
    block = block[: block.index("}")]
    return dict(re.findall(r"(--[\w-]+):\s*(#[0-9a-fA-F]{6})\b", block))


@pytest.mark.parametrize("surface", [":root {", ':root[data-theme="dark"] {', ".tone-navy {"])
def test_text_tokens_meet_wcag_aa_on_their_surface(surface):
    t = {**_tokens(":root {"), **_tokens(surface)}
    for ink in ("--ink", "--ink-2", "--ink-3", "--ok", "--human", "--warn", "--err", "--link"):
        for bg in ("--bg", "--bg-2", "--card"):
            assert _contrast(t[ink], t[bg]) >= 4.5, (surface, ink, bg)


def test_call_to_action_and_brand_accents_are_readable():
    assert "background: var(--coral); color: #000059;" in STYLE
    assert _contrast("#000059", BRAND["--coral"]) >= 4.5
    assert _contrast("#000059", BRAND["--turq"]) >= 4.5


def test_verification_states_differ_by_shape_not_only_colour():
    # #1645 (U-055): a check mark; the diamond means "needs attention" on the
    # dashboard, so a value a person confirmed never carries it
    human = STYLE[STYLE.index(".st-human::before {") :]
    human = human[: human.index("}")]
    assert "border-right: 2px solid var(--human)" in human and "border-radius: 0" in human
    assert "border-bottom: 2px solid var(--human)" in human and "◆" not in site_source.everything()
    assert ".st-unverified::before { background: transparent; border:" in STYLE
    for sk in ("overené strojom", "potvrdené podľa zdroja", "neoverené"):
        assert LANDING.count(sk) >= 2
    # U-021: "kontrola" is the everyday word for a check-up visit, never a review
    assert "pri kontrole" not in site_source.everything()


def test_dark_mode_and_reduced_motion_are_kept():
    assert "@media (prefers-color-scheme: dark)" in STYLE
    assert ':root:not([data-theme="light"])' in STYLE and ':root[data-theme="dark"]' in STYLE
    assert STYLE.count("prefers-reduced-motion: reduce") >= 2  # hero stage, sticky bar
    assert "scroll-padding-top:" in STYLE
    assert "header.site { position: sticky; top: 0;" in STYLE


# ── FAQ: the structured data says what each page shows ─────────────────────


class _Faq(HTMLParser):
    """Question/answer pairs of every visible ``details.qa`` in one language
    (independent of the generator). A link adds "label: absolute URL"."""

    def __init__(self, lang: str):
        super().__init__()
        self.lang = lang
        self.items: list[list] = []
        self.where = ""
        self.depth = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "details" and "qa" in (a.get("class") or "").split():
            self.items.append(["", []])
            self.depth = 1
            self.where = ""
            return
        if not self.depth:
            return
        if tag == "details":
            self.depth += 1
        if tag == "summary":
            self.where = "q"
        elif tag == "div" and a.get("class") == "a":
            self.where = "a"
        key = f"data-{self.lang}"
        if key not in a:
            return
        if self.where == "q" and re.fullmatch(r"h[2-5]", tag):
            self.items[-1][0] = a[key]
        elif self.where == "a":
            text = a[key]
            if tag == "a":
                url = a.get(f"data-{self.lang}-href") or a["href"]
                if url.startswith("/"):
                    url = "https://oncofiles.com" + url
                text += ": " + url
            self.items[-1][1].append(text)

    def handle_endtag(self, tag):
        if self.depth and tag == "details":
            self.depth -= 1


def _visible_faq(text: str, lang: str = "en") -> list[tuple[str, str]]:
    parser = _Faq(lang)
    parser.feed(text)
    return [(q, " ".join(parts)) for q, parts in parser.items]


def _faq_json_ld(text: str, lang: str = "en") -> list[tuple[str, str]]:
    blocks = re.findall(
        rf'<script type="application/ld\+json" data-ld-lang="{lang}">(.*?)</script>', text, re.S
    )
    items = [item for b in blocks for item in json.loads(b)]
    faqs = [i for i in items if i.get("@type") == "FAQPage"]
    if not faqs:
        return []
    return [(q["name"], q["acceptedAnswer"]["text"]) for q in faqs[0]["mainEntity"]]


@pytest.mark.parametrize("key", list(ALL_PAGES))
def test_faq_json_ld_equals_the_visible_faq_on_every_page_in_english(key):
    text = ALL_PAGES[key]
    assert _visible_faq(text, "en") == _faq_json_ld(text, "en")


def test_faq_counts_per_page():
    counts = {k: len(_visible_faq(t)) for k, t in ALL_PAGES.items()}
    expected = {
        "landing": 6,
        "faq": 23,
        "how_it_works": 5,
        "ask": 3,
        "your_data": 5,
        "use_cases": 2,
        "about": 1,
        "start": 0,
        "oncology": 3,
        "eu": 3,
    }
    assert counts == expected


def test_faq_keeps_every_question_of_the_old_list():
    questions = {q for q, _ in _visible_faq(SUB["faq"])}
    for q in (
        "Is the content of my documents sent to a cloud AI?",
        "Where are my documents and data stored?",
        'What do "machine-verified", "unverified" and "confirmed in review" mean?',
        "Will Oncofiles delete anything in my Drive?",
        "How do I start with my own documents?",
        "Is my data safe if I use ChatGPT Free or Plus?",
        "Which reports can it read?",  # was "Does it work with Slovak medical reports?" (U-109)
        "How much does it cost and who pays for it?",
        "Can I self-host Oncofiles?",
        "Is Oncofiles only for oncology patients?",
        "Does Oncofiles give medical advice?",
        "How do I know a lab value in Oncofiles is correct?",
        "What happens to my Google Drive folder?",
        "How do I connect Oncofiles to Claude?",  # retitled: ChatGPT is not a working client
        "Can I send documents by e-mail?",
        "Which AI assistants can read my records, and how do I disconnect one?",
        "Can you pull my data from EZK (npz.sk)?",
        "Do I need ChatGPT or another AI assistant?",
        "What about a recording of a doctor's visit?",
        "Can I download or delete all my data?",
        "Can I manage records for someone in my family?",
        "What happens after the 30-day trial?",
        "Why does sign-in happen on oncofiles.com?",
    ):
        assert q in questions, q
    connect = dict(_visible_faq(SUB["faq"]))["How do I connect Oncofiles to Claude?"]
    assert "https://oncofiles.com/mcp" in connect and "ChatGPT is coming soon" in connect
    sk = dict(_visible_faq(SUB["faq"], "sk"))["Ako prepojím Zdravomat s Claude?"]
    assert "https://zdravomat.sk/mcp" in sk and "oncofiles.com/mcp" not in sk


# ── Truth labels, each on the page that carries it ─────────────────────────


@pytest.mark.parametrize(
    "key,text",
    [
        ("landing", "Oncofiles does not replace your doctor."),
        ("landing", "Zdravomat nenahrádza lekára."),
        ("landing", 'data-en="coming soon"'),
        ("landing", "Free up to 500 documents per patient, no credit card."),
        ("landing", "Zadarmo do 500 dokumentov na pacienta, bez kreditnej karty."),
        ("landing", "Invented patient."),
        ("landing", "All data here is invented."),
        ("landing", "our database"),
        ("about", "The design is done; no hospital is connected yet."),
        ("use_cases", "The atlas does not replace a doctor or a physiotherapist."),
    ],
)
def test_disclaimers_and_truth_labels_are_kept(key, text):
    assert text in ALL_PAGES[key]


@pytest.mark.parametrize(
    "key,anchor,sk,en",
    [
        ("ask", "ask", "Ukážka na vymyslených údajoch.", "Shown on invented data."),
        ("use_cases", "dashboard", "Ukážka na vymyslených údajoch.", "Shown on invented data."),
        (
            "use_cases",
            "atlas",
            "Skutočný prípad autora: jeho vlastné ortopedické správy, zverejnené z jeho"
            " rozhodnutia.",
            "A real case of the author: his own orthopaedic reports, published by his choice.",
        ),
        (
            "landing",
            "atlas",
            "Skutočný prípad autora: jeho vlastné ortopedické správy, zverejnené z jeho"
            " rozhodnutia. Claude z nich vytvoril 3D pohybový atlas. Je schematický a nie je to"
            " lekárska rada.",
            "A real case of the author: his own orthopaedic reports, published by his choice."
            " Claude built a 3D movement atlas from them. It is schematic and not medical advice.",
        ),
    ],
)
def test_each_use_case_says_what_kind_of_proof_it_is(key, anchor, sk, en):
    """U-064: the proof kind is one plain sentence, never a row of pills."""
    block = _block(anchor, ALL_PAGES[key])
    assert f'data-sk="{sk}" data-en="{en}"' in block
    assert 'class="proof"' not in block


def test_no_figures_row_or_demo_band_repeats_the_text():
    """U-035: the "500 / MIT / 28" counter row and the demo band are gone; the
    facts stay once, in the sentences that state them."""
    for key in ("landing", "about"):
        assert 'class="figures"' not in ALL_PAGES[key], key
    assert "demo-band" not in LANDING
    assert "which has shipped 28 products since 2008." in LANDING
    assert "Free up to 500 documents per patient, no credit card." in LANDING


# ── Trial paths ────────────────────────────────────────────────────────────


def _when(value: str, text: str = LANDING) -> list[str]:
    return re.findall(rf'<[a-z0-9]+\b[^>]*\sdata-when="{value}"[^>]*>', text)


def test_hero_offers_mail_drive_and_the_demo():
    hero = LANDING[_at("top") : _at("photos")]
    trial = _block("trial")
    mail = re.search(r"<a [^>]*data-welcome-mailto[^>]*>", trial).group(0)
    assert 'data-when="mail"' in mail and " hidden" in mail and "href" not in mail
    drive = re.search(r'<a class="btn" [^>]*data-when="open"[^>]*>', trial).group(0)
    assert 'data-en-href="/start#drive"' in drive and " hidden" not in drive
    assert 'data-en="Start with Google Drive"' in drive
    assert trial.index("data-welcome-mailto") < trial.index('data-when="open"')
    assert 'href="/demo" data-demo-cta' in trial and 'data-en="See the demo"' in trial
    # U-013: the label names the Gmail condition; U-014: the note keeps the rules
    assert 'data-en="Send photos from Gmail"' in mail
    assert "(mail from another address gets no reply)" in hero
    assert "By sending you agree to the" in hero and "from an @gmail.com address" in hero
    assert "values with their source page and the visit brief appear once you connect" in hero


def test_open_state_is_the_static_page_and_closed_lines_are_empty():
    for key, text in ALL_PAGES.items():
        assert not any(" hidden" in tag for tag in _when("open", text)), key
        closed = re.findall(r'<p\b[^>]*\sdata-when="closed"[^>]*>(.*?)</p>', text, re.S)
        assert all(c == "" for c in closed), key
        assert all(" hidden" in t and "data-closed-note" in t for t in _when("closed", text))


@pytest.mark.parametrize("key,text", list(ALL_PAGES.items()))
def test_email_elements_are_gated_and_the_address_is_never_in_the_markup(key, text):
    assert all(" hidden" in t for t in _when("mail", text) + _when("nomail", text)), key
    body = text[
        text.index("<body") : text.index("<script>", text.index("<body"))
        if "<script>" in text[text.index("<body") :]
        else len(text)
    ]
    assert "welcome@" not in body and "docs.oncofiles.com" not in body, key
    for tag in re.findall(r"<a [^>]*data-welcome-mailto[^>]*>", text):
        assert "href" not in tag


def test_start_page_has_the_mail_actions_and_the_nomail_and_noscript_lines():
    start = SUB["start"]
    email = _block("email", start)
    # U-032: the e-mail box and the Google button sit in the band, on the first screen
    band = _block("band", start)
    assert 'data-action="copyWelcomeAddress"' in band and "data-welcome-gmail" in band
    assert 'aria-live="polite"' in band and 'data-en="Send photos from Gmail"' in band
    assert "By sending you agree to the" in band and 'data-en="Continue to Google sign-in"' in band
    assert band.index("data-welcome-mailto") < band.index('href="/dashboard"')
    assert 'data-when="nomail" hidden' in email and "<noscript>" in email
    for en in (
        "Put our address in To or Cc, not in Bcc.",
        "Reading can take several minutes per page.",
        "After 30 days the trial becomes read-only",
        "Nothing is deleted automatically; deletion on request.",
        "Mail from an address other than @gmail.com gets no reply.",
    ):
        assert en in email, en


def test_trial_script_reads_public_config_and_gates_mail_on_open_and_inbound():
    assert SCRIPT.count("fetch('/api/public-config'") == 1
    closed = (
        "var closed = !!cfg && typeof cfg.onboarding_mode === 'string'"
        " && cfg.onboarding_mode !== 'open';"
    )
    assert closed in SCRIPT and "var open = !closed;" in SCRIPT
    gate = (
        "var mail = !!cfg && open && cfg.inbound_welcome_enabled === true && WELCOME_RE.test(addr);"
    )
    assert gate in SCRIPT
    assert "el.hidden = !(cfg && open && !mail);" in SCRIPT  # nomail
    assert ".catch(function () { /* keep the open state (the static page) */ });" in SCRIPT
    trial = SCRIPT[SCRIPT.index("function applyTrialConfig") :]
    assert "a.textContent = addr;" in trial and ".innerHTML" not in SCRIPT
    assert "if (mail) { a.textContent = addr; a.setAttribute('href', 'mailto:' + addr); }" in trial
    # U-013: from 760 px the main mail button opens Gmail compose, else a mailto
    assert "window.matchMedia('(min-width: 760px)')" in trial
    assert "a.setAttribute('href', compose); a.setAttribute('target', '_blank');" in trial
    assert "a.setAttribute('href', 'mailto:' + addr); a.removeAttribute('target');" in trial
    assert "[data-when][hidden] { display: none !important; }" in STYLE


_CONTACT_EN = "if signing in does not work or you have questions, write to us"
_CONTACT_SK = "ak sa vám nedarí prihlásiť alebo máte otázky,"


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text).lower()


def test_static_copy_has_no_invitation_condition_and_keeps_the_contact_sentence():
    for text in ALL_PAGES.values():
        flat = _flat(text)
        for old in ("while access is by invitation", "kým je prístup len na pozvanie"):
            assert old not in flat
    faq = _flat(SUB["faq"])
    assert faq.count(_CONTACT_EN) == 2  # data-en + the English FAQPage JSON-LD
    assert faq.count(_CONTACT_SK) >= 2  # data-sk + the visible text (+ the Slovak JSON-LD)


async def test_llms_and_topic_pages_have_no_invitation_condition():
    from starlette.requests import Request

    from oncofiles import server

    def req(path: str) -> Request:
        return Request({"type": "http", "method": "GET", "path": path, "headers": []})

    en = _flat((await server.llms_txt(req("/llms.txt"))).body.decode())
    sk = _flat((await server.llms_sk_txt(req("/llms-sk.txt"))).body.decode())
    assert _CONTACT_EN in en and _CONTACT_SK in sk


# ── Moved locks, same assertions on their new page ─────────────────────────


def test_email_rules_and_trial_line_on_how_it_works():
    block = _block("email", SUB["how_it_works"])
    for en in (
        "Only you can file.",
        "The sender gets no reply.",
        "Rejected ones stay in the trash for 30 days, then they are deleted.",
        "Put the address in To or Cc, not in Bcc.",
    ):
        assert en in block, en
    trial = re.search(r'<li data-when="mail" hidden>.*?</li>', block, re.S).group(0)
    assert "<a data-welcome-address></a>" in trial and "30 days" in trial
    assert "skúšobné obdobie" in trial and "založí skúšku" not in trial
    assert "for at most 30 days" not in trial
    addresses = re.findall(r"[\w.+-]+@[\w.-]+", block)
    assert addresses and all(a.endswith(".example") for a in addresses), addresses


@pytest.mark.parametrize("key", ["landing", "your_data"])
@pytest.mark.parametrize(
    "sk,en",
    [
        ("Ako Zdravomat používa vaše údaje z Google", "How Oncofiles uses your Google data"),
        (
            "dostaneme len vašu e-mailovú adresu a meno",
            "we receive only your e-mail address and name",
        ),
        (
            "len na čítanie dokumentov v priečinku, ktorý pripojíte",
            "only to read the documents in the folder you connect",
        ),
        (
            "Gmail a Google Kalendár: momentálne sa nepoužívajú.",
            "Gmail and Google Calendar: not used at the moment.",
        ),
        (
            "nikdy nepoužívame na trénovanie AI modelov",
            "never use your Google data to train AI models",
        ),
        ("vrátane požiadaviek Limited Use.", "including the Limited Use requirements."),
    ],
)
def test_google_data_block_states_the_use_in_both_languages(key, sk, en):
    block = _block("google-data", ALL_PAGES[key])
    assert any(sk in v for v in re.findall(r'\sdata-sk="([^"]*)"', block)), sk
    assert any(en in v for v in re.findall(r'\sdata-en="([^"]*)"', block)), en
    assert 'data-en-href="/privacy#google-api"' in block
    assert "(Claude, ChatGPT)" not in block


def test_google_data_block_sits_inside_privacy_on_home():
    privacy = _block("privacy")
    assert 'id="google-data"' in privacy
    assert _at("privacy") < _at("google-data") < _at("family")


def test_join_steps_send_first_then_ask():
    join = _block("join")
    steps = join[join.index('<ol class="try-steps"') : join.index("</ol>")]
    first = steps[steps.index("<li>") : steps.index("</li>")]
    assert first.index('data-when="mail"') < first.index("into a Google Drive folder.")
    assert "if it has no subfolders" in join
    assert "Ask in the chat on the web, or in Claude." in steps
    # U-080: the consent sentence sits next to the mail button; U-039: the
    # Google button goes through /start (which explains Google's warning first)
    actions = join[join.index('<p class="try-actions">') :]
    assert actions.index("data-welcome-mailto") < actions.index("By sending you agree to the")
    assert 'href="/dashboard"' not in join


@pytest.mark.parametrize("key", ["landing", "start"])
def test_google_consent_note_is_honest_in_both_languages(key):
    block = _block("google-consent", ALL_PAGES[key])
    for text in (
        "Sign-in happens on oncofiles.com.",
        "Google may warn that it has not verified the app yet",
        "asks for access to your whole Drive",
        "Prihlásenie prebehne na oncofiles.com",
        "spýta na prístup k celému vášmu Drive",
    ):
        assert text in block, (key, text)


def test_own_folder_always_carries_the_no_subfolders_condition():
    for key, text in ALL_PAGES.items():
        for old in (
            "v ktorom už správy máte",
            "already holds your documents",
            "one you already have",
        ):
            assert old not in text, (key, old)


@pytest.mark.parametrize("key,text", list(ALL_PAGES.items()))
def test_machine_verified_is_not_called_a_second_reading_of_every_document(key, text):
    for old in ("Double reading", "Dvojité čítanie", "second independent reading confirm"):
        assert old not in text, (key, old)


@pytest.mark.parametrize("key,text", list(ALL_PAGES.items()))
def test_chatgpt_is_never_described_as_working_in_metadata(key, text):
    head = text[: text.index("</head>")]
    for old in (
        "Works with Claude and ChatGPT",
        "Funguje s Claude a ChatGPT",
        "v Claude či ChatGPT.",
    ):
        assert old not in head, (key, old)


# ── Deep links ─────────────────────────────────────────────────────────────


def _hash_guard() -> str:
    start = SCRIPT.index("/* Deep links (#849)")
    return SCRIPT[start : SCRIPT.index("/* Showcase video (#830)")]


def test_deep_link_guard_scrolls_again_after_fonts_and_load():
    js = _hash_guard()
    assert "document.fonts.ready.then(settleHash)" in js
    assert "setTimeout(settleHash, 400)" in js
    assert "target.scrollIntoView({ behavior: 'instant', block: 'start' });" in js
    assert "scroll-padding-top: 76px;" in STYLE


def test_deep_link_guard_never_runs_after_user_interaction():
    js = _hash_guard()
    assert "if (userActed || location.hash.length < 2) return;" in js
    assert "['wheel', 'touchstart', 'keydown', 'pointerdown', 'mousedown']" in js
    assert js.count("userActed = ") == 2


def test_kept_blocks_get_a_target_outline_by_css_only():
    assert ".keep:target" in STYLE
    assert "location.hash" not in SCRIPT.replace("_hash_guard", "")[: SCRIPT.index("/* Deep links")]


# ── Page pairs ─────────────────────────────────────────────────────────────

NEW_PAIRS = {
    "start": ("/start", "/zacat"),
    "how_it_works": ("/how-it-works", "/ako-to-funguje"),
    "ask": ("/ask", "/pytajte-sa"),
    "use_cases": ("/use-cases", "/pouzitie"),
    "your_data": ("/your-data", "/vase-udaje"),
    "faq": ("/faq", "/otazky"),
    "about": ("/about", "/o-nas"),
}


def test_new_page_pairs_are_registered_routed_and_hashed():
    from oncofiles import csp_hashes, server, site_lang, site_pages

    routes = {getattr(r, "path", None) for r in server.mcp._additional_http_routes}
    for key, (en, sk) in NEW_PAIRS.items():
        page = site_lang.PAGE_BY_KEY[key]
        assert (page.en, page.sk, page.render) == (en, sk, True)
        assert key in site_pages.SHELL_PAGES
        assert en in routes and sk in routes
        assert en in csp_hashes.HASHED_PATHS and sk in csp_hashes.HASHED_PATHS


def test_new_paths_never_start_with_a_prefix_the_server_treats_specially():
    from oncofiles import site_lang

    special = (
        *site_lang.EXEMPT_PREFIXES,
        "/dashboard",
        "/demo",
        "/s/",
        "/q/",
        "/guide/",
        "/sk/",
        "/ingest/",
        "/mail-assets/",
        "/movement-atlas",
    )
    for en, sk in NEW_PAIRS.values():
        for path in (en, sk):
            assert not any(path == p.rstrip("/") or path.startswith(p) for p in special), path


# ── Unslop pass (#1645): first screen, plain copy, no decoration over text ──


def test_cookie_banner_is_never_capped_on_phones():
    """U-007: Decline and Accept are always fully visible (no inner scroll)."""
    for rule in re.findall(r"\.cookie-banner\s*\{([^}]*)\}", STYLE):
        assert "max-height" not in rule and "overflow" not in rule, rule


def test_no_decorative_circle_sits_under_text():
    """U-020: the hero coral circle, the #photos pseudo-circles and the coral
    circle next to the join links are gone."""
    assert "circle-coral" not in LANDING
    assert ".photos::before" not in STYLE and ".photos::after" not in STYLE


def test_hero_animation_starts_filed_stops_and_can_be_paused():
    """U-018: the animation runs two cycles and stops on the filed state, and a
    pause button (no inline handler) holds or restarts it (WCAG 2.2.2)."""
    hero = LANDING[_at("top") : _at("photos")]
    button = re.search(r'<button class="stage-pause"[^>]*>', hero).group(0)
    assert 'data-action="toggleStage"' in button and " hidden" in button
    assert 'data-sk="Zastaviť animáciu" data-en="Pause animation"' in button
    assert "play: ['Spustiť animáciu', 'Play animation']" in SCRIPT
    assert "toggleStage: toggleStage" in SCRIPT
    runs = re.findall(r"\.stage\.run [^{]*\{ animation:([^;]*);", STYLE)
    assert runs and not any("infinite" in r for r in runs), runs
    land = re.search(r"@keyframes land \{(.*?)\n\}", STYLE, re.S).group(1)
    assert "0%, 8% { opacity: 1;" in land and "55%, 100% { opacity: 1;" in land


def test_hero_has_one_filled_button_and_no_header_duplicate():
    """U-004 / U-039: with the mail path shown, the Drive button turns outline;
    the header button and demo link step back while the hero buttons show."""
    rule = '.hero-cta [data-when="mail"]:not([hidden]) ~ a.btn[data-when="open"]'
    assert rule + " { background: transparent;" in STYLE
    assert "document.body.classList.toggle('hero-cta-in-view'" in SCRIPT
    assert ".hero-cta-in-view .btn-nav" in STYLE
    nav = _nav()
    assert 'data-sk="Začať zadarmo" data-en="Start free"' in nav


@pytest.mark.parametrize("key,text", list(ALL_PAGES.items()))
def test_every_mail_button_has_the_consent_sentence_next_to_it(key, text):
    """U-080: a person who sends by e-mail agrees to the terms; the sentence and
    its link stand in the same block as every mail button."""
    for m in re.finditer(r"<a [^>]*data-welcome-mailto[^>]*>", text):
        near = text[m.start() : m.start() + 4000]
        assert "By sending you agree to the" in near, key


def test_every_google_entry_on_home_goes_through_start():
    """U-039: a Google button never skips /start (it prepares people for
    Google's unverified-app warning)."""
    for tag in re.findall(r'<a class="btn[^"]*"[^>]*>', _main(LANDING)):
        assert 'href="/dashboard"' not in tag, tag


def test_no_floating_bug_button_on_public_pages():
    """U-034 / U-025: the footer link opens the dialog, which warns that the
    report is public and names the support address."""
    for key, text in ALL_PAGES.items():
        assert 'id="bug-fab"' not in text, key
    footer = LANDING[LANDING.index("<footer") : LANDING.index("</footer>")]
    assert 'data-action="openBug"' in footer
    assert 'data-en="Report a problem (public, on GitHub)"' in footer
    assert "This report is public on GitHub" in LANDING
    assert "mailto:support@oncofiles.com" in LANDING and "mailto:podpora@zdravomat.sk" in LANDING
    assert "e.preventDefault();" in SCRIPT


def test_support_aliases_replace_the_personal_address():
    """U-135: "Write to us" goes to the brand's support alias on both sites."""
    for key, text in ALL_PAGES.items():
        assert "peter.fusek@instarea.sk" not in text, key


# U-118: typographic ornaments the visitor never types. Literal machine text
# (<pre>) and real Drive folder names ("00-inbox — nové skeny") are exempt.
_ORNAMENTS = re.compile(r"[›—–…·]")
_CURLY = re.compile(r"[“”‘’]")
_FOLDER_NAME = re.compile(r"^[0-9a-z-]+ — [a-záäčďéíĺľňóôŕšťúýž ]+$")
# May only shrink.
ORNAMENT_ALLOWLIST: set[tuple[str, str]] = set()


@pytest.mark.parametrize("key,text", list(ALL_PAGES.items()))
def test_bilingual_text_has_no_typographic_ornaments(key, text):
    body = text[text.index("<body") :]
    body = re.sub(r"<pre\b.*?</pre>", "", body, flags=re.S)  # literal machine text
    for lang, val in re.findall(r'\sdata-(sk|en)(?:-[a-z]+)?="([^"]*)"', body):
        if _FOLDER_NAME.match(val) or (key, val) in ORNAMENT_ALLOWLIST:
            continue
        assert not _ORNAMENTS.search(val), (key, lang, val[:120])
        if lang == "en":
            assert not _CURLY.search(val), (key, val[:120])


# U-138: no rule for a class no page uses. May only shrink.
UNUSED_CLASS_ALLOWLIST: set[str] = set()


def test_site_css_has_no_dead_class_rules():
    css = re.sub(r"/\*.*?\*/", "", STYLE.split("<style>")[-1], flags=re.S)
    css = re.sub(r"url\([^)]*\)|\d+\.\d+", "", css)
    classes = set(re.findall(r"\.([a-zA-Z][\w-]*)", css))
    corpus = ""
    for path in SRC.rglob("*"):
        if path.suffix in (".html", ".py", ".js", ".toml") and path.name != "site.css":
            corpus += path.read_text(encoding="utf-8", errors="ignore")
    unused = {c for c in classes if not re.search(rf"(?<![\w-]){re.escape(c)}(?![\w-])", corpus)}
    assert unused <= UNUSED_CLASS_ALLOWLIST, sorted(unused - UNUSED_CLASS_ALLOWLIST)


def test_thumb_targets_and_sticky_bar_scroll_padding():
    """U-152 / U-153: 44 px link targets on phones; a focused link never hides
    under the sticky bar."""
    assert "scroll-padding-bottom: calc(84px + env(safe-area-inset-bottom));" in STYLE
    assert ".foot-col a { min-height: 44px;" in STYLE
    assert "min-height: 36px" not in STYLE.split(".foot-col a")[-1].split("}")[0]


def test_link_cards_align_to_their_text_and_the_chapter_link_to_the_column():
    """U-086 / U-087."""
    assert ".link-cards { display: grid; gap: 20px; align-items: start;" in STYLE
    assert ".chapter-foot { margin: 8px auto 0;" in STYLE


def test_release_rows_show_a_link_cue_and_coming_soon_is_neutral():
    """U-129 / U-128."""
    assert ".rel-strip a span:last-child { text-decoration: underline;" in STYLE
    assert ".soon-line .soon { color: var(--ink-3); }" in STYLE


def test_home_setup_puts_try_it_first_and_names_the_faq_once():
    """U-122: the join band follows the chapter heading; the short FAQ follows
    with its own heading; U-109: the reports question is on home."""
    assert _at("setup") < _at("join") < _at("connect") < _at("faq")
    faq = _block("faq")
    assert 'data-en="Before you start: common questions"' in faq
    assert 'data-en="Which reports can it read?"' in faq
    assert "Do I need ChatGPT or another AI assistant?" not in faq


def test_ask_page_offers_the_directory_first():
    """U-054: the directory listing first, the manual steps folded, the jigsaw
    gone (U-089)."""
    ask = SUB["ask"]
    connect = _block("connect", ask)
    assert connect.index("https://claude.ai/directory/connectors/oncofiles") < connect.index(
        'class="by-hand"'
    )
    assert 'data-en="Add it by hand"' in connect
    assert 'class="puzzle"' not in ask

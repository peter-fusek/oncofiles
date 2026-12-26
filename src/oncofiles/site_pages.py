# ruff: noqa: E501  (page copy and HTML templates: one string per sentence)
"""One shared shell for the public pages (landing-v2 prototype).

The single long landing is split into the home page and seven subpages, each a
page pair of ``site_lang.PAGES`` (English path, Slovak slug). Every page is ONE
bilingual template (``data-sk`` / ``data-en`` twins), rendered per site by
``site_lang`` exactly like the landing; this module only assembles the HTML:

* shell partials in ``site/`` (``_header``, ``_footer``, ``_sticky``,
  ``_chrome``, ``_sprite``), page bodies in ``site/pages/<key>.html`` and
  single-source fragments in ``site/fragments/`` (the FAQ items, the Google
  data block, the provenance widget, the visit-brief mock, the EZK lines);
* ``<!--include:name-->`` markers (``<!--include:faq/<id> h=3-->`` sets the
  heading level of one FAQ item, so no page skips a level);
* ``href="@<page key>#frag"`` macros: a link to a page pair, written once,
  becomes ``href`` + the ``data-sk-href`` / ``data-en-href`` twins (correct
  with the Slovak site on or off, and for the client-side language switch);
* JSON-LD per page and language (``data-ld-lang`` blocks, ``site_lang`` keeps
  the page's own), the FAQPage always built from the visible ``details.qa``
  items (``site_lang.faq_entries``);
* ``/site.css`` and ``/site.js`` with a content-hash ``?v=`` (no inline style,
  no inline handler; the only inline script is the hashed early-language one).

No route lives here; ``server.py`` serves the pages and assets.
"""

from __future__ import annotations

import hashlib
import html as _html
import json
import re
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from oncofiles import site_lang
from oncofiles.connect_guide import CLAUDE_DIRECTORY_URL

_PKG = Path(__file__).parent
SITE_DIR = _PKG / "site"
ORIGIN = site_lang.LEGACY_ORIGIN  # JSON-LD and head URLs; site_lang maps them per host

ASSETS = {
    "/site.css": ("site.css", "text/css; charset=utf-8"),
    "/site.js": ("site.js", "application/javascript; charset=utf-8"),
}

_INCLUDE_RE = re.compile(r"<!--include:([a-z0-9_/-]+)(?:\s+h=([2-5]))?-->")
_HREF_RE = re.compile(r'href="@([a-z_]+)(#[A-Za-z0-9_-]*)?"')
_SECTION_RE = re.compile(
    r'<section class="sub-sec[^"]*" id="([a-z0-9-]+)"[^>]*>\s*'
    r'<h2[^>]*?data-sk="([^"]*)" data-en="([^"]*)"'
)
_ID_RE = re.compile(r'\sid="([A-Za-z][A-Za-z0-9_-]*)"')

# The early-language script of every public page (hashed by csp_hashes, so its
# text is identical everywhere): restores a stored language before paint and
# marks scripting as available (the menu disclosure needs it).
EARLY_SCRIPT = """  <script>
    (function(){
      var d=document.documentElement;d.className+=(d.className?' ':'')+'js';
      var url=null;try{var p=new URLSearchParams(location.search).get('lang');if(p==='en'||p==='sk')url=p;}catch(e){}
      var l=url;try{l=l||localStorage.getItem('oncofiles_lang');}catch(e){}
      if(l==='en')d.lang='en';
    })();
  </script>"""


# ── assets ───────────────────────────────────────────────────────────────────


@lru_cache(maxsize=8)
def asset_bytes(path: str) -> tuple[bytes, str]:
    name, media = ASSETS[path]
    return (_PKG / name).read_bytes(), media


@lru_cache(maxsize=8)
def asset_version(path: str) -> str:
    return hashlib.sha256(asset_bytes(path)[0]).hexdigest()[:10]


# ── includes and link macros ─────────────────────────────────────────────────


@lru_cache(maxsize=128)
def _read(name: str) -> str:
    """A shell partial or page body (``site/``), else a fragment
    (``site/fragments/``)."""
    path = SITE_DIR / f"{name}.html"
    if not path.is_file():
        path = SITE_DIR / "fragments" / f"{name}.html"
    return path.read_text(encoding="utf-8")


def _href_twins(m: re.Match) -> str:
    key, frag = m.group(1), m.group(2) or ""
    page = site_lang.PAGE_BY_KEY[key]
    en = page.en or "/"
    sk = page.route_sk or page.sk or en
    if en == sk:
        return f'href="{en}{frag}"'
    return f'href="{sk}{frag}" data-sk-href="{sk}{frag}" data-en-href="{en}{frag}"'


def expand(text: str, depth: int = 0) -> str:
    """Includes (recursively, at most three levels) and ``@`` link macros."""

    def include(m: re.Match) -> str:
        name, level = m.group(1), m.group(2)
        part = _read(name)
        if "{h}" in part:
            part = part.replace("{h}", level or ("3" if name.startswith("faq/") else "4"))
        return expand(part, depth + 1) if depth < 3 else part

    text = _INCLUDE_RE.sub(include, text)
    return _HREF_RE.sub(_href_twins, text)


def ids_of(text: str) -> frozenset[str]:
    return frozenset(_ID_RE.findall(text))


# ── registry ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ShellPage:
    key: str
    nav: str | None
    crumb: tuple[str, str]  # (sk, en) breadcrumb / nav label
    title: tuple[str, str]
    description: tuple[str, str]
    h1: tuple[str, str]
    lead: str  # bilingual HTML (twins inside)
    sticky: bool = True
    faq: tuple[str, ...] = ()
    next_step: tuple[str, str, str] | None = None  # (href macro, sk, en)
    ld_type: str = "WebPage"
    closing: bool = True
    extra_ids: tuple[str, ...] = field(default_factory=tuple)
    band_extra: str = ""  # actions under the lead (bilingual HTML, link macros allowed)


def _t(sk: str, en: str, tag: str = "span", cls: str = "") -> str:
    c = f' class="{cls}"' if cls else ""
    return (
        f'<{tag}{c} data-sk="{_html.escape(sk)}" data-en="{_html.escape(en)}">'
        f"{_html.escape(sk, quote=False)}</{tag}>"
    )


# Support addresses per brand (maintainer decision 2026-12-26, #1645): Google
# Workspace aliases of the same inbox; never the sender of any mail.
SUPPORT = {"sk": "podpora@zdravomat.sk", "en": "support@oncofiles.com"}
SUPPORT_LINK = (
    f'<a href="mailto:{SUPPORT["sk"]}" data-sk-href="mailto:{SUPPORT["sk"]}" '
    f'data-en-href="mailto:{SUPPORT["en"]}" data-sk="{SUPPORT["sk"]}" '
    f'data-en="{SUPPORT["en"]}">{SUPPORT["sk"]}</a>'
)


# /start band (#1645, U-032, U-013): the e-mail box and the Google button under
# the lead. From 760 px the mail button opens Gmail compose (site.js); on phones
# it is a mailto with "Open in Gmail" next to it. The address is filled in from
# /api/public-config, never in this markup.
START_ACTIONS = """<div class="band-actions">
        <div class="copy-row" data-when="mail" hidden>
          <a class="btn" data-welcome-mailto data-sk="Poslať fotky z Gmailu" data-en="Send photos from Gmail">Poslať fotky z Gmailu</a>
          <p class="copy-addr"><a data-welcome-address></a> <button type="button" class="btn btn-ghost btn-small" data-action="copyWelcomeAddress" data-sk="Kopírovať adresu" data-en="Copy address">Kopírovať adresu</button> <a class="gmail-link" data-welcome-gmail rel="noreferrer noopener" target="_blank" data-sk="Otvoriť v Gmaile" data-en="Open in Gmail">Otvoriť v Gmaile</a></p>
          <p class="consent-line"><span data-sk="Len z adresy @gmail.com. Poslaním súhlasíte s" data-en="From an @gmail.com address only. By sending you agree to the">Len z adresy @gmail.com. Poslaním súhlasíte s</span> <a href="@terms" data-sk="podmienkami používania" data-en="terms of use">podmienkami používania</a><span data-sk="." data-en=".">.</span></p>
          <span class="sr-only" id="copy-live" aria-live="polite"></span>
        </div>
        <p class="try-actions"><a class="btn" href="/dashboard" data-when="open" data-sk="Pokračovať na prihlásenie cez Google" data-en="Continue to Google sign-in">Pokračovať na prihlásenie cez Google</a></p>
      </div>"""


SHELL_PAGES: dict[str, ShellPage] = {
    "start": ShellPage(
        key="start",
        nav="start",
        crumb=("Vyskúšať", "Try it"),
        title=(
            "Ako poslať lekárske správy: e-mailom alebo cez Google Drive",
            "Send medical reports by e-mail or Google Drive | Oncofiles",
        ),
        description=(
            "Odfoťte správu a pošlite ju z Gmailu, alebo si dajte vytvoriť priečinok na Google "
            "Drive. Čo ukáže Google a čo platí po 30-dňovom skúšobnom období.",
            "Photograph a report and send it from Gmail, or let us create a Google Drive folder. "
            "What Google shows at sign-in and what applies after the 30-day trial.",
        ),
        h1=("Ako začať so svojimi správami", "How to start with your own reports"),
        lead=_t(
            "Najprv pošlite dokumenty: e-mailom z Gmailu, alebo do priečinka na Google Drive. "
            "Začnite s tromi až piatimi poslednými správami a pozrite si, ako sa prečítali. "
            "Zadarmo do 500 dokumentov na pacienta, bez kreditnej karty.",
            "First send documents: by e-mail from Gmail, or into a Google Drive folder. Start with "
            "three to five recent reports and see how they were read. Free up to 500 documents "
            "per patient, no credit card.",
            "p",
            "page-lead",
        ),
        sticky=False,
        closing=False,
        # U-032: the person who chose "try" gets the actions on the first screen
        band_extra=START_ACTIONS,
    ),
    "how_it_works": ShellPage(
        key="how_it_works",
        nav="how_it_works",
        crumb=("Ako to funguje", "How it works"),
        title=(
            "Ako Zdravomat číta správy a odkiaľ je každá hodnota",
            "How Oncofiles reads reports and where each value comes from",
        ),
        description=(
            "Lokálny model na našom serveri na Slovensku správy prečíta, pomenuje a zaradí. Pri "
            "každej hodnote je dátum odberu, strana, riadok a stav overenia.",
            "A local model on our own server in Slovakia reads, names and files your reports. "
            "Every value has its sample date, page, line and verification state.",
        ),
        h1=(
            "Od fotky správy po odpoveď so zdrojom",
            "From a photo of a report to an answer with its source",
        ),
        lead=_t(
            "Prečítanie trvá aj niekoľko minút na stranu; každá hodnota si pamätá stranu a riadok.",
            "Reading takes up to several minutes per page; every value keeps its page and line.",
            "p",
            "page-lead",
        ),
        faq=("ask-verified", "ask-states", "delete-drive", "slovak-reports", "visit-recording"),
        next_step=("@ask", "Ďalej: ako sa pýtať", "Next: how to ask"),
    ),
    "ask": ShellPage(
        key="ask",
        nav="ask",
        crumb=("Pýtajte sa", "Ask"),
        title=(
            "Pýtajte sa na svoje lekárske správy v chate | Zdravomat",
            "Ask about your medical reports, with sources | Oncofiles",
        ),
        description=(
            "Chat na webe odpovedá len z vašich správ a pri odpovedi ukáže zdroj; ChatGPT netreba. "
            "Claude pripojíte cez konektor zdravomat.sk/mcp.",
            "The chat on the web answers only from your reports and shows the source; no ChatGPT "
            "needed. Connect Claude with oncofiles.com/mcp.",
        ),
        h1=(
            "Pýtajte sa v chate na webe alebo v Claude",
            "Ask in the chat on the web, or in Claude",
        ),
        lead=_t(
            "Na chat na webe netreba žiadnu inú AI aplikáciu: po prihlásení sa pýtate vlastnými "
            "slovami a pri každej odpovedi vidíte dokument a stranu. Ak používate Claude, pripojíte "
            "doň Zdravomat za pár minút. ChatGPT pripravujeme.",
            "The chat on the web needs no other AI app: after signing in you ask in your own words "
            "and see the document and page with every answer. If you use Claude, you connect "
            "Oncofiles to it in a few minutes. ChatGPT is coming soon.",
            "p",
            "page-lead",
        ),
        faq=("connect-claude", "disconnect", "need-chatgpt"),
        next_step=(
            "@use_cases",
            "Ďalej: príklady",
            "Next: examples",
        ),
    ),
    "use_cases": ShellPage(
        key="use_cases",
        nav="use_cases",
        crumb=("Príklady", "Examples"),
        title=(
            "Príklady použitia Zdravomatu: pred kontrolou aj bežné nálezy",
            "Oncofiles examples: visit brief, charts, everyday findings",
        ),
        description=(
            "Prehľad pred návštevou lekára na jednu stranu, graf hodnôt v Claude a skutočný "
            "prípad autora: nielen onkológia, aj bežné nálezy.",
            "A one-page brief before a doctor's visit, a chart of your values in Claude, and the "
            "author's real case: not only oncology.",
        ),
        h1=(
            "Príklady: prehľad pred návštevou, grafy v Claude, bežné nálezy",
            "Examples: the visit brief, charts in Claude, everyday findings",
        ),
        lead=_t(
            "Ukážky na vymyslenej pacientke a jeden skutočný prípad autora: pred kontrolou "
            "u lekára, dlhodobý prehľad hodnôt v Claude a nielen onkológia.",
            "Examples on an invented patient and one real case from the author: before a doctor's "
            "visit, a long-term view of values in Claude, and not only oncology.",
            "p",
            "page-lead",
        ),
        faq=("not-only-oncology", "treatment-advice"),
        next_step=("@your_data", "Ďalej: kde sú vaše údaje", "Next: where your data is"),
    ),
    "your_data": ShellPage(
        key="your_data",
        nav="your_data",
        crumb=("Vaše údaje", "Your data"),
        title=(
            "Kde sú vaše lekárske správy a kto ich vidí | Zdravomat",
            "Where your records are stored and who sees them | Oncofiles",
        ),
        description=(
            "Originály zostanú vo vašom Google Drive, čítanie beží na našom serveri na Slovensku. "
            "Všetko si stiahnete ako ZIP a na požiadanie údaje vymažeme.",
            "The originals stay in your Google Drive; reading runs on our own server in Slovakia. "
            "Download everything as a ZIP; we delete data on request.",
        ),
        h1=(
            "Kde sú vaše údaje, kto ich vidí a ako odísť",
            "Where your data is, who sees it, and how to leave",
        ),
        lead=(
            '<p class="page-lead">'
            + _t(
                "V skratke a bez právničiny: originály sú vo vašom Google Drive, čítanie beží na "
                "našom vlastnom serveri v EÚ (Slovensko) a do Claude ide len to, na čo sa tam sami "
                "spýtate. Presné znenie je v",
                "In short and in plain words: the originals are in your Google Drive, reading runs "
                "on our own server in the EU (Slovakia), and only what you ask about in Claude goes "
                "to Claude. The exact wording is in the",
            )
            + ' <a href="@privacy" data-sk="zásadách ochrany osobných údajov" '
            'data-en="privacy policy">zásadách ochrany osobných údajov</a>' + _t(".", ".") + "</p>"
        ),
        faq=("where-stored", "cloud-ai", "delete-drive", "download-delete", "self-host"),
        next_step=("@start", "Ďalej: ako začať", "Next: how to start"),
    ),
    "faq": ShellPage(
        key="faq",
        nav="faq",
        crumb=("Otázky", "FAQ"),
        title=(
            "Časté otázky o Zdravomate: cena, údaje, ChatGPT, EZK",
            "Oncofiles FAQ: cost, your data, AI assistants, deletion",
        ),
        description=(
            "Odpovede na to, na čo sa ľudia pýtajú najčastejšie: či treba ChatGPT, kde sú údaje, "
            "koľko to stojí, EZK a ako všetko vymazať.",
            "Answers to what people ask most: whether you need ChatGPT, where the data is, what it "
            "costs, Slovak EZK records, deleting everything.",
        ),
        h1=("Časté otázky", "Frequently asked questions"),
        lead=(
            '<p class="page-lead">'
            + _t(
                "Odpovede na to, na čo sa ľudia pýtajú najčastejšie. Nenašli ste odpoveď? "
                "Napíšte nám na",
                "Answers to what people ask us most often. Didn't find yours? Write to us at",
            )
            + " "
            + SUPPORT_LINK
            + _t(".", ".")
            + "</p>"
        ),
        next_step=(
            "mailto:",
            "Nenašli ste odpoveď? Napíšte nám",
            "Didn't find your answer? Write to us",
        ),
        ld_type="FAQPage",
    ),
    "about": ShellPage(
        key="about",
        nav="about",
        crumb=("O nás", "About"),
        title=(
            "Kto stojí za Zdravomatom a čo pripravujeme",
            "Who builds Oncofiles and what comes next",
        ),
        description=(
            "Prečo Zdravomat vznikol, kto ho vyvíja a prevádzkuje, čo funguje dnes a čo plánujeme.",
            "Why Oncofiles exists, who builds and runs it, what works today and what is planned.",
        ),
        h1=("Kto Zdravomat robí a čo pripravujeme", "Who makes Oncofiles and what comes next"),
        lead="",
        sticky=False,
        faq=("cost",),
        next_step=("@start", "Ďalej: ako začať", "Next: how to start"),
        ld_type="AboutPage",
    ),
    # #1645 (decision B1): the topic pages, rebuilt true to production
    "oncology": ShellPage(
        key="oncology",
        nav=None,
        crumb=("Onkológia", "Oncology"),
        title=(
            "Lekárske správy onkologického pacienta | Zdravomat",
            "A cancer patient's medical reports in one place | Oncofiles",
        ),
        description=(
            "Výsledky krvi, popisy CT a MR a lekárske správy v jednom priečinku na Google Drive. "
            "Pri každej hodnote vidíte správu a stranu, z ktorej je.",
            "Blood results, CT and MRI descriptions and doctors' reports in one Google Drive "
            "folder. Each value shows the report and page it came from.",
        ),
        h1=(
            "Lekárske správy onkologického pacienta na jednom mieste",
            "A cancer patient's medical reports in one place",
        ),
        lead=_t(
            "Zdravomat správy prečíta, pomenuje a zaradí vo vašom Google Drive a pri každej "
            "hodnote si pamätá stranu a riadok, z ktorého je.",
            "Oncofiles reads the reports, names them and files them in your own Google Drive, and "
            "remembers the page and line every value came from.",
            "p",
            "page-lead",
        ),
        sticky=False,
        faq=("treatment-advice", "ask-verified", "family"),
    ),
    "eu": ShellPage(
        key="eu",
        nav=None,
        crumb=("Slovensko a EÚ", "Europe"),
        title=(
            "Lekárske správy číta náš server v EÚ | Zdravomat",
            "Cancer records read on our own server in the EU | Oncofiles",
        ),
        description=(
            "Správy zostávajú vo vašom Google Drive, číta ich lokálny model na našom serveri na "
            "Slovensku a pýtate sa v chate na webe alebo v Claude.",
            "Reports stay in your Google Drive, a local model on our own server in Slovakia reads "
            "them, and you ask in the chat on the web or in Claude.",
        ),
        h1=(
            "Lekárske správy, ktoré číta náš server v EÚ",
            "Medical reports read on our own server in the EU",
        ),
        lead=_t(
            "Originály zostávajú vo vašom Google Drive. Číta ich lokálny model na našom serveri "
            "na Slovensku.",
            "The originals stay in your Google Drive. A local model on our own server in Slovakia "
            "reads them.",
            "p",
            "page-lead",
        ),
        sticky=False,
        faq=("where-stored", "cloud-ai", "why-oncofiles-com"),
    ),
}


# ── page pieces ──────────────────────────────────────────────────────────────


def _head(p: ShellPage) -> str:
    page = site_lang.PAGE_BY_KEY[p.key]
    url = ORIGIN + (page.en or "/")
    sk_url = ORIGIN + (page.route_sk or page.sk or "/")
    e = _html.escape
    title_sk, title_en = p.title
    desc_sk, desc_en = p.description
    return f"""<!DOCTYPE html>
<html lang="sk">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
{EARLY_SCRIPT}
  <script src="/consent.js" defer></script>
  <title data-sk="{e(title_sk)}" data-en="{e(title_en)}">{e(title_sk, quote=False)}</title>
  <meta name="description" content="{e(desc_en)}" data-sk="{e(desc_sk)}" data-en="{e(desc_en)}">
  <meta property="og:title" content="{e(title_en)}" data-sk="{e(title_sk)}" data-en="{e(title_en)}">
  <meta property="og:description" content="{e(desc_en)}" data-sk="{e(desc_sk)}" data-en="{e(desc_en)}">
  <meta property="og:type" content="website">
  <meta property="og:url" content="{url}">
  <meta property="og:site_name" content="Oncofiles">
  <meta property="og:image" content="{ORIGIN}/og-image.png">
  <meta property="og:locale" content="sk_SK">
  <meta property="og:locale:alternate" content="en_US">
  <meta name="twitter:card" content="summary_large_image">
  <meta name="twitter:image" content="{ORIGIN}/og-image.png">
  <meta name="twitter:title" content="{e(title_en)}" data-sk="{e(title_sk)}" data-en="{e(title_en)}">
  <meta name="twitter:description" content="{e(desc_en)}" data-sk="{e(desc_sk)}" data-en="{e(desc_en)}">
  <meta name="theme-color" content="#000059">
  <link rel="icon" type="image/svg+xml" href="/favicon.svg">
  <link rel="apple-touch-icon" href="/apple-touch-icon.png">
  <link rel="canonical" href="{url}">
  <link rel="alternate" hreflang="sk" href="{sk_url}">
  <link rel="alternate" hreflang="en" href="{url}">
  <link rel="alternate" hreflang="x-default" href="{url}">
  <link rel="alternate" type="text/plain" href="/llms.txt" title="llms.txt">
  <link rel="preload" href="/fonts/dm-sans-v17-latin.woff2" as="font" type="font/woff2" crossorigin>
  <link rel="preload" href="/fonts/outfit-v15-latin-700.woff2" as="font" type="font/woff2" crossorigin>
  <link rel="stylesheet" href="/fonts/fonts.css">
  <link rel="stylesheet" href="/site.css?v={{{{CSS_V}}}}">
  <script src="/site.js?v={{{{JS_V}}}}" defer></script>
<!--jsonld-->
</head>
<body data-page="{p.key}">
"""


def _band(p: ShellPage) -> str:
    sk, en = p.crumb
    return f"""  <section class="page-band tone-navy" id="band">
    <div class="wrap">
      <nav class="crumbs" aria-label="Navigačná cesta" data-sk-label="Navigačná cesta" data-en-label="Breadcrumb">
        <ol>
          <li class="crumb-home"><a href="/"><span class="crumb-back" aria-hidden="true">‹ </span>{_t("Zdravomat", "Oncofiles")}</a></li>
          <li class="crumb-here" aria-current="page">{_t(sk, en)}</li>
        </ol>
      </nav>
      {_t(p.h1[0], p.h1[1], "h1")}
      {p.lead}
      {p.band_extra}
    </div>
  </section>
"""


def _toc(body: str) -> str:
    rows = _SECTION_RE.findall(body)
    if not rows:
        return "", ""
    items = "".join(
        f'<li><a href="#{sid}" data-sk="{sk}" data-en="{en}">{sk}</a></li>' for sid, sk, en in rows
    )
    label = _t("Na tejto stránke", "On this page")
    rail = (
        '<aside class="toc-rail"><nav class="toc" aria-label="Na tejto stránke" '
        'data-sk-label="Na tejto stránke" data-en-label="On this page">'
        f'<p class="toc-h">{label}</p><ol>{items}</ol></nav></aside>'
    )
    mobile = f'<details class="toc-m"><summary>{label}</summary><ol>{items}</ol></details>'
    return rail, mobile


def _questions(p: ShellPage) -> str:
    if not p.faq:
        return ""
    items = "\n".join(f"<!--include:faq/{fid} h=3-->" for fid in p.faq)
    return f"""      <section class="sub-sec" id="questions">
        {_t("Otázky k tejto téme", "Questions on this topic", "h2")}
        <div class="faq">
{items}
        </div>
      </section>
"""


def _closing(p: ShellPage, with_next: bool = True) -> str:
    if not p.closing:
        return ""
    nxt = ""
    if p.next_step and with_next:
        href, sk, en = p.next_step
        if href == "mailto:":
            href_attr = (
                f'href="mailto:{SUPPORT["sk"]}" data-sk-href="mailto:{SUPPORT["sk"]}" '
                f'data-en-href="mailto:{SUPPORT["en"]}"'
            )
        else:
            href_attr = f'href="{href}"'
        nxt = (
            f'<p class="closing-next"><a class="go" {href_attr} data-sk="{sk}" '
            f'data-en="{en}">{sk}</a></p>'
        )
    text = _t(
        "Vyskúšajte to s vlastnými správami alebo si najprv pozrite ukážku s vymyslenou pacientkou.",
        "Try it with your own reports, or first look at the demo with an invented patient.",
        "p",
    )
    return f"""  <section class="closing tone-navy" id="closing">
    <div class="wrap">
      {nxt}
      {text}
      <p class="try-actions">
        <a class="btn" href="@start" data-sk="Začať zadarmo" data-en="Start free">Začať zadarmo</a>
        <a class="btn btn-ghost" href="/demo" data-demo-cta data-sk="Pozrieť ukážku" data-en="See the demo">Pozrieť ukážku</a>
      </p>
    </div>
  </section>
"""


def _header(nav: str | None) -> str:
    text = _read("_header")
    if nav:
        text = text.replace(f'data-nav="{nav}"', f'data-nav="{nav}" aria-current="page"')
    return text


def _releases_strip(n: int) -> str:
    from oncofiles import releases

    rows = []
    for entry in releases.published(audience="patients")[:n]:
        sk_day = releases.format_day(entry.day, "sk")
        en_day = releases.format_day(entry.day, "en")
        rows.append(
            f'<li><a href="@changelog#{entry.id}">'
            f'<span class="rel-day" data-sk="{sk_day}" data-en="{en_day}">{sk_day}</span> '
            f"{_t(entry.title['sk'], entry.title['en'])}</a></li>"
        )
    return '<ol class="rel-strip">' + "".join(rows) + "</ol>"


def _newest() -> tuple[str, str]:
    from oncofiles import releases

    entries = releases.published()
    if not entries:
        return "", ""
    day = entries[0].day
    return releases.format_day(day, "sk"), releases.format_day(day, "en")


def finish(text: str) -> str:
    """Placeholders of an expanded page (asset versions, footer date,
    release strip)."""
    sk_day, en_day = _newest()
    text = text.replace("{{CSS_V}}", asset_version("/site.css"))
    text = text.replace("{{JS_V}}", asset_version("/site.js"))
    text = text.replace("{{NEWEST_SK}}", sk_day).replace("{{NEWEST_EN}}", en_day)
    text = text.replace("{{CLAUDE_DIRECTORY_URL}}", CLAUDE_DIRECTORY_URL)
    text = re.sub(r"<!--releases:(\d)-->", lambda m: expand(_releases_strip(int(m.group(1)))), text)
    return text


# ── JSON-LD ──────────────────────────────────────────────────────────────────

BRAND = {"sk": "Zdravomat", "en": "Oncofiles"}
OTHER_SITE = {"sk": ORIGIN + "/", "en": "https://zdravomat.sk/"}
APP_DESCRIPTION = {
    "en": (
        "Send medical reports and lab results by e-mail or into a Google Drive folder, then ask "
        "about them in the chat on the website or in Claude (ChatGPT coming soon). Every number "
        "comes with the report and page it is from. A local model on our own server in the EU "
        "(Slovakia) reads the documents. Oncofiles does not interpret results, diagnose or "
        "recommend treatment."
    ),
    "sk": (
        "Lekárske správy a výsledky krvi pošlete e-mailom alebo do priečinka na Google Drive "
        "a potom sa na ne spýtate v chate na webe alebo v Claude (ChatGPT pripravujeme). Pri "
        "každom čísle uvidíte správu a stranu, z ktorej je. Dokumenty číta lokálny model na našom "
        "serveri v EÚ (Slovensko). Zdravomat výsledky nehodnotí, nestanovuje diagnózy "
        "a nenavrhuje liečbu."
    ),
}
FEATURES = {
    "en": [
        "Documents by e-mail (a free 30-day trial from a Gmail address) or from a Google Drive folder",
        "Local model on our own server in the EU (Slovakia); no cloud AI in background processing",
        "Every lab value with its sample date, source document, page, printed line and verification state",
        "Chat on the website that answers only from the patient's documents, with sources",
        "One-page brief before a doctor's visit: what is new since the last visit",
        "Connector for Claude via MCP; ChatGPT coming soon",
        "Apple Health import; FHIR R4 read, search and export through the tools",
        "Download of all data as a ZIP; deletion on request",
    ],
    "sk": [
        "Dokumenty e-mailom (30-dňové skúšobné obdobie zadarmo z adresy Gmail) alebo z priečinka na Google Drive",
        "Lokálny model na našom serveri v EÚ (Slovensko); pri spracovaní na pozadí žiadna cloudová AI",
        "Každá laboratórna hodnota s dátumom odberu, zdrojovým dokumentom, stranou, vytlačeným riadkom a stavom overenia",
        "Chat na webe, ktorý odpovedá len z dokumentov pacienta, so zdrojmi",
        "Prehľad pred návštevou lekára na jednu stranu: čo je nové od poslednej návštevy",
        "Konektor pre Claude cez MCP; ChatGPT pripravujeme",
        "Import z Apple Health; FHIR R4 (čítanie, vyhľadávanie a export cez nástroje)",
        "Stiahnutie všetkých údajov ako ZIP; vymazanie na požiadanie",
    ],
}
OFFER = {
    "en": "Free up to 500 documents per patient",
    "sk": "Zadarmo do 500 dokumentov na pacienta, bez kreditnej karty.",
}
AUDIENCE = {"en": "patients and caregivers", "sk": "pacienti a ich blízki"}
HOME = {"en": "Home", "sk": "Úvod"}


def _faq_node(html_text: str, lang: str) -> dict | None:
    entries = site_lang.faq_entries(html_text, lang)
    if not entries:
        return None
    return {
        "@context": "https://schema.org",
        "@type": "FAQPage",
        "mainEntity": [
            {"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}}
            for q, a in entries
        ],
    }


def _block(nodes: list[dict], lang: str) -> str:
    body = json.dumps(nodes, ensure_ascii=False, indent=2).replace("</", "<\\/")
    return f'  <script type="application/ld+json" data-ld-lang="{lang}">\n{body}\n  </script>'


def landing_jsonld(html_text: str, title: dict[str, str], description: dict[str, str]) -> str:
    out = []
    for lang in ("en", "sk"):
        nodes = [
            {
                "@context": "https://schema.org",
                "@type": "WebSite",
                "@id": ORIGIN + "/#website",
                "name": BRAND[lang],
                "alternateName": BRAND["en" if lang == "sk" else "sk"],
                "url": ORIGIN + "/",
                "inLanguage": lang,
                "publisher": {"@id": ORIGIN + "/#org"},
            },
            {
                "@context": "https://schema.org",
                "@type": "Organization",
                "@id": ORIGIN + "/#org",
                "name": BRAND[lang],
                **({"alternateName": BRAND["en"]} if lang == "sk" else {}),
                "url": ORIGIN + "/",
                "logo": ORIGIN + "/icon-512.png",
                "sameAs": [OTHER_SITE[lang], "https://github.com/peter-fusek/oncofiles"],
                "founder": {
                    "@type": "Person",
                    "name": "Peter Fusek",
                    "url": "https://github.com/peter-fusek",
                },
                "contactPoint": {
                    "@type": "ContactPoint",
                    "contactType": "customer support",
                    "email": SUPPORT[lang],
                    "availableLanguage": ["Slovak", "English"],
                },
            },
            {
                "@context": "https://schema.org",
                "@type": "SoftwareApplication",
                "@id": ORIGIN + "/#app",
                "name": BRAND[lang],
                **({"alternateName": BRAND["en"]} if lang == "sk" else {}),
                "inLanguage": lang,
                "applicationCategory": "HealthApplication",
                "operatingSystem": "Web",
                "url": ORIGIN + "/",
                "image": ORIGIN + "/og-image.png",
                "description": APP_DESCRIPTION[lang],
                "featureList": FEATURES[lang],
                "offers": {
                    "@type": "Offer",
                    "price": "0",
                    "priceCurrency": "EUR",
                    "description": OFFER[lang],
                },
                "license": "https://opensource.org/licenses/MIT",
                "codeRepository": "https://github.com/peter-fusek/oncofiles",
                "sameAs": [OTHER_SITE[lang], "https://github.com/peter-fusek/oncofiles"],
            },
            {
                "@context": "https://schema.org",
                "@type": "WebPage",
                "@id": ORIGIN + "/#webpage",
                "url": ORIGIN + "/",
                "name": title[lang],
                "description": description[lang],
                "isPartOf": {"@id": ORIGIN + "/#website"},
                "about": {"@id": ORIGIN + "/#app"},
                "audience": {"@type": "Audience", "audienceType": AUDIENCE[lang]},
                "inLanguage": lang,
            },
        ]
        faq = _faq_node(html_text, lang)
        if faq:
            nodes.append(faq)
        out.append(_block(nodes, lang))
    return "\n".join(out)


def page_jsonld(p: ShellPage, html_text: str) -> str:
    page = site_lang.PAGE_BY_KEY[p.key]
    url = ORIGIN + (page.en or "/")
    out = []
    for lang in ("sk", "en"):
        idx = 0 if lang == "sk" else 1
        crumbs = {
            "@context": "https://schema.org",
            "@type": "BreadcrumbList",
            "itemListElement": [
                {"@type": "ListItem", "position": 1, "name": BRAND[lang], "item": ORIGIN + "/"},
                {"@type": "ListItem", "position": 2, "name": p.crumb[idx], "item": url},
            ],
        }
        faq = _faq_node(html_text, lang)
        nodes: list[dict] = []
        if p.ld_type == "FAQPage":
            if faq:
                faq["url"] = url
                faq["name"] = p.h1[idx]
                faq["inLanguage"] = lang
                nodes.append(faq)
            nodes.append(crumbs)
        else:
            main = {
                "@context": "https://schema.org",
                "@type": p.ld_type,
                "@id": url + "#webpage",
                "url": url,
                "name": p.h1[idx],
                "description": p.description[idx],
                "isPartOf": {"@id": ORIGIN + "/#website"},
                "inLanguage": lang,
            }
            if p.ld_type == "AboutPage":
                main["about"] = {"@id": ORIGIN + "/#org"}
            nodes += [main, crumbs]
            if faq:
                nodes.append(faq)
        out.append(_block(nodes, lang))
    return "\n".join(out)


def strip_ld(text: str, lang: str) -> str:
    """The page without its JSON-LD block of ``lang`` (served while the Slovak
    site is off: the template then carries only the English graph)."""
    return re.sub(
        rf'\s*<script type="application/ld\+json" data-ld-lang="{lang}">.*?</script>',
        "",
        text,
        flags=re.S,
    )


# ── whole pages ──────────────────────────────────────────────────────────────


@lru_cache(maxsize=16)
def render(key: str) -> str:
    """The bilingual template of one shell page (site_lang renders it per site)."""
    p = SHELL_PAGES[key]
    body = _page_body(p)
    rail, mobile_toc = _toc(body)
    parts = [
        _head(p),
        '  <a class="skip" href="#main" data-sk="Preskočiť na obsah" data-en="Skip to content">'
        "Preskočiť na obsah</a>\n",
        _read("_sprite"),
        _header(p.nav),
        '  <main id="main">\n',
        _band(p),
        f'  <div class="wrap page-grid">\n    {rail}\n    <div class="page-body">\n      {mobile_toc}\n',
        body,
        "    </div>\n  </div>\n",
        _closing(p),
        "  </main>\n",
        _read("_footer"),
        _read("_sticky") if p.sticky else "",
        _read("_chrome"),
        "</body>\n</html>\n",
    ]
    text = finish(expand("".join(parts)))
    return text.replace("<!--jsonld-->", page_jsonld(p, text), 1)


def body_of(key: str) -> str:
    """The expanded body of a page, for anchor checks (no JSON-LD, no releases)."""
    if key == "landing":
        return expand((_PKG / "landing.html").read_text(encoding="utf-8"))
    p = SHELL_PAGES[key]
    return _page_body(p) + _closing(p)


def _page_body(p: ShellPage) -> str:
    """The page's own body with its "Questions on this topic" block, placed at
    the body's ``<!--questions-->`` marker, else at its end."""
    body = _read(f"pages/{p.key}")
    questions = _questions(p)
    if "<!--questions-->" in body:
        body = body.replace("<!--questions-->", questions, 1)
    else:
        body += questions
    return expand(body)


# ── articles: pages written in one language per route ───────────────────────

# Every inline script of an article page: the menu disclosure needs the class
# before paint; the language is fixed by the route, so none is restored.
JS_CLASS_SCRIPT = "  <script>document.documentElement.classList.add('js');</script>"

_H1_RE = re.compile(r"\s*<h1>(.*?)</h1>\s*", re.S)
_LEAD_RE = re.compile(r'<p class="(intro|meta|updated)">(.*?)</p>\s*', re.S)
_H2_RE = re.compile(r"<h2((?:\s[^>]*)?)>(.*?)</h2>", re.S)
_TAGS_RE = re.compile(r"<[^>]+>")
TOC_MIN = 4  # an "On this page" list only where there is something to find


@dataclass(frozen=True)
class Article:
    """One page in ONE language inside the shared shell: legal pages, topic
    pages, guides, release notes, builder docs, the atlas use case. ``body`` is
    HTML starting with the page's ``<h1>`` (moved to the navy band, together
    with a first ``p.intro`` / ``p.meta`` / ``p.updated``)."""

    lang: str
    path: str  # this language's route (the canonical path on oncofiles.com)
    title: str
    description: str
    crumb: str
    body: str
    alt_path: str | None = None  # the other language's route
    nav: str | None = None
    toc: bool = True
    closing: bool = False
    og_type: str = "article"
    image: tuple[str, str, int, int] | None = None  # (path, media type, width, height)
    head: str = ""  # extra head markup (feeds, og:video, JSON-LD)
    scripts: str = ""  # inline scripts at the end of the body (hashed)


def split_h1(body: str) -> tuple[str, str, str]:
    """``(h1, band line, rest)`` of an article body, texts word for word."""
    m = _H1_RE.match(body)
    if m is None:
        return "", "", body
    rest = body[m.end() :]
    lead = _LEAD_RE.match(rest)
    if lead is None:
        return m.group(1), "", rest
    cls = "page-lead" if lead.group(1) == "intro" else "page-meta"
    return m.group(1), f'<p class="{cls}">{lead.group(2)}</p>', rest[lead.end() :]


def _slug(text: str) -> str:
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:48].strip("-")


def _with_ids(body: str) -> tuple[str, list[tuple[str, str]]]:
    """Every ``h2`` gets an anchor (its own id, else ``s-<slug>``); returns the
    body and the ``(id, text)`` rows of its "On this page" list."""
    rows: list[tuple[str, str]] = []
    seen = set(ids_of(body))

    def one(m: re.Match) -> str:
        attrs, inner = m.group(1), m.group(2)
        text = " ".join(_TAGS_RE.sub("", inner).split())
        own = _ID_RE.search(attrs)
        if own:
            rows.append((own.group(1), text))
            return m.group(0)
        base = sid = "s-" + (_slug(_html.unescape(text)) or "section")
        n = 2
        while sid in seen:
            sid, n = f"{base}-{n}", n + 1
        seen.add(sid)
        rows.append((sid, text))
        return f'<h2 id="{sid}"{attrs}>{inner}</h2>'

    return _H2_RE.sub(one, body), rows


def breadcrumb_ld(a: Article) -> dict:
    return {
        "@type": "BreadcrumbList",
        "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": BRAND[a.lang], "item": ORIGIN + "/"},
            {"@type": "ListItem", "position": 2, "name": a.crumb, "item": ORIGIN + a.path},
        ],
    }


def ld_script(data: dict | list) -> str:
    body = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    return f'<script type="application/ld+json">{body}</script>'


def _article_head(a: Article) -> str:
    e = _html.escape
    url = ORIGIN + a.path
    title, desc = e(a.title), e(a.description)
    locale = site_lang.LOCALE
    links = [f'<link rel="canonical" href="{url}">']
    alternate = ""
    if a.alt_path:
        paths = {a.lang: a.path, "sk" if a.lang == "en" else "en": a.alt_path}
        links += [
            f'<link rel="alternate" hreflang="sk" href="{ORIGIN}{paths["sk"]}">',
            f'<link rel="alternate" hreflang="en" href="{ORIGIN}{paths["en"]}">',
            f'<link rel="alternate" hreflang="x-default" href="{ORIGIN}{paths["en"]}">',
        ]
        other = locale["en" if a.lang == "sk" else "sk"]
        alternate = f'\n  <meta property="og:locale:alternate" content="{other}">'
    image = a.image or ("/og-image.png", "image/png", 1200, 630)
    image_url = ORIGIN + image[0]
    return f"""<!DOCTYPE html>
<html lang="{a.lang}" data-site="{a.lang}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
{JS_CLASS_SCRIPT}
  <script src="/consent.js" defer></script>
  <title>{e(a.title, quote=False)}</title>
  <meta name="description" content="{desc}">
  <meta property="og:title" content="{title}">
  <meta property="og:description" content="{desc}">
  <meta property="og:type" content="{a.og_type}">
  <meta property="og:url" content="{url}">
  <meta property="og:site_name" content="{BRAND[a.lang]}">
  <meta property="og:image" content="{image_url}">
  <meta property="og:image:type" content="{image[1]}">
  <meta property="og:image:width" content="{image[2]}">
  <meta property="og:image:height" content="{image[3]}">
  <meta property="og:locale" content="{locale[a.lang]}">{alternate}
  <meta name="twitter:card" content="summary_large_image">
  <meta name="twitter:title" content="{title}">
  <meta name="twitter:description" content="{desc}">
  <meta name="twitter:image" content="{image_url}">
  <meta name="theme-color" content="#000059">
  <link rel="icon" type="image/svg+xml" href="/favicon.svg">
  <link rel="apple-touch-icon" href="/apple-touch-icon.png">
  {"".join(link + chr(10) + "  " for link in links).rstrip()}
  <link rel="alternate" type="text/plain" href="/llms.txt" title="llms.txt">
  <link rel="preload" href="/fonts/dm-sans-v17-latin.woff2" as="font" type="font/woff2" crossorigin>
  <link rel="preload" href="/fonts/outfit-v15-latin-700.woff2" as="font" type="font/woff2" crossorigin>
  <link rel="stylesheet" href="/fonts/fonts.css">
  <link rel="stylesheet" href="/site.css?v={{{{CSS_V}}}}">
  <script src="/site.js?v={{{{JS_V}}}}" defer></script>
{a.head}
</head>
<body data-page="article">
"""


# Resolved twins are dropped: no script switches an article page's language.
_TWIN_RE = re.compile(
    r'\s+data-(?:placeholder-)?(?:sk|en)(?:-(?:label|title|href|placeholder|alt))?="[^"]*"'
)
_TOGGLE_RE = re.compile(r'\s*<button id="lang-toggle"[^>]*>[^<]*</button>')


def _article_header(a: Article) -> str:
    """The shared header; its language switch is a plain link to the twin route
    (no script can translate a page that exists in one language only)."""
    link = ""
    if a.alt_path:
        other = "en" if a.lang == "sk" else "sk"
        label = "English" if other == "en" else "Slovensky"
        link = (
            f'\n        <a href="{a.alt_path}" hreflang="{other}" lang="{other}" class="lang"'
            f' id="lang-toggle" aria-label="{label}">{other.upper()}</a>'
        )
    return _TOGGLE_RE.sub(lambda _m: link, _header(a.nav), count=1)


def _article_toc(rows: list[tuple[str, str]]) -> tuple[str, str]:
    if len(rows) < TOC_MIN:
        return "", ""
    items = "".join(f'<li><a href="#{sid}">{text}</a></li>' for sid, text in rows)
    label = _t("Na tejto stránke", "On this page")
    rail = (
        '<aside class="toc-rail"><nav class="toc" aria-label="Na tejto stránke" '
        'data-sk-label="Na tejto stránke" data-en-label="On this page">'
        f'<p class="toc-h">{label}</p><ol>{items}</ol></nav></aside>'
    )
    return rail, f'<details class="toc-m"><summary>{label}</summary><ol>{items}</ol></details>'


@lru_cache(maxsize=48)
def render_article(a: Article) -> str:
    """The whole page of one :class:`Article`, complete with the Slovak site
    off; ``site_lang`` still moves its addresses per host when it is on."""
    h1, lead, rest = split_h1(a.body)
    rest, rows = _with_ids(rest)
    rail, mobile_toc = _article_toc(rows) if a.toc else ("", "")
    closing = _closing(SHELL_PAGES["use_cases"], with_next=False) if a.closing else ""
    grid = "page-grid" if rail else "page-grid page-single"
    text = "".join(
        [
            _article_head(a),
            '  <a class="skip" href="#main" data-sk="Preskočiť na obsah" '
            'data-en="Skip to content">Preskočiť na obsah</a>\n',
            _read("_sprite"),
            _article_header(a),
            '  <main id="main">\n',
            f"""  <section class="page-band tone-navy" id="band">
    <div class="wrap">
      <nav class="crumbs" aria-label="Navigačná cesta" data-sk-label="Navigačná cesta" data-en-label="Breadcrumb">
        <ol>
          <li class="crumb-home"><a href="/"><span class="crumb-back" aria-hidden="true">‹ </span>{_t("Zdravomat", "Oncofiles")}</a></li>
          <li class="crumb-here" aria-current="page">{_html.escape(a.crumb, quote=False)}</li>
        </ol>
      </nav>
      <h1>{h1}</h1>
      {lead}
    </div>
  </section>
""",
            f'  <div class="wrap {grid}">\n    {rail}\n    <div class="page-body">\n'
            f'      {mobile_toc}\n<div class="article">\n',
            rest,
            "\n</div>\n    </div>\n  </div>\n",
            closing,
            "  </main>\n",
            _read("_footer"),
            _read("_chrome"),
            a.scripts,
            "</body>\n</html>\n",
        ]
    )
    resolved = site_lang.resolve_language(finish(expand(text)), a.lang)
    return _TWIN_RE.sub("", resolved)


def render_landing(raw: str, version: str) -> str:
    """landing.html with its includes, release strip and JSON-LD."""
    text = finish(expand(raw.replace("{{VERSION}}", version)))
    title = {
        "sk": "Zdravomat: lekárske správy a výsledky krvi na jednom mieste",
        "en": "Oncofiles: medical reports and lab results in one place",
    }
    description = {
        "sk": (
            "Lekárske správy a výsledky krvi pošlite e-mailom alebo cez Google Drive a pýtajte sa "
            "v chate či AI asistenta. Pre onkologických pacientov aj bežné nálezy."
        ),
        "en": (
            "Send medical reports and lab results by e-mail or Google Drive, then ask in the chat "
            "or your AI assistant. For cancer patients and everyday findings."
        ),
    }
    return text.replace("<!--jsonld-->", landing_jsonld(text, title, description), 1)

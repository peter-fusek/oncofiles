"""Release notes from one source (#1592, epic #1588): ``releases.toml``.

The file next to this module is the ONE place that says what is new. This
module reads and checks it and renders every output:

* the page pair ``/changelog`` (English, Oncofiles) and ``/novinky`` (Slovak,
  Zdravomat), one ``site_lang.PAGES`` pair, served by ``server.py`` inside the
  topic-page shell (:func:`page_html`, :data:`EXTRA_CSS`, :func:`head_html`);
* an Atom feed per language (:func:`atom`) and a JSON Feed 1.1 per language
  (:func:`json_feed`, with an ``_oncofiles`` extension for agents);
* one pointer line for ``llms.txt`` / ``llms-sk.txt`` (:func:`llms_line`);
* the text of a GitHub Release (:func:`release_body`, ``python -m
  oncofiles.releases --since <date>``).

Rules:

* **Only ``status = "live"`` is published.** Every other status stays in the
  file and reaches no output. A live entry with a problem (see
  :func:`problems`) or a date in the future is left out too, and one ERROR
  line names its id and the rule; a broken entry never takes a page down.
  CI (``tests/test_releases.py``) is the real gate.
* A live entry names in ``claims`` the public page that already states it.
* Absolute URLs are built from the configured site origins
  (``site_lang.en_base`` / ``sk_base``), never from a request.
* No database, no network, no script on the page: the text is static and the
  routes are in the unauthenticated-cost lock as such.

Standard library only (``tomllib``, ``xml.etree``, ``json``).
"""

from __future__ import annotations

import html
import json
import logging
import re
import tomllib
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import lru_cache
from pathlib import Path
from xml.etree import ElementTree as ET

from oncofiles import site_lang
from oncofiles.site_lang import EN, SK

logger = logging.getLogger(__name__)

_PKG = Path(__file__).parent
SOURCE = _PKG / "releases.toml"
SCHEMA = 1

EN_PATH = "/changelog"
SK_PATH = "/novinky"
ATOM_PATH = {EN: "/changelog.atom", SK: "/novinky.atom"}
JSON_PATH = {EN: "/changelog.json", SK: "/novinky.json"}
ATOM_TYPE = "application/atom+xml; charset=utf-8"
JSON_TYPE = "application/feed+json; charset=utf-8"
CACHE_CONTROL = "public, max-age=3600"

LIVE = "live"
STATUSES = (LIVE, "preview", "flag_gated", "personal_only", "draft")
AUDIENCES = ("patients", "builders")
LANGS = (EN, SK)

# the service in its present form started in November 2026; nothing earlier
# is "new" (the first generation's retired parts must never be announced)
EARLIEST = date(2026, 11, 1)
TITLE_MAX = 90
BODY_MAX = 600
LABEL_MAX = 60
ALT_MAX = 160
NOTE_MAX = 400
MAX_LINKS = 3
MAX_ENTRIES = 500

ID_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-[a-z0-9]+(?:-[a-z0-9]+)*$")
ID_MAX = 64
FLAG_RE = re.compile(r"^[A-Z][A-Z0-9_]{2,60}$")
LINK_RE = re.compile(r"^/[A-Za-z0-9/_.-]*(#[a-z][a-z0-9-]*)?$")

# never a published entry: personal use only (API terms, maintainer decisions)
PERSONAL_ONLY_FLAGS = frozenset({"WITHINGS_ENABLED", "DTC_GENETICS_ENABLED"})

# plain text only: links go into [[release.links]], so a body can never carry
# an address, an e-mail or markup
_MARKUP = ("http:", "https:", "www.", "@", "<", ">", "`", "**", "](")

# Words a published text must not hold: the product boundary (an information
# tool, no assessment) and things that are not announced (switched off,
# personal only, or a pending decision). Matched on word starts, any case.
GUARD_WORDS = (
    "ai doctor",
    "ai lekár",
    "diagnost",
    "recommend",
    "odporúč",
    "hallucination",
    "ehds compatible",
    "napojené na ezk",
    "chatgpt",
    "gemini",
    "withings",
    "signal",
    "whatsapp",
    "demo.oncofiles",
    "ofk_",
    "calendar",
    "kalendár",
    "dna",
    "€",
)
_GUARD_RE = re.compile(
    "|".join(rf"(?<![0-9a-zà-ž]){re.escape(w)}" for w in GUARD_WORDS), re.IGNORECASE
)

# Pictures a release may show: only files the site already serves, all of
# them showing the invented demo patient (``mail_assets``). name -> (served
# path, file in the package), ``{lang}`` = sk | en. ``step-values`` is left
# out on purpose (its caption describes verification in words under review).
IMAGES: dict[str, tuple[str, str]] = {
    name: (f"/mail-assets/{name}-{{lang}}.jpg", f"mail_images/{name}-{{lang}}.jpg")
    for name in ("step-signin", "step-folder", "step-chat", "step-ask")
}
IMAGE_SLOT_PX = 480  # CSS width of a picture (the files are drawn at twice the size)

REPO_URL = "https://github.com/peter-fusek/oncofiles"
TAG = "tag:oncofiles.com,2026:changelog"

_ENTRY_KEYS = frozenset(
    {
        "id",
        "date",
        "updated",
        "status",
        "audience",
        "claims",
        "issues",
        "mcp_tools",
        "flags",
        "flag_confirmed",
        "note",
        "title",
        "body",
        "image",
        "links",
    }
)


@dataclass(frozen=True)
class Link:
    path: str
    label: dict[str, str]


@dataclass(frozen=True)
class Image:
    name: str
    alt: dict[str, str]


@dataclass(frozen=True)
class Release:
    """One entry of ``releases.toml`` (already normalised)."""

    id: str
    day: date
    updated: date | None
    status: str
    audience: tuple[str, ...]
    title: dict[str, str]
    body: dict[str, str]
    links: tuple[Link, ...] = ()
    claims: tuple[str, ...] = ()
    issues: tuple[int, ...] = ()
    mcp_tools: tuple[str, ...] = ()
    flags: tuple[str, ...] = ()
    flag_confirmed: bool = False
    image: Image | None = None

    @property
    def modified(self) -> date:
        return self.updated or self.day


# ── reading and checking ─────────────────────────────────────────────────────


def _clean(value) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def _both(value) -> dict[str, str]:
    value = value if isinstance(value, dict) else {}
    return {lang: _clean(value.get(lang)) for lang in LANGS}


def _str_list(value) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(v for v in value if isinstance(v, str))


def _as_date(value) -> date | None:
    # a TOML local date; a datetime (a subclass of date) is not accepted
    return value if type(value) is date else None


@lru_cache(maxsize=1)
def landing_anchors() -> frozenset[str]:
    """Ids of the rendered landing (shared-shell includes resolved)."""
    from oncofiles import site_pages

    return site_pages.ids_of(site_pages.body_of("landing"))


@lru_cache(maxsize=16)
def page_anchors(key: str) -> frozenset[str] | None:
    """Ids of a shared-shell subpage (landing-v2), None for any other page."""
    from oncofiles import site_pages

    if key not in site_pages.SHELL_PAGES:
        return None
    return site_pages.ids_of(site_pages.body_of(key))


_PAGE_BY_EN = {p.en: p for p in site_lang.PAGES if p.en and p.render}


def path_problem(path: str) -> str | None:
    """Why ``path`` is no link target, or None: an English page path of
    ``site_lang.PAGES`` with an optional ``#anchor`` (checked on the landing)."""
    if not isinstance(path, str) or not LINK_RE.match(path):
        return "not_a_site_path"
    base, _, anchor = path.partition("#")
    if base not in _PAGE_BY_EN:
        return "unknown_page"
    if base == "/" and anchor and anchor not in landing_anchors():
        return "unknown_landing_anchor"
    if anchor and base != "/":
        ids = page_anchors(_PAGE_BY_EN[base].key)
        if ids is not None and anchor not in ids:
            return "unknown_page_anchor"
    return None


def _text_problems(text: str, cap: int, what: str) -> list[str]:
    out = []
    if not text:
        out.append(f"{what}:missing")
    elif len(text) > cap:
        out.append(f"{what}:too_long")
    if any(mark in text.lower() for mark in _MARKUP):
        out.append(f"{what}:markup_or_address")
    return out


def _parse_entry(raw: dict) -> tuple[Release | None, list[str]]:
    """The entry and its problems (codes, never the text)."""
    errs: list[str] = []
    unknown = sorted(set(raw) - _ENTRY_KEYS)
    if unknown:
        errs.append("unknown_key:" + ",".join(unknown))
    rid = raw.get("id") if isinstance(raw.get("id"), str) else ""
    day = _as_date(raw.get("date"))
    match = ID_RE.match(rid) if len(rid) <= ID_MAX else None
    if match is None:
        errs.append("id:shape")
    if day is None:
        errs.append("date:not_a_date")
        return None, errs
    if match is not None and match.group(1) != day.isoformat():
        errs.append("id:date_prefix")
    if day < EARLIEST:
        errs.append("date:too_early")
    updated = None
    if "updated" in raw:
        updated = _as_date(raw["updated"])
        if updated is None or updated < day:
            errs.append("updated:invalid")
            updated = None
    status = raw.get("status")
    if status not in STATUSES:
        errs.append("status:unknown")
        status = "draft"
    audience = _str_list(raw.get("audience"))
    if (
        not audience
        or any(a not in AUDIENCES for a in audience)
        or len(set(audience)) != len(audience)
        or len(audience) != len(raw.get("audience") or ())
    ):
        errs.append("audience:invalid")
    audience = tuple(a for a in AUDIENCES if a in audience)
    title, body = _both(raw.get("title")), _both(raw.get("body"))
    for lang in LANGS:
        errs += _text_problems(title[lang], TITLE_MAX, f"title.{lang}")
        errs += _text_problems(body[lang], BODY_MAX, f"body.{lang}")
    if title[EN] and title[EN] == title[SK]:
        errs.append("title:same_in_both_languages")
    if body[EN] and body[EN] == body[SK]:
        errs.append("body:same_in_both_languages")
    links: list[Link] = []
    raw_links = raw.get("links", [])
    if not isinstance(raw_links, list) or len(raw_links) > MAX_LINKS:
        errs.append("links:too_many")
        raw_links = []
    for item in raw_links:
        item = item if isinstance(item, dict) else {}
        label = _both(item.get("label"))
        path = item.get("path")
        why = path_problem(path)
        if set(item) - {"path", "label"}:
            errs.append("links:unknown_key")
        if why:
            errs.append(f"links:{why}")
            continue
        for lang in LANGS:
            errs += _text_problems(label[lang], LABEL_MAX, f"links.label.{lang}")
        links.append(Link(path, label))
    claims = _str_list(raw.get("claims", []))
    for claim in claims:
        why = path_problem(claim)
        if why:
            errs.append(f"claims:{why}")
    issues = raw.get("issues", [])
    if not isinstance(issues, list) or any(type(n) is not int or n <= 0 for n in issues):
        errs.append("issues:invalid")
        issues = []
    tools = _str_list(raw.get("mcp_tools", []))
    flags = _str_list(raw.get("flags", []))
    if any(not FLAG_RE.match(f) for f in flags) or len(flags) != len(raw.get("flags", [])):
        errs.append("flags:invalid")
    confirmed = False
    if "flag_confirmed" in raw:
        fc = raw["flag_confirmed"] if isinstance(raw["flag_confirmed"], dict) else {}
        on = _as_date(fc.get("on"))
        by = _clean(fc.get("by"))
        confirmed = bool(on and day <= on and by and len(by) <= 40 and set(fc) == {"on", "by"})
        if not confirmed:
            errs.append("flag_confirmed:invalid")
    if set(flags) & PERSONAL_ONLY_FLAGS and status != "personal_only":
        errs.append("flags:personal_only")
    note = raw.get("note", "")
    if not isinstance(note, str) or len(note) > NOTE_MAX:
        errs.append("note:invalid")
    image = None
    if "image" in raw:
        img = raw["image"] if isinstance(raw["image"], dict) else {}
        name, alt = img.get("name"), _both(img.get("alt"))
        if name not in IMAGES or set(img) - {"name", "alt"}:
            errs.append("image:not_allowed")
        else:
            for lang in LANGS:
                errs += _text_problems(alt[lang], ALT_MAX, f"image.alt.{lang}")
                if not (_PKG / IMAGES[name][1].format(lang=lang)).is_file():
                    errs.append("image:file_missing")
            image = Image(name, alt)
    entry = Release(
        id=rid,
        day=day,
        updated=updated,
        status=status,
        audience=audience,
        title=title,
        body=body,
        links=tuple(links),
        claims=claims,
        issues=tuple(issues),
        mcp_tools=tools,
        flags=flags,
        flag_confirmed=confirmed,
        image=image,
    )
    if status == LIVE:
        errs += _live_problems(entry)
    return entry, errs


def _live_problems(entry: Release) -> list[str]:
    """The extra rules of a published entry."""
    from oncofiles import tool_surface  # on use: the tool tables are large

    errs = []
    if not entry.claims:
        errs.append("claims:missing")
    if entry.flags and not entry.flag_confirmed:
        errs.append("flag_confirmed:missing")
    for tool in entry.mcp_tools:
        if tool not in tool_surface.USER_TOOLS:
            errs.append("mcp_tools:not_a_user_tool")
        elif tool in tool_surface.FEATURE_GATED_TOOLS and not entry.flags:
            errs.append("mcp_tools:gated_tool_without_flag")
    for lang in LANGS:
        if _GUARD_RE.search(entry.title[lang] + " " + entry.body[lang]):
            errs.append(f"text.{lang}:guard_word")
    return errs


def parse(text: str) -> tuple[tuple[Release, ...], dict[str, list[str]]]:
    """Every entry of a ``releases.toml`` text and the problems per entry id
    (``"file"`` = the file as a whole). Never raises on bad content."""
    found: dict[str, list[str]] = {}
    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return (), {"file": ["toml:unreadable"]}
    if doc.get("schema") != SCHEMA:
        found.setdefault("file", []).append("schema:unknown")
    if set(doc) - {"schema", "release"}:
        found.setdefault("file", []).append("file:unknown_key")
    raw_entries = doc.get("release", [])
    if not isinstance(raw_entries, list) or len(raw_entries) > MAX_ENTRIES:
        return (), {"file": ["release:invalid"]}
    entries: list[Release] = []
    seen: set[str] = set()
    for n, raw in enumerate(raw_entries):
        entry, errs = _parse_entry(raw if isinstance(raw, dict) else {})
        key = entry.id if entry is not None and entry.id else f"#{n}"
        if entry is not None:
            if entry.id in seen:
                errs.append("id:duplicate")
            seen.add(entry.id)
            entries.append(entry)
        if errs:
            found.setdefault(key, []).extend(errs)
    live = [e for e in entries if e.status == LIVE]
    for earlier, later in zip(live, live[1:], strict=False):
        if later.day > earlier.day:
            found.setdefault(later.id, []).append("order:not_newest_first")
    return tuple(entries), found


@lru_cache(maxsize=1)
def _loaded() -> tuple[tuple[Release, ...], dict[str, list[str]]]:
    try:
        text = SOURCE.read_text(encoding="utf-8")
    except OSError:
        logger.error("releases: source file unreadable")
        return (), {"file": ["file:unreadable"]}
    entries, found = parse(text)
    for key, errs in found.items():
        # ids and rule codes only, never a text of the file
        logger.error("releases: entry %s left out: %s", key, ",".join(sorted(set(errs))))
    return entries, found


def load() -> tuple[Release, ...]:
    """Every entry of the file, whatever its status."""
    return _loaded()[0]


def _today() -> date:
    return datetime.now(UTC).date()


def problems(today: date | None = None) -> dict[str, list[str]]:
    """Every broken rule per entry id; empty = the file is fine."""
    today = today or _today()
    entries, found = _loaded()
    out = {key: list(errs) for key, errs in found.items()}
    for entry in entries:
        if entry.day > today or entry.modified > today:
            out.setdefault(entry.id, []).append("date:in_the_future")
    return out


def published(today: date | None = None, audience: str | None = None) -> tuple[Release, ...]:
    """The live entries without a problem, newest first (file order within a
    day); ``audience`` keeps only the entries written for it."""
    today = today or _today()
    entries, found = _loaded()
    if "file" in found:
        return ()
    out = [
        e
        for e in entries
        if e.status == LIVE
        and e.id not in found
        and e.modified <= today
        and (audience is None or audience in e.audience)
    ]
    return tuple(sorted(out, key=lambda e: e.day, reverse=True))


# ── addresses ────────────────────────────────────────────────────────────────


def _lang(lang: str) -> str:
    return SK if lang == SK else EN


def local_path(path: str, lang: str) -> str:
    """``path`` (an English page path, optional anchor) as a site-relative
    link on a page of ``lang``: the Slovak page links the Slovak pages."""
    base, sep, anchor = path.partition("#")
    page = _PAGE_BY_EN.get(base) or site_lang.PAGE_BY_KEY.get(_FEED_KEYS.get(base, ""))
    if lang == SK and page is not None and page.sk:
        # while the Slovak site is off, a Slovak page lives on its app route
        base = page.sk if site_lang.enabled() else (page.route_sk or page.sk)
    return base + sep + anchor


def absolute(path: str, lang: str) -> str:
    """The absolute URL of ``path`` for a reader of ``lang``, from the
    configured site origins (the Slovak site while it is on, else the English
    one, where the Slovak pages live meanwhile)."""
    base = path.partition("#")[0]
    page = _PAGE_BY_EN.get(base) or site_lang.PAGE_BY_KEY.get(_FEED_KEYS.get(base, ""))
    on_sk = lang == SK and site_lang.enabled() and page is not None and bool(page.sk)
    origin = site_lang.sk_base() if on_sk else site_lang.en_base()
    return origin + local_path(path, lang)


_FEED_KEYS = {ATOM_PATH[EN]: "changelog_atom", JSON_PATH[EN]: "changelog_json"}


def page_url(lang: str) -> str:
    return absolute(EN_PATH, _lang(lang))


def entry_url(entry: Release, lang: str) -> str:
    return f"{page_url(lang)}#{entry.id}"


def image_url(image: Image, lang: str) -> str:
    return IMAGES[image.name][0].format(lang=_lang(lang))


@lru_cache(maxsize=32)
def image_size(name: str, lang: str) -> tuple[int, int] | None:
    """(width, height) in CSS px of a picture, from the file itself."""
    from oncofiles import image_header

    try:
        data = (_PKG / IMAGES[name][1].format(lang=lang)).read_bytes()
    except OSError:
        return None
    dims = image_header.dimensions(data)
    if not dims or not dims[0]:
        return None
    return IMAGE_SLOT_PX, round(dims[1] * IMAGE_SLOT_PX / dims[0])


# ── page copy ────────────────────────────────────────────────────────────────

BRAND = {EN: "Oncofiles", SK: "Zdravomat"}

TITLE = {EN: "What's new in Oncofiles", SK: "Novinky v Zdravomate"}

DESCRIPTION = {
    EN: (
        "What changed in Oncofiles, newest first: what you can do now, for patients, "
        "caregivers and builders."
    ),
    SK: (
        "Čo sa v Zdravomate zmenilo, od najnovšieho: čo už viete urobiť, pre pacientov, "
        "ich blízkych aj tvorcov."
    ),
}

_T = {
    "intro": {
        EN: (
            "What you can do now that you could not before, newest first. Only what "
            "already works is listed here."
        ),
        SK: (
            "Čo už viete urobiť a predtým ste nevedeli, od najnovšieho. "
            "Je tu len to, čo už funguje."
        ),
    },
    "follow": {EN: "Follow:", SK: "Sledujte:"},
    "atom": {EN: "Atom feed", SK: "kanál Atom"},
    "json": {EN: "JSON for agents", SK: "JSON pre agentov"},
    "filter": {EN: "Show updates for", SK: "Zobraziť novinky pre"},
    "all": {EN: "Everyone", SK: "Všetkých"},
    "patients_f": {EN: "Patients and caregivers", SK: "Pacientov a blízkych"},
    "builders_f": {EN: "Builders", SK: "Tvorcov"},
    "patients": {EN: "For patients and caregivers", SK: "Pre pacientov a blízkych"},
    "builders": {EN: "For builders", SK: "Pre tvorcov"},
    "permalink": {EN: "link to this update", SK: "odkaz na túto novinku"},
    "invented": {
        EN: "Invented patient, no real data.",
        SK: "Vymyslená pacientka, žiadne skutočné údaje.",
    },
    "tools": {EN: "Tools:", SK: "Nástroje:"},
    "github": {EN: "Details on GitHub:", SK: "Podrobnosti na GitHube:"},
    "empty": {EN: "No updates here yet.", SK: "Zatiaľ tu nie sú žiadne novinky."},
    "see_all": {EN: "See all updates", SK: "Pozrite si všetky novinky"},
    "end": {
        EN: "Older changes are in the code history on GitHub.",
        SK: "Staršie zmeny nájdete v histórii kódu na GitHube.",
    },
    "feed_title": {EN: "Oncofiles: what's new", SK: "Zdravomat: novinky"},
}

_MONTHS = {
    EN: (
        "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December",
    ),
    SK: (
        "Január", "Február", "Marec", "Apríl", "Máj", "Jún",
        "Júl", "August", "September", "Október", "November", "December",
    ),
}  # fmt: skip
_MONTHS_SHORT = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)  # fmt: skip


def format_day(day: date, lang: str) -> str:
    if lang == SK:
        return f"{day.day}. {day.month}. {day.year}"
    return f"{day.day} {_MONTHS_SHORT[day.month - 1]} {day.year}"


def format_month(day: date, lang: str) -> str:
    return f"{_MONTHS[_lang(lang)][day.month - 1]} {day.year}"


EXTRA_CSS = """
  .feeds { font-size:0.92rem; }
  .rel-filter { margin:1.5rem 0 0.5rem; }
  .rel-filter p { margin-bottom:0.5rem; font-size:0.92rem; }
  .rel-filter ul { list-style:none; margin:0; display:flex; flex-wrap:wrap; gap:0.5rem; }
  .rel-filter li { margin:0; }
  .rel-filter a { display:inline-flex; align-items:center; min-height:44px; padding:0 1rem;
    border:1px solid var(--border); border-radius:999px; text-decoration:none;
    font-weight:700; font-size:0.9rem; color:var(--text); }
  .rel-filter a[aria-current="page"] { background:var(--accent); border-color:var(--accent);
    color:var(--bg); }
  h2.rel-month { font-weight:300; font-size:1.5rem; padding-bottom:0.4rem;
    border-bottom:1px solid var(--border); margin-bottom:0; }
  .rel { padding:1.5rem 0 1.25rem; border-bottom:1px solid var(--border);
    scroll-margin-top:1.5rem; }
  .rel:target { border-left:4px solid var(--peach); padding-left:1rem; }
  .rel h3 { font-family:'Outfit','DM Sans',sans-serif; font-weight:700; font-size:1.3rem;
    line-height:1.2; color:var(--text); margin-bottom:0.5rem; }
  .rel-meta { display:flex; flex-wrap:wrap; align-items:center; gap:0.4rem 0.75rem;
    font-size:0.9rem; margin-bottom:0.75rem; }
  .rel-meta time { font-family:'IBM Plex Sans','DM Sans',sans-serif; font-weight:600; }
  .rel-tag { display:inline-flex; align-items:center; gap:0.45rem; padding:0.15rem 0.7rem;
    border:1px solid var(--border); border-radius:999px; font-size:0.82rem;
    color:var(--text); }
  .rel-shape { display:inline-block; width:0.55rem; height:0.55rem; background:var(--text); }
  .rel-patients .rel-shape { border-radius:50%; }
  .rel-builders .rel-shape { transform:rotate(45deg); }
  .rel figure { margin:0 0 1rem; }
  .rel img { display:block; max-width:100%; height:auto; background:#ffffff;
    border:1px solid var(--border); border-radius:16px; }
  .rel figcaption { font-size:0.85rem; color:var(--text-muted); margin-top:0.4rem; }
  .rel-links { list-style:none; margin:0 0 0.25rem; display:flex; flex-wrap:wrap;
    gap:0 1.25rem; }
  .rel-links li { margin:0; }
  .rel-links a { display:inline-flex; align-items:center; min-height:44px; font-weight:700; }
  .rel-small { font-size:0.85rem; margin-bottom:0.25rem; }
  .rel-small code { font-family:ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
  .rel-end { margin-top:2rem; font-size:0.9rem; }
"""


def _e(text: str) -> str:
    return html.escape(text, quote=True)


def _entry_html(entry: Release, lang: str) -> str:
    rid = entry.id
    day = format_day(entry.day, lang)
    tags = "".join(
        f'<span class="rel-tag rel-{a}"><span class="rel-shape" aria-hidden="true"></span>'
        f"{_e(_T[a][lang])}</span>"
        for a in entry.audience
    )
    parts = [
        f'<article class="rel" id="{rid}" aria-labelledby="t-{rid}">',
        f'<h3 id="t-{rid}">{_e(entry.title[lang])}</h3>',
        f'<p class="rel-meta"><a href="#{rid}" aria-label="{_e(day)}, '
        f'{_e(_T["permalink"][lang])}"><time datetime="{entry.day.isoformat()}">{_e(day)}</time>'
        f"</a>{tags}</p>",
        f"<p>{_e(entry.body[lang])}</p>",
    ]
    if entry.image is not None:
        size = image_size(entry.image.name, lang)
        dims = f' width="{size[0]}" height="{size[1]}"' if size else ""
        parts.append(
            f'<figure><img src="{_e(image_url(entry.image, lang))}"{dims} '
            f'alt="{_e(entry.image.alt[lang])}" loading="lazy" decoding="async">'
            f"<figcaption>{_e(_T['invented'][lang])}</figcaption></figure>"
        )
    if entry.links:
        items = "".join(
            f'<li><a href="{_e(local_path(link.path, lang))}">{_e(link.label[lang])}</a></li>'
            for link in entry.links
        )
        parts.append(f'<ul class="rel-links">{items}</ul>')
    if entry.mcp_tools:
        tools = ", ".join(f"<code>{_e(t)}</code>" for t in entry.mcp_tools)
        parts.append(f'<p class="rel-small">{_e(_T["tools"][lang])} {tools}</p>')
    if entry.issues:
        refs = ", ".join(f'<a href="{REPO_URL}/issues/{n}">#{n}</a>' for n in entry.issues)
        parts.append(f'<p class="rel-small">{_e(_T["github"][lang])} {refs}</p>')
    parts.append("</article>")
    return "\n".join(parts)


def audience_of(value: str | None) -> str | None:
    """The ``?for=`` filter of a request: a known audience, else None (all)."""
    return value if value in AUDIENCES else None


def page_html(lang: str, audience: str | None = None, today: date | None = None) -> str:
    """The page body (inside the topic-page shell) in ``lang``."""
    lang = _lang(lang)
    audience = audience_of(audience)
    own = local_path(EN_PATH, lang)
    shown = published(today, audience)
    filters = []
    for key, label in ((None, "all"), ("patients", "patients_f"), ("builders", "builders_f")):
        href = own if key is None else f"{own}?for={key}"
        current = ' aria-current="page"' if key == audience else ""
        count = len(published(today, key))
        filters.append(f'<li><a href="{href}"{current}>{_e(_T[label][lang])} ({count})</a></li>')
    out = [
        f"<h1>{_e(TITLE[lang])}</h1>",
        f'<p class="intro">{_e(_T["intro"][lang])}</p>',
        f'<p class="feeds">{_e(_T["follow"][lang])} '
        f'<a href="{local_path(ATOM_PATH[EN], lang)}">{_e(_T["atom"][lang])}</a> &middot; '
        f'<a href="{local_path(JSON_PATH[EN], lang)}">{_e(_T["json"][lang])}</a></p>',
        f'<nav class="rel-filter" aria-label="{_e(_T["filter"][lang])}">'
        f"<p>{_e(_T['filter'][lang])}:</p><ul>{''.join(filters)}</ul></nav>",
    ]
    if not shown:
        out.append(
            f'<p class="rel-end">{_e(_T["empty"][lang])} '
            f'<a href="{own}">{_e(_T["see_all"][lang])}</a></p>'
        )
    month = None
    for entry in shown:
        key = (entry.day.year, entry.day.month)
        if key != month:
            if month is not None:
                out.append("</section>")
            month = key
            mid = f"m-{entry.day.year}-{entry.day.month:02d}"
            out.append(
                f'<section aria-labelledby="{mid}">'
                f'<h2 class="rel-month" id="{mid}">{_e(format_month(entry.day, lang))}</h2>'
            )
        out.append(_entry_html(entry, lang))
    if month is not None:
        out.append("</section>")
    out.append(
        f'<p class="rel-end">{_e(_T["end"][lang])} <a href="{REPO_URL}/commits/main">GitHub</a></p>'
    )
    return "\n".join(out)


def jsonld(lang: str, today: date | None = None) -> str:
    """Schema.org ``CollectionPage`` of the page, one ``Article`` per entry."""
    lang = _lang(lang)
    shown = published(today)
    app = {"@type": "SoftwareApplication", "name": BRAND[lang]}
    if lang == SK:
        app["alternateName"] = BRAND[EN]
    data = {
        "@context": "https://schema.org",
        "@type": "CollectionPage",
        "name": TITLE[lang],
        "description": DESCRIPTION[lang],
        "url": page_url(lang),
        "inLanguage": lang,
        "isPartOf": {"@type": "WebSite", "name": BRAND[lang], "url": absolute("/", lang)},
        "about": app,
        "hasPart": [
            {
                "@type": "Article",
                "headline": e.title[lang],
                "datePublished": e.day.isoformat(),
                "dateModified": e.modified.isoformat(),
                "url": entry_url(e, lang),
                "inLanguage": lang,
            }
            for e in shown
        ],
    }
    if shown:
        data["dateModified"] = max(e.modified for e in shown).isoformat()
    return json.dumps(data, ensure_ascii=False, indent=1).replace("</", "<\\/")


def head_html(lang: str, today: date | None = None) -> str:
    """What the route adds to the shell's ``<head>``: the page CSS, the two
    feed links and the JSON-LD block (data, not a script that runs)."""
    lang = _lang(lang)
    title = _e(_T["feed_title"][lang])
    return (
        f"<style>{EXTRA_CSS}</style>\n"
        f'<link rel="alternate" type="application/atom+xml" title="{title}" '
        f'href="{local_path(ATOM_PATH[EN], lang)}">\n'
        f'<link rel="alternate" type="application/feed+json" title="{title} (JSON)" '
        f'href="{local_path(JSON_PATH[EN], lang)}">\n'
        f'<script type="application/ld+json">{jsonld(lang, today)}</script>\n'
    )


# ── feeds ────────────────────────────────────────────────────────────────────


def _stamp(day: date) -> str:
    return f"{day.isoformat()}T00:00:00Z"


def entry_tag(entry: Release, lang: str) -> str:
    """The stable id of an entry in the feeds of ``lang`` (never a URL that
    could change with a site address)."""
    return f"{TAG}:{_lang(lang)}:{entry.id}"


def _links_text(entry: Release, lang: str) -> str:
    return "\n".join(f"{link.label[lang]}: {absolute(link.path, lang)}" for link in entry.links)


_ATOM = "http://www.w3.org/2005/Atom"
_XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"


def atom(lang: str, today: date | None = None) -> bytes:
    """The Atom feed (RFC 4287) of the published entries in ``lang``."""
    lang = _lang(lang)
    shown = published(today)
    ET.register_namespace("", _ATOM)

    def add(parent, tag, text=None, **attrs):
        el = ET.SubElement(parent, f"{{{_ATOM}}}{tag}", attrs)
        if text is not None:
            el.text = text
        return el

    feed = ET.Element(f"{{{_ATOM}}}feed", {_XML_LANG: lang})
    add(feed, "id", f"{TAG}:{lang}")
    add(feed, "title", _T["feed_title"][lang])
    add(feed, "subtitle", DESCRIPTION[lang])
    add(feed, "updated", _stamp(max((e.modified for e in shown), default=EARLIEST)))
    add(feed, "link", rel="self", type="application/atom+xml", href=absolute(ATOM_PATH[EN], lang))
    add(feed, "link", rel="alternate", type="text/html", hreflang=lang, href=page_url(lang))
    author = add(feed, "author")
    add(author, "name", BRAND[lang])
    add(author, "uri", absolute("/", lang))
    for entry in shown:
        item = add(feed, "entry")
        add(item, "id", entry_tag(entry, lang))
        add(item, "title", entry.title[lang])
        add(item, "published", _stamp(entry.day))
        add(item, "updated", _stamp(entry.modified))
        add(item, "link", rel="alternate", type="text/html", href=entry_url(entry, lang))
        for name in entry.audience:
            add(item, "category", term=name, label=_T[name][lang])
        text = entry.body[lang]
        if entry.links:
            text += "\n\n" + _links_text(entry, lang)
        add(item, "content", text, type="text")
    return ET.tostring(feed, encoding="utf-8", xml_declaration=True)


def json_feed(lang: str, today: date | None = None) -> bytes:
    """JSON Feed 1.1 of the published entries in ``lang``; ``_oncofiles``
    carries what an agent needs: the other language, the audience, the MCP
    tools and the public issues."""
    lang = _lang(lang)
    other = EN if lang == SK else SK
    items = []
    for entry in published(today):
        item = {
            "id": entry_tag(entry, lang),
            "url": entry_url(entry, lang),
            "title": entry.title[lang],
            "content_text": entry.body[lang],
            "date_published": _stamp(entry.day),
            "date_modified": _stamp(entry.modified),
            "language": lang,
            "tags": list(entry.audience),
            "_oncofiles": {
                "entry": entry.id,
                "audience": list(entry.audience),
                "mcp_tools": list(entry.mcp_tools),
                "issues": [f"{REPO_URL}/issues/{n}" for n in entry.issues],
                "links": [
                    {"title": link.label[lang], "url": absolute(link.path, lang)}
                    for link in entry.links
                ],
                "other_language": {
                    "language": other,
                    "title": entry.title[other],
                    "url": entry_url(entry, other),
                },
            },
        }
        if entry.image is not None:
            item["image"] = absolute("/", lang).rstrip("/") + image_url(entry.image, lang)
        items.append(item)
    doc = {
        "version": "https://jsonfeed.org/version/1.1",
        "title": _T["feed_title"][lang],
        "description": DESCRIPTION[lang],
        "home_page_url": page_url(lang),
        "feed_url": absolute(JSON_PATH[EN], lang),
        "language": lang,
        "authors": [{"name": BRAND[lang], "url": absolute("/", lang)}],
        "_oncofiles": {
            "schema": SCHEMA,
            "other_language_feed": absolute(JSON_PATH[EN], other),
            "atom": absolute(ATOM_PATH[EN], lang),
            "docs": absolute("/docs/builders", lang),
        },
        "items": items,
    }
    return json.dumps(doc, ensure_ascii=False, indent=1).encode("utf-8")


def llms_line(lang: str) -> str:
    """The "what is new" pointer of ``llms.txt`` (en) / ``llms-sk.txt`` (sk)."""
    lang = _lang(lang)
    label = "Novinky (čo je nové)" if lang == SK else "What is new (changelog)"
    return (
        f"- {label}: {page_url(lang)} (Atom: {absolute(ATOM_PATH[EN], lang)},"
        f" JSON: {absolute(JSON_PATH[EN], lang)})\n"
    )


# ── GitHub Release text (run by hand after a deploy) ─────────────────────────


def release_body(since: date, until: date | None = None, today: date | None = None) -> str:
    """Markdown for a GitHub Release: the English published entries dated
    ``since`` .. ``until`` (inclusive), newest first."""
    until = until or today or _today()
    rows = [e for e in published(today) if since <= e.day <= until]
    out = [f"What is new, {since.isoformat()} to {until.isoformat()}.", ""]
    for entry in rows:
        out.append(f"### {entry.title[EN]}")
        out.append("")
        out.append(f"{entry.body[EN]} ([{format_day(entry.day, EN)}]({entry_url(entry, EN)}))")
        out.append("")
    if not rows:
        out.append("No published entry in this period.")
        out.append("")
    out.append(f"Every change: {page_url(EN)}")
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m oncofiles.releases",
        description="Check releases.toml, or print a GitHub Release body.",
    )
    parser.add_argument("--check", action="store_true", help="list broken rules, exit 1 if any")
    parser.add_argument("--since", type=date.fromisoformat, help="first day (YYYY-MM-DD)")
    parser.add_argument("--until", type=date.fromisoformat, help="last day (default: today)")
    args = parser.parse_args(argv)
    found = problems()
    if args.check or args.since is None:
        for key, errs in sorted(found.items()):
            print(f"{key}: {', '.join(sorted(set(errs)))}")
        print(f"{len(load())} entries, {len(published())} published, {len(found)} with problems")
        return 1 if found else 0
    print(release_body(args.since, args.until), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

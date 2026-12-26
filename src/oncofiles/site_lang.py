"""Zdravomat: the Slovak site on its own domain (maintainer decision 2026-12-03).

The English product stays **Oncofiles** on ``EN_SITE_URL`` (oncofiles.com); the
Slovak one is **Zdravomat** on ``SK_SITE_URL`` (zdravomat.sk), served by this
same app and process. ``SK_SITE_URL`` empty (the default) switches all of it
off: ``SiteLangMiddleware`` then hands every request on untouched and the app
answers exactly as before (lock test), so a deploy before DNS/TLS is safe.

While it is on, for a GET/HEAD:

* the request's ``Host`` decides the site: one of :func:`sk_hostnames` is
  ``sk``, anything else is ``en``; ``www.<sk host>`` answers 301 to the apex;
* :data:`PAGES` is the ONE table of page pairs (English path, Slovak path, the
  internal route serving the Slovak page, old Slovak paths on oncofiles.com).
  An old Slovak path on the English host and a Slovak slug there answer 301 to
  the Slovak site; an English-only path on the Slovak host answers 301 to the
  English site; a Slovak slug is served by its internal route (rewrite, no new
  route exists, so nothing of it is reachable while the feature is off);
* ``GET /dashboard`` on the Slovak host answers 302 to
  ``{EN_SITE_URL}/dashboard?lang=sk``, except the sign-in step of an MCP
  OAuth flow (``/dashboard?next=/authorize…``, #1310), which is served there
  in Slovak so the Zdravomat connector's session cookie is set on its own
  host (the Google client lists zdravomat.sk as a JS origin). ``/mcp``,
  ``/api/*``, ``/oauth/*``, ``/authorize*``, ``/inbound/*`` and every other
  path outside the table pass untouched;
* every HTML page of the table (and ``/dashboard`` on the English host) is
  rendered server-side in the request's language by :func:`render_page`, the
  Python equivalent of the landing's ``applyLang()``: text of ``data-<l>``
  elements, ``content`` of ``meta``, ``placeholder`` / ``alt`` / ``aria-label``
  / ``title`` / ``href`` from their ``data-<l>-*`` twins, ``video`` ``src`` /
  ``poster``, ``<html lang>``. The ``data-*`` attributes stay, so the client
  scripts keep working. An element left empty in the template stays empty
  (#1110: attribute-only text such as the closed-mode overlay). On top: the
  brand mark (``oncofiles.`` / ``zdravomat.`` as ``data-sk`` / ``data-en`` twins
  on the logo text), the SK/EN toggle as a plain link to the equivalent page on
  the other site (to English with ``?lang=en``, which oncofiles.com stores so
  it never bounces the visitor back), canonical / hreflang / og:url /
  og:locale / og:site_name / og:image per host, JSON-LD per language (Slovak:
  ``"name": "Zdravomat"``, ``"alternateName": "Oncofiles"``, the FAQPage built
  from the visible Slovak FAQ) and site-relative links mapped through the table;
* ``/robots.txt`` and ``/sitemap.xml`` are generated per host from the table,
  ``/llms.txt`` on the Slovak host is the Slovak text (the ``/llms-sk.txt``
  route), and ``/site-lang.js`` + ``/site-lang.css`` exist (they are only
  referenced by rendered pages): the script sends a visitor of the English site
  whose first browser language is Slovak once to the Slovak site (no stored
  ``oncofiles_lang = en``, no ``?lang=en``, not a bot), and keeps
  ``oncofiles_lang`` equal to the rendered language for the page scripts.

The templates (landing.html, dashboard.html, demo.html) and the page routes are
not changed by this module; everything above is applied to their responses.
Lock tests: ``tests/test_site_lang.py``.
"""

from __future__ import annotations

import html as _html
import json
import logging
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from oncofiles.csp_hashes import HASHED_PATHS, with_script_hashes

logger = logging.getLogger(__name__)

SK = "sk"
EN = "en"
LANGS = (SK, EN)
BRAND = {SK: "Zdravomat", EN: "Oncofiles"}
BRAND_MARK = {SK: "zdravomat", EN: "oncofiles"}
LOCALE = {SK: "sk_SK", EN: "en_US"}
# The origin every page and JSON-LD block of the templates hardcodes.
LEGACY_ORIGIN = "https://oncofiles.com"
# A Slovak host for local tests and development, accepted while the feature is
# on (``*.localhost`` resolves to 127.0.0.1 in browsers).
DEV_SK_HOSTNAMES = frozenset({"zdravomat.localhost"})

_PKG = Path(__file__).parent
# Slovak assets provided with the Slovak copy (#1120); until a file exists the
# English one is used and the path is not served.
OG_IMAGE_SK = "/og-image-sk.png"
FAVICON_SK = "/favicon-sk.svg"
LANDING_JSONLD_SK = "landing_sk.jsonld"  # the landing's JSON-LD on the Slovak site
# Paths whose requests are never redirected or rewritten (also not the www redirect).
EXEMPT_PREFIXES = (
    "/mcp",
    "/ops/",
    "/api/",
    "/oauth/",
    "/authorize",
    "/inbound/",
    "/.well-known/",
    "/register",
    "/token",
    "/revoke",
    "/health",
    "/readiness",
    "/status",
    "/metrics",
)


# ── the one table ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Page:
    """One page that exists on both sites (or on one of them).

    ``en`` / ``sk``: its path on the English / Slovak site (None = no such
    page). ``route_sk``: the app route serving the Slovak page when it is not
    ``sk`` itself. ``legacy``: the old Slovak paths on oncofiles.com, which
    answer 301 to the Slovak site. ``render``: an HTML page rendered per
    language. ``priority``: listed in the sitemap with this priority.
    """

    key: str
    en: str | None
    sk: str | None
    route_sk: str | None = None
    legacy: tuple[str, ...] = ()
    render: bool = True
    priority: str | None = None
    changefreq: str = "monthly"
    sitemap_sk: bool = True

    def path(self, site: str) -> str | None:
        return self.sk if site == SK else self.en

    @property
    def shared(self) -> bool:
        """The same path on both sites (the language comes from the host)."""
        return self.en is not None and self.en == self.sk


PAGES: tuple[Page, ...] = (
    Page("landing", "/", "/", priority="1.0", changefreq="weekly"),
    Page("demo", "/demo", "/demo", priority="0.8"),
    Page("demo_assistant", "/demo/assistant", "/demo/assistant"),
    Page(
        "privacy",
        "/privacy",
        "/ochrana-sukromia",
        route_sk="/sk/privacy",
        legacy=("/sk/privacy",),
        priority="0.5",
    ),
    Page(
        "terms",
        "/terms",
        "/podmienky",
        route_sk="/sk/terms",
        legacy=("/sk/terms",),
        priority="0.5",
    ),
    Page("oncology", "/oncology", "/onkologia", legacy=("/onkologia",), priority="0.7"),
    Page("eu", "/eu", "/slovensko", route_sk="/sk", legacy=("/sk",), priority="0.8"),
    # #1248: records from EZK (npz.sk) by hand, print to PDF, hand over
    Page("ezk_guide", "/guides/ezk", "/navody/ezk", priority="0.6"),
    # #1392: docs for builders (MCP), not linked from the landing navigation
    Page("builders_docs", "/docs/builders", "/dokumentacia/pre-tvorcov", priority="0.5"),
    # #1592: release notes from one source (releases.toml) and their feeds
    Page("changelog", "/changelog", "/novinky", priority="0.6", changefreq="weekly"),
    Page("changelog_atom", "/changelog.atom", "/novinky.atom", render=False),
    Page("changelog_json", "/changelog.json", "/novinky.json", render=False),
    Page(
        "movement_atlas_use_case",
        "/use-cases/movement-atlas",
        "/pouzitie/pohybovy-atlas",
        legacy=("/pouzitie/pohybovy-atlas",),
        priority="0.7",
    ),
    # landing-v2: the single landing split into subpages (one shared shell,
    # site_pages.py). Both paths of each pair are real app routes.
    Page("start", "/start", "/zacat", priority="0.9"),
    Page("how_it_works", "/how-it-works", "/ako-to-funguje", priority="0.8"),
    Page("ask", "/ask", "/pytajte-sa", priority="0.8"),
    Page("use_cases", "/use-cases", "/pouzitie", priority="0.7"),
    Page("your_data", "/your-data", "/vase-udaje", priority="0.6"),
    Page("faq", "/faq", "/otazky", priority="0.7"),
    Page("about", "/about", "/o-nas", priority="0.5"),
    # The interactive atlas has one (Slovak) interface and its own canonical:
    # served as it is on both hosts, listed once.
    Page(
        "movement_atlas",
        "/movement-atlas",
        "/movement-atlas",
        render=False,
        priority="0.6",
        sitemap_sk=False,
    ),
    Page("oncoteam", "/oncoteam", None),
    Page(
        "llms",
        "/llms.txt",
        "/llms.txt",
        route_sk="/llms-sk.txt",
        legacy=("/llms-sk.txt",),
        render=False,
    ),
)

PAGE_BY_KEY = {p.key: p for p in PAGES}
_EN_PATHS = {p.en: p for p in PAGES if p.en}
_SK_PATHS = {p.sk: p for p in PAGES if p.sk}
_LEGACY = {old: p for p in PAGES for old in p.legacy}


# ── configuration ────────────────────────────────────────────────────────────


def _origin(url: str) -> str | None:
    """``scheme://host[:port]`` of an http(s) URL, else None."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    return f"{parts.scheme}://{parts.netloc}".lower()


def _config():
    # imported on use: offline tools (job_dryrun) import inbound_email, which
    # imports this module, and must never load oncofiles.config
    from oncofiles import config

    return config


def sk_base() -> str:
    """The Slovak site's origin, '' while the feature is off."""
    return _origin(_config().SK_SITE_URL or "") or ""


def en_base() -> str:
    return _origin(_config().EN_SITE_URL or "") or LEGACY_ORIGIN


def enabled() -> bool:
    return bool(sk_base())


def base_url(site: str) -> str:
    return sk_base() if site == SK else en_base()


def _hostname(host: str) -> str:
    """Lower-case host name of a Host header value, without port or final dot."""
    host = (host or "").strip().lower()
    if host.startswith("["):  # IPv6 literal
        return host.split("]", 1)[0] + "]"
    return host.rsplit(":", 1)[0].rstrip(".") if ":" in host else host.rstrip(".")


def _numeric_port(host: str) -> str:
    """The port of a Host header value when it is a plain number 1-65535,
    else "" (#1618: anything else is dropped from the www redirect)."""
    host = (host or "").strip()
    if host.startswith("["):  # IPv6 literal: the port follows "]:"
        host = host.split("]", 1)[1] if "]" in host else ""
    if ":" not in host:
        return ""
    port = host.rsplit(":", 1)[1]
    if not (port.isascii() and port.isdigit()) or len(port) > 5:
        return ""
    return port if 1 <= int(port) <= 65535 else ""


def sk_hostnames() -> frozenset[str]:
    """Host names that are the Slovak site (apex and www), empty while off."""
    base = sk_base()
    if not base:
        return frozenset()
    apex = _hostname(urlsplit(base).netloc).removeprefix("www.")
    names = {apex, *DEV_SK_HOSTNAMES}
    return frozenset(names | {"www." + n for n in names})


def site_for_host(host: str) -> str:
    return SK if _hostname(host) in sk_hostnames() else EN


def other_site(site: str) -> str:
    return EN if site == SK else SK


def page_url(page: Page, site: str) -> str | None:
    path = page.path(site)
    return None if path is None else base_url(site) + path


def sk_terms_url(sk_site_url: str | None = None) -> str:
    """The Slovak terms page (e-mail lines): the Slovak site while the feature
    is on, else the #1008 page on oncofiles.com. ``sk_site_url`` given = that
    value instead of the config (inbound_email passes the env at import)."""
    base = sk_base() if sk_site_url is None else (_origin(sk_site_url.strip()) or "")
    return base + PAGE_BY_KEY["terms"].sk if base else LEGACY_ORIGIN + "/sk/terms"


def mail_dashboard_url(lang: str, fragment: str = "") -> str:
    """The dashboard link of an e-mail in its language (the ONE helper of
    every mail, unslop U-012). Slovak: the Slovak site's ``/dashboard`` while
    it is on (it answers 302 to ``{EN}/dashboard?lang=sk``, and browsers keep
    the ``#fragment`` across the redirect), else ``{EN}/dashboard?lang=sk``.
    Anything else: ``{EN}/dashboard``. ``fragment`` without the ``#``."""
    frag = f"#{fragment}" if fragment else ""
    if lang == SK:
        base = sk_base()
        return f"{base}/dashboard{frag}" if base else f"{en_base()}/dashboard?lang=sk{frag}"
    return f"{en_base()}/dashboard{frag}"


def mail_page_url(lang: str, key: str, fragment: str = "") -> str:
    """A page of :data:`PAGES` (by key) for an e-mail in its language.
    Slovak: the Slovak site while it is on; else the page's Slovak route on
    the English host (every subpage pair is a real route there), or the
    English path with ``?lang=sk`` for a page shared by both sites."""
    page = PAGE_BY_KEY[key]
    frag = f"#{fragment}" if fragment else ""
    if lang == SK and page.sk is not None:
        base = sk_base()
        if base:
            return base + page.sk + frag
        if page.shared:
            return en_base() + page.en + "?lang=sk" + frag
        return en_base() + (page.route_sk or page.sk) + frag
    return en_base() + page.en + frag


def og_image_sk_exists() -> bool:
    return (_PKG / OG_IMAGE_SK.lstrip("/")).is_file()


def favicon_sk_exists() -> bool:
    return (_PKG / FAVICON_SK.lstrip("/")).is_file()


def landing_jsonld_sk() -> str | None:
    """The Slovak landing JSON-LD (``{{VERSION}}`` replaced), None until it exists."""
    path = _PKG / LANDING_JSONLD_SK
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8").replace("{{VERSION}}", _config().VERSION)


# ── URL helpers ──────────────────────────────────────────────────────────────


def _with_query(url: str, query: str, *, set_lang: str | None = None) -> str:
    """``url`` plus ``query``; ``set_lang`` replaces any ``lang`` parameter."""
    pairs = parse_qsl(query, keep_blank_values=True)
    if set_lang is not None:
        pairs = [(k, v) for k, v in pairs if k != "lang"] + [("lang", set_lang)]
    if not pairs:
        return url
    return url + ("&" if "?" in url else "?") + urlencode(pairs)


def _query_lang(query: str) -> str | None:
    for k, v in parse_qsl(query, keep_blank_values=True):
        if k == "lang":
            return v
    return None


def link_target(path: str, query: str, site: str) -> str | None:
    """Where a site-relative link ``path?query`` on a page of ``site`` must
    point, or None to leave it. Cross-site links are absolute; a link from the
    Slovak site to an English page carries ``lang=en`` (stored there, so the
    visitor is never sent back)."""
    if site == SK:
        if path == "/dashboard":
            return _with_query(en_base() + path, query, set_lang=SK)
        if path in _SK_PATHS:
            return None
        if path in _LEGACY:
            return _with_query(_LEGACY[path].sk, query)
        if path in _EN_PATHS:
            return _with_query(en_base() + path, query, set_lang=EN)
        return None
    if path in _EN_PATHS:
        return None
    page = _LEGACY.get(path) or _SK_PATHS.get(path)
    if page is not None:
        return _with_query(sk_base() + page.sk, query)
    return None


def map_href(href: str, site: str) -> str | None:
    """New value of an ``href`` on a page of ``site``, or None to keep it."""
    absolute = False
    rest = href
    if href.startswith(LEGACY_ORIGIN + "/") or href == LEGACY_ORIGIN:
        absolute, rest = True, href[len(LEGACY_ORIGIN) :] or "/"
    elif not href.startswith("/") or href.startswith("//"):
        return None
    path, _, frag = rest.partition("#")
    path, _, query = path.partition("?")
    target = link_target(path, query, site)
    if target is None:
        # an absolute link to a Slovak-only page, written on a Slovak page: keep
        # it on the Slovak site (a link to a shared path stays as written)
        if absolute and site == SK and path in _SK_PATHS and path not in _EN_PATHS:
            target = _with_query(sk_base() + path, query)
        else:
            return None
    if target.startswith("/") and absolute:
        target = base_url(site) + target
    return target + ("#" + frag if frag else "")


def map_abs_url(url: str, site: str) -> str:
    """An absolute oncofiles.com URL in head meta or JSON-LD, moved to ``site``:
    a page goes to its equivalent, the share image to the language's image,
    any other path (assets exist on both hosts) to the same path."""
    if not (url.startswith(LEGACY_ORIGIN + "/") or url == LEGACY_ORIGIN):
        return url
    rest = url[len(LEGACY_ORIGIN) :] or "/"
    path, _, query = rest.partition("?")
    base = base_url(site)
    if path == "/og-image.png" and site == SK and og_image_sk_exists():
        return base + OG_IMAGE_SK
    page = _EN_PATHS.get(path) if site == EN else (_SK_PATHS.get(path) or _LEGACY.get(path))
    if page is None and site == SK:
        en_page = _EN_PATHS.get(path)
        if en_page is not None and en_page.sk:
            page = en_page
    if page is not None and page.path(site):
        return base + page.path(site)
    return base + path + ("?" + query if query else "")


# ── request routing ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Action:
    """What the middleware does with one request.

    kind: ``pass`` (untouched), ``redirect`` (``status``, ``location``),
    ``serve`` (call the app at ``route``; render the HTML when ``render``),
    ``robots`` / ``sitemap`` / ``asset`` (answered here).
    """

    kind: str
    site: str = EN
    status: int = 0
    location: str = ""
    route: str = ""
    page: Page | None = None
    render: bool = False
    mode: str = "site"  # "site": a page of one site; "app": the bilingual dashboard
    lang: str = EN
    asset: str = ""


PASS = Action("pass")


def authorize_sign_in(query: str) -> bool:
    """``query`` carries exactly one ``next`` that the #898 validator
    (``server._safe_authorize_next``) accepts: the sign-in step of an MCP
    OAuth flow (#1310)."""
    nexts = [v for k, v in parse_qsl(query, keep_blank_values=True) if k == "next"]
    if len(nexts) != 1:
        return False
    from oncofiles.server import _safe_authorize_next  # the one rule, imported on use

    return _safe_authorize_next(nexts[0]) is not None


_PATH_SAFE = "/:@!$&'()*+,;=-._~%"
ASSETS = {
    "/site-lang.js": ("site_lang.js", "application/javascript; charset=utf-8"),
    "/site-lang.css": ("site_lang.css", "text/css; charset=utf-8"),
    OG_IMAGE_SK: (OG_IMAGE_SK.lstrip("/"), "image/png"),
    FAVICON_SK: (FAVICON_SK.lstrip("/"), "image/svg+xml"),
}
_ASSET_PRESENT = {OG_IMAGE_SK: og_image_sk_exists, FAVICON_SK: favicon_sk_exists}


def resolve(method: str, host: str, path: str, query: str = "") -> Action:
    """The pure routing decision (feature on); see the module docstring."""
    if method not in ("GET", "HEAD") or not enabled():
        return PASS
    if any(path == p.rstrip("/") or path.startswith(p) for p in EXEMPT_PREFIXES):
        return PASS
    site = site_for_host(host)
    name = _hostname(host)
    if site == SK and name.startswith("www."):
        apex = name.removeprefix("www.")
        base = sk_base()
        if _hostname(urlsplit(base).netloc).removeprefix("www.") != apex:
            port = _numeric_port(host)
            base = f"{urlsplit(base).scheme}://{apex}" + (f":{port}" if port else "")
        location = _with_query(base + quote(path, safe=_PATH_SAFE), query)
        return Action("redirect", site, 301, location)
    if path == "/robots.txt":
        return Action("robots", site)
    if path == "/sitemap.xml":
        return Action("sitemap", site)
    if path in ASSETS and (path not in _ASSET_PRESENT or _ASSET_PRESENT[path]()):
        return Action("asset", site, asset=path)
    lang_q = _query_lang(query)
    if site == SK:
        if path == "/dashboard":
            if authorize_sign_in(query):
                # #1310: the sign-in step of the Zdravomat connector's OAuth
                # flow stays on this host, so the session cookie is set here
                # and the way back to /authorize does not leave it
                return Action("serve", site, route=path, render=True, mode="app", lang=SK)
            return Action("redirect", site, 302, _with_query(en_base() + path, query, set_lang=SK))
        page = _SK_PATHS.get(path)
        if page is not None:
            if page.render and page.shared and lang_q == EN:
                return Action("redirect", site, 301, _with_query(en_base() + page.en, query))
            route = page.route_sk or page.sk
            return Action("serve", site, route=route, page=page, render=page.render, lang=SK)
        if path in _LEGACY:
            return Action("redirect", site, 301, _with_query(sk_base() + _LEGACY[path].sk, query))
        page = _EN_PATHS.get(path)
        if page is not None:
            return Action("redirect", site, 301, _with_query(en_base() + page.en, query))
        return Action("pass", site)
    page = _EN_PATHS.get(path)
    if page is not None:
        if page.render and page.shared and lang_q == SK:
            return Action("redirect", site, 301, _with_query(sk_base() + page.sk, query))
        return Action("serve", site, route=path, page=page, render=page.render, lang=EN)
    page = _LEGACY.get(path) or _SK_PATHS.get(path)
    if page is not None:
        return Action("redirect", site, 301, _with_query(sk_base() + page.sk, query))
    if path == "/dashboard":
        lang = lang_q if lang_q in LANGS else EN
        return Action("serve", site, route=path, render=True, mode="app", lang=lang)
    return Action("pass", site)


# ── generated responses ──────────────────────────────────────────────────────


def robots_txt(site: str) -> str:
    base = base_url(site)
    private = "Disallow: /mcp\nDisallow: /api/\nDisallow: /dashboard/verify\n"
    bots = "".join(
        f"User-agent: {bot}\nAllow: /\nAllow: /llms.txt\n{private}\n"
        for bot in ("GPTBot", "ClaudeBot", "PerplexityBot")
    )
    return (
        "User-agent: *\nAllow: /\n"
        f"{private}"
        "Disallow: /status\nDisallow: /metrics\n\n"
        "# LLM crawlers — allow the site + llms.txt, block private endpoints\n"
        f"{bots}"
        f"Sitemap: {base}/sitemap.xml\n"
    )


def sitemap_xml(site: str, today: str | None = None) -> str:
    today = today or datetime.now(UTC).strftime("%Y-%m-%d")
    rows = []
    for page in PAGES:
        path = page.path(site)
        if not page.priority or path is None or (site == SK and not page.sitemap_sk):
            continue
        links = ""
        sk_url, en_url = page_url(page, SK), page_url(page, EN)
        if page.sk and page.en and page.sitemap_sk:
            links = (
                f'<xhtml:link rel="alternate" hreflang="sk" href="{sk_url}"/>'
                f'<xhtml:link rel="alternate" hreflang="en" href="{en_url}"/>'
                f'<xhtml:link rel="alternate" hreflang="x-default" href="{en_url}"/>'
            )
        rows.append(
            f"  <url><loc>{base_url(site)}{path}</loc><lastmod>{today}</lastmod>"
            f"<priority>{page.priority}</priority><changefreq>{page.changefreq}</changefreq>"
            f"{links}</url>\n"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'
        ' xmlns:xhtml="http://www.w3.org/1999/xhtml">\n' + "".join(rows) + "</urlset>\n"
    )


_ASSET_CACHE: dict[str, bytes] = {}


def asset_bytes(path: str) -> tuple[bytes, str]:
    name, media_type = ASSETS[path]
    if name not in _ASSET_CACHE:
        _ASSET_CACHE[name] = (_PKG / name).read_bytes()
    return _ASSET_CACHE[name], media_type


# ── server-side applyLang ────────────────────────────────────────────────────

_VOID = frozenset(
    [
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    ]
)
_ATTR_RE = re.compile(r"""\s*([^\s"'>/=]+)(?:\s*=\s*("[^"]*"|'[^']*'|[^\s>]+))?""")
_TAG_NAME_RE = re.compile(r"<[^\s/>]+")


@dataclass
class _El:
    tag: str
    attrs: dict[str, str | None]
    start: int
    tag_end: int
    close_start: int | None = None
    close_end: int | None = None


class _Scanner(HTMLParser):
    """Every element with its exact source offsets (start tag, end tag)."""

    def __init__(self, src: str):
        super().__init__(convert_charrefs=True)
        self.src = src
        self._lines = [0] + [m.end() for m in re.finditer("\n", src)]
        self.elements: list[_El] = []
        self._stack: list[_El] = []
        self.head_close: int | None = None

    def _offset(self) -> int:
        line, col = self.getpos()
        return self._lines[line - 1] + col

    def _add(self, tag: str, attrs, void: bool) -> None:
        start = self._offset()
        raw = self.get_starttag_text() or ""
        values: dict[str, str | None] = {}
        for k, v in attrs:
            values.setdefault(k, v)
        el = _El(tag, values, start, start + len(raw))
        self.elements.append(el)
        if not void:
            self._stack.append(el)

    def handle_starttag(self, tag, attrs):
        self._add(tag, attrs, tag in _VOID)

    def handle_startendtag(self, tag, attrs):
        self._add(tag, attrs, True)

    def handle_endtag(self, tag):
        start = self._offset()
        if tag == "head" and self.head_close is None:
            self.head_close = start
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i].tag == tag:
                el = self._stack[i]
                el.close_start = start
                gt = self.src.find(">", start)
                el.close_end = len(self.src) if gt == -1 else gt + 1
                del self._stack[i:]
                return


def _attr_spans(raw: str) -> dict[str, tuple[int, int]]:
    """``name -> (start, end)`` of each attribute in a raw start tag."""
    m = _TAG_NAME_RE.match(raw)
    pos = m.end() if m else 0
    spans: dict[str, tuple[int, int]] = {}
    while True:
        m = _ATTR_RE.match(raw, pos)
        if not m or not m.group(1) or m.end() == pos:
            return spans
        spans.setdefault(m.group(1).lower(), (m.start(1), m.end()))
        pos = m.end()


def _set_attrs(raw: str, changes: dict[str, str | None]) -> str:
    """The start tag with attribute values replaced (None = removed), appended
    when absent; everything else byte for byte."""
    for name, value in changes.items():
        spans = _attr_spans(raw)
        new = "" if value is None else f'{name}="{_html.escape(value, quote=True)}"'
        if name in spans:
            a, b = spans[name]
            if value is None:
                while a > 0 and raw[a - 1] in " \t\n":
                    a -= 1
            raw = raw[:a] + new + raw[b:]
        elif value is not None:
            end = len(raw) - (2 if raw.endswith("/>") else 1)
            raw = raw[:end].rstrip(" ") + " " + new + raw[end:]
    return raw


def _brand_sub(text: str, site: str) -> str:
    if site == SK:
        return re.sub(r"\bOncofiles\b", BRAND[SK], text)
    return text


def _brand_hooks(src: str) -> str:
    """Put the brand mark into ``data-sk`` / ``data-en`` twins wherever a
    template draws it (logo text, the dashboard title, page footers)."""
    mark = (
        f'<span class="site-brand" data-sk="{BRAND_MARK[SK]}" data-en="{BRAND_MARK[EN]}">'
        f"{BRAND_MARK[EN]}</span>"
    )
    # landing.html, demo.html, the use-case pages
    src = re.sub(
        r'(<a class="logo"[^>]*?)aria-label="Oncofiles"([^>]*>)oncofiles(<span>\.</span>)',
        lambda m: (
            f'{m.group(1)}aria-label="Oncofiles" data-sk-label="{BRAND[SK]}" '
            f'data-en-label="{BRAND[EN]}"{m.group(2)}{mark}{m.group(3)}'
        ),
        src,
    )
    # dashboard.html (app and demo)
    src = src.replace(
        '<div class="logo">oncofiles<span class="logo-dot">.</span>',
        f'<div class="logo">{mark}<span class="logo-dot">.</span>',
    )
    src = src.replace(
        "<title>Oncofiles Dashboard</title>",
        '<title data-sk="Zdravomat Dashboard" data-en="Oncofiles Dashboard">'
        "Oncofiles Dashboard</title>",
    )
    # topic pages (/oncology, /onkologia, /eu, /sk)
    src = src.replace(
        '<a class="logo" href="/">Onco<span>files</span></a>',
        f'<a class="logo" href="/">{mark}</a>',
    )
    sk_host = _hostname(urlsplit(sk_base()).netloc) if sk_base() else "zdravomat.sk"
    en_host = _hostname(urlsplit(en_base()).netloc)
    src = src.replace(
        '<a href="/">&larr; oncofiles.com</a>',
        f'<a href="/" data-sk="← {sk_host}" data-en="← {en_host}">&larr; oncofiles.com</a>',
    )
    # legal pages
    return src.replace(
        '<footer><a href="/">← Oncofiles</a>',
        '<footer><a href="/" data-sk="← Zdravomat" data-en="← Oncofiles">← Oncofiles</a>',
    )


def _toggle_hooks(src: str, site: str, alt: str | None) -> str:
    """The SK/EN toggle becomes a plain link to the same page on the other site."""
    if not alt:
        return src
    other = EN if site == SK else SK
    host = _hostname(urlsplit(alt).netloc) if alt.startswith("http") else ""
    label = "English" if other == EN else "Slovensky"
    if host:
        label = f"{label} – {host}"
    link = (
        f'<a id="lang-toggle" class="lang site-switch" href="{_html.escape(alt)}" '
        f'hreflang="{other}" lang="{other}" aria-label="{label}">{other.upper()}</a>'
    )
    # landing.html, demo.html
    src = re.sub(r'<button\b[^>]*\bid="lang-toggle"[^>]*>[^<]*</button>', lambda _m: link, src)
    # dashboard.html (/demo): the other language's button
    button = rf'<button id="lang-btn-{other}" data-action="setDashLang\|{other}">'
    return re.sub(
        button + rf"{other.upper()}</button>",
        lambda _m: (
            f'<a id="lang-btn-{other}" class="site-switch" href="{_html.escape(alt)}" '
            f'hreflang="{other}" lang="{other}">{other.upper()}</a>'
        ),
        src,
    )


@dataclass
class _Ctx:
    lang: str
    mode: str  # "site" | "app"
    page: Page | None = None
    title: str | None = None
    description: str | None = None
    faq: list[tuple[str, str]] = field(default_factory=list)
    og: dict[str, str] = field(default_factory=dict)  # og:title / og:description in lang

    @property
    def site(self) -> str | None:
        return self.lang if self.mode == "site" else None


def _lang_value(el: _El, lang: str) -> str | None:
    return el.attrs.get(f"data-{lang}")


def _inner_text(src: str, el: _El) -> str:
    if el.close_start is None:
        return ""
    return _html.unescape(re.sub(r"<[^>]+>", "", src[el.tag_end : el.close_start]))


def _collect(src: str, sc: _Scanner, ctx: _Ctx) -> None:
    """Title, description and (Slovak) FAQ as the rendered page shows them."""
    lang = ctx.lang
    for el in sc.elements:
        if el.tag == "title" and ctx.title is None:
            value = _lang_value(el, lang)
            ctx.title = value if value is not None else _inner_text(src, el).strip()
            if ctx.site == SK:
                ctx.title = _brand_sub(ctx.title, SK)
        elif el.tag == "meta" and el.attrs.get("name") == "description" and ctx.description is None:
            ctx.description = _lang_value(el, lang) or el.attrs.get("content")
        elif el.tag == "meta" and el.attrs.get("property") in ("og:title", "og:description"):
            value = _lang_value(el, lang)
            if value is not None:
                ctx.og[el.attrs["property"]] = value
    if ctx.site != SK:
        return
    ctx.faq = _faq_from(src, sc, SK)


_HEADINGS = frozenset({"h2", "h3", "h4", "h5"})


def _faq_from(src: str, sc: _Scanner, lang: str) -> list[tuple[str, str]]:
    """Every visible FAQ item of a page in ``lang``: each ``<details class="qa">``
    (question = the heading inside ``<summary>``, at any level; answer = the
    texts of its ``div.a``, a link as "label: absolute URL"). The ONE FAQ
    builder of the FAQPage JSON-LD (site_pages uses it for both languages)."""
    items: list[list] = []
    end = -1
    where = ""
    for e in sc.elements:
        classes = (e.attrs.get("class") or "").split()
        if e.tag == "details" and "qa" in classes:
            items.append(["", []])
            end = e.close_start if e.close_start is not None else len(src)
            where = ""
            continue
        if not items or e.start > end:
            continue
        if e.tag == "summary":
            where = "q"
        elif e.tag == "div" and "a" in classes:
            where = "a"
        value = _lang_value(e, lang)
        if value is None:
            continue
        if where == "q" and e.tag in _HEADINGS:
            items[-1][0] = value
        elif where == "a":
            if e.tag == "a":
                url = e.attrs.get(f"data-{lang}-href") or e.attrs.get("href") or ""
                mapped = map_href(url, lang) or url
                if mapped.startswith("/"):
                    origin = (sk_base() or "https://zdravomat.sk") if lang == SK else en_base()
                    mapped = origin + mapped
                value += ": " + mapped
            items[-1][1].append(value)
    return [(q, " ".join(parts)) for q, parts in items if q]


def faq_entries(src: str, lang: str) -> list[tuple[str, str]]:
    """``(question, answer)`` of every ``details.qa`` of ``src`` in ``lang``."""
    sc = _Scanner(src)
    sc.feed(src)
    sc.close()
    return _faq_from(src, sc, lang)


_BRAND_TYPES = {"SoftwareApplication", "Organization", "WebSite"}
_PAGE_TYPES = {"WebPage", "MedicalWebPage"}
_URL_KEYS = {"url", "@id", "image", "logo", "thumbnailUrl", "contentUrl", "embedUrl"}


def _ld_node(node, ctx: _Ctx, localized: bool = False):
    site = ctx.site or EN
    if isinstance(node, list):
        return [_ld_node(n, ctx, localized) for n in node]
    if not isinstance(node, dict):
        return node
    out = {}
    for key, value in node.items():
        if key in _URL_KEYS and isinstance(value, str):
            out[key] = map_abs_url(value, site)
        elif key == "inLanguage":
            out[key] = site
        else:
            out[key] = _ld_node(value, ctx, localized)
    types = out.get("@type")
    types = set(types) if isinstance(types, list) else {types}
    # a block written in one language (data-ld-lang) is already localized:
    # only its addresses and language move to the site
    if site == SK and not localized:
        if types & _BRAND_TYPES and out.get("name") == BRAND[EN]:
            out["name"] = BRAND[SK]
            out.setdefault("alternateName", BRAND[EN])
        if types & _PAGE_TYPES:
            if ctx.title:
                out["name"] = ctx.title
            if ctx.description and "description" in out:
                out["description"] = ctx.description
        if "SoftwareApplication" in types and ctx.description and "description" in out:
            out["description"] = ctx.description
        if "FAQPage" in types and ctx.faq:
            out["mainEntity"] = [
                {
                    "@type": "Question",
                    "name": q,
                    "acceptedAnswer": {"@type": "Answer", "text": a},
                }
                for q, a in ctx.faq
            ]
    return out


def _json_ld(text: str, ctx: _Ctx, localized: bool = False) -> str | None:
    try:
        data = json.loads(text)
    except ValueError:
        return None
    body = json.dumps(_ld_node(data, ctx, localized), ensure_ascii=False, indent=2).replace(
        "</", "<\\/"
    )
    lead = text[: len(text) - len(text.lstrip())]
    trail = text[len(text.rstrip()) :]
    return lead + body + trail


def _json_ld_file(old: str, text: str) -> str:
    """A ready-made JSON-LD file in place of a block (keeps the block's
    surrounding whitespace; ``</`` cannot close the script)."""
    lead = old[: len(old) - len(old.lstrip())]
    trail = old[len(old.rstrip()) :]
    return lead + text.strip().replace("</", "<\\/") + trail


def _line_extend(src: str, a: int, b: int) -> tuple[int, int]:
    """Grow ``[a, b)`` to whole lines when nothing else is on them."""
    s = a
    while s > 0 and src[s - 1] in " \t":
        s -= 1
    if s == 0 or src[s - 1] == "\n":
        e = b
        while e < len(src) and src[e] in " \t":
            e += 1
        if e < len(src) and src[e] == "\n":
            return s, e + 1
    return a, b


def _seo_block(page: Page, site: str, indent: str) -> str:
    own = page_url(page, site)
    lines = [f'<link rel="canonical" href="{own}">']
    sk_url, en_url = page_url(page, SK), page_url(page, EN)
    if sk_url and en_url:
        lines += [
            f'<link rel="alternate" hreflang="sk" href="{sk_url}">',
            f'<link rel="alternate" hreflang="en" href="{en_url}">',
            f'<link rel="alternate" hreflang="x-default" href="{en_url}">',
        ]
    return "".join(f"{indent}{line}\n" for line in lines)


def _transform(src: str, ctx: _Ctx) -> str:
    sc = _Scanner(src)
    sc.feed(src)
    sc.close()
    _collect(src, sc, ctx)
    lang, site, page = ctx.lang, ctx.site, ctx.page
    edits: list[tuple[int, int, str]] = []
    removed: list[tuple[int, int]] = []
    inject_at: int | None = None
    inject_indent = ""
    for el in sc.elements:
        a = el.attrs
        changes: dict[str, str | None] = {}
        value = _lang_value(el, lang)
        if el.tag == "html":
            changes["lang"] = lang
            if site and page is not None:
                changes["data-site"] = site
                other = EN if site == SK else SK
                alt = page_url(page, other)
                if alt:
                    changes["data-site-alt"] = alt
        if el.tag == "meta":
            if value is not None:
                changes["content"] = value
            prop = a.get("property") or a.get("name") or ""
            if site and el.attrs.get("charset") is not None and inject_at is None:
                inject_at = el.tag_end
                line_start = src.rfind("\n", 0, el.start) + 1
                indent = src[line_start : el.start]
                inject_indent = indent if not indent.strip() else ""
            if site:
                content = changes.get("content", a.get("content")) or ""
                if prop == "og:url" and page is not None:
                    changes["content"] = page_url(page, site) or content
                elif prop == "og:locale":
                    changes["content"] = LOCALE[site]
                elif prop == "og:locale:alternate":
                    changes["content"] = LOCALE[EN if site == SK else SK]
                elif prop == "og:site_name":
                    changes["content"] = BRAND[site]
                elif prop in ("og:image", "twitter:image", "og:video"):
                    changes["content"] = map_abs_url(content, site)
                elif site == SK and value is None:
                    # social cards follow the page: a card without its own
                    # data-sk twin takes the Slovak title / description
                    # twitter:* follow the og:* Slovak twins when there are any
                    if prop in ("og:title", "twitter:title"):
                        title = ctx.og.get("og:title") or ctx.title
                        if title:
                            changes["content"] = title
                    elif prop in ("og:description", "twitter:description"):
                        desc = ctx.og.get("og:description") or ctx.description
                        if desc:
                            changes["content"] = desc
                    elif prop == "og:image:alt":
                        changes["content"] = _brand_sub(content, SK)
        elif value is not None and el.close_start is not None:
            inner = src[el.tag_end : el.close_start]
            if el.tag == "title" and site == SK:
                value = _brand_sub(value, SK)
                changes[f"data-{lang}"] = value
            # #1110: a template element left empty although its Slovak text is
            # not keeps its text in the attributes only (filled by the script)
            attribute_only = not inner.strip() and (a.get("data-sk") or "").strip()
            if not attribute_only:
                text = value if "data-html" in a else _html.escape(value, quote=False)
                edits.append((el.tag_end, el.close_start, text))
        elif el.tag == "title" and site == SK and el.close_start is not None:
            text = _inner_text(src, el)
            if _brand_sub(text, SK) != text:
                edits.append((el.tag_end, el.close_start, _html.escape(_brand_sub(text, SK))))
        for attr, target in (
            ("placeholder", f"data-placeholder-{lang}"),
            ("placeholder", f"data-{lang}-placeholder"),
            ("alt", f"data-{lang}-alt"),
            ("aria-label", f"data-{lang}-label"),
            ("title", f"data-{lang}-title"),
            ("href", f"data-{lang}-href"),
        ):
            if a.get(target) is not None:
                changes[attr] = a[target]
        if el.tag == "video" and a.get(f"data-{lang}-src") is not None:
            changes["src"] = a[f"data-{lang}-src"]
            if a.get(f"data-{lang}-poster") is not None:
                changes["poster"] = a[f"data-{lang}-poster"]
        if site and el.tag == "a":
            href = changes.get("href", a.get("href"))
            classes = a.get("class") or ""
            if href and "site-switch" not in classes.split():
                mapped = map_href(href, site)
                if mapped is not None:
                    changes["href"] = mapped
                    # a language switch of a page (hreflang) to the other site
                    if a.get("hreflang") and mapped.startswith(base_url(other_site(site))):
                        changes["class"] = (classes + " site-switch").strip()
        # the "z." icon on the Slovak site and in the Slovak dashboard (?lang=sk)
        if lang == SK and el.tag == "link" and favicon_sk_exists():
            rel = (a.get("rel") or "").lower()
            if rel in ("icon", "apple-touch-icon") and a.get("href") == "/favicon.svg":
                changes["href"] = FAVICON_SK
        if site and page is not None and el.tag == "link":
            rel = (a.get("rel") or "").lower()
            if rel == "canonical" or (rel == "alternate" and a.get("hreflang")):
                removed.append(_line_extend(src, el.start, el.tag_end))
                continue
        is_ld = el.tag == "script" and a.get("type") == "application/ld+json"
        ld_lang = a.get("data-ld-lang") if is_ld else None
        if site and ld_lang and ld_lang != lang and el.close_end is not None:
            # landing-v2: one JSON-LD block per language; keep the page's own
            a_, b_ = _line_extend(src, el.start, el.close_end)
            edits.append((a_, b_, ""))
            continue
        if site and is_ld and el.close_start is not None:
            body = src[el.tag_end : el.close_start]
            sk_ld = None
            is_landing = site == SK and page is not None and page.key == "landing"
            if is_landing and not ld_lang and '"SoftwareApplication"' in body:
                sk_ld = landing_jsonld_sk()
            if sk_ld is None:
                new = _json_ld(body, ctx, localized=bool(ld_lang))
            else:
                new = _json_ld_file(body, sk_ld)
            if new is not None:
                edits.append((el.tag_end, el.close_start, new))
        if changes:
            raw = src[el.start : el.tag_end]
            edits.append((el.start, el.tag_end, _set_attrs(raw, changes)))
    for a_, b_ in removed:
        edits.append((a_, b_, ""))
    if site and page is not None:
        if removed:
            pos = removed[0][0]
            line = src[pos : src.find("<", pos)] if src.find("<", pos) != -1 else ""
            indent = line if not line.strip() else ""
            edits.append((pos, pos, _seo_block(page, site, indent)))
        elif sc.head_close is not None:
            edits.append((sc.head_close, sc.head_close, _seo_block(page, site, "")))
    if site:
        assets = (
            f'\n{inject_indent}<link rel="stylesheet" href="/site-lang.css">'
            f'\n{inject_indent}<script src="/site-lang.js"></script>'
        )
        if inject_at is None:
            head = next((e for e in sc.elements if e.tag == "head"), None)
            inject_at = head.tag_end if head is not None else 0
        edits.append((inject_at, inject_at, assets))
    return _apply(src, edits)


def resolve_language(src: str, lang: str) -> str:
    """``src`` with every ``data-sk`` / ``data-en`` twin resolved to ``lang``
    and no address moved: the shell around a page that exists in one language
    per route (``site_pages.render_article``). Works with the feature off."""
    return _transform(src, _Ctx(lang=lang, mode="app"))


def _apply(src: str, edits: list[tuple[int, int, str]]) -> str:
    """Apply non-overlapping edits; an edit inside a replaced range is dropped
    (applyLang: an outer element's textContent wins over its children)."""
    edits.sort(key=lambda e: (e[0], e[1]))
    out: list[str] = []
    pos = 0
    for a, b, text in edits:
        if a < pos:
            continue
        out.append(src[pos:a])
        out.append(text)
        pos = b
    out.append(src[pos:])
    return "".join(out)


_CACHE: OrderedDict[tuple, str] = OrderedDict()
_CACHE_MAX = 64


def render_page(html_src: str, action: Action) -> str:
    """The HTML of one response rendered for ``action`` (see module docstring)."""
    ctx = _Ctx(lang=action.lang, mode=action.mode, page=action.page)
    key = (
        hash(html_src),
        len(html_src),
        action.page.key if action.page else None,
        action.mode,
        action.lang,
        sk_base(),
        en_base(),
        og_image_sk_exists(),
        favicon_sk_exists(),
        landing_jsonld_sk() if action.page and action.page.key == "landing" else None,
    )
    cached = _CACHE.get(key)
    if cached is not None:
        _CACHE.move_to_end(key)
        return cached
    src = _brand_hooks(html_src)
    if ctx.site and action.page is not None:
        other = EN if ctx.site == SK else SK
        alt = page_url(action.page, other)
        if alt and other == EN:
            alt = _with_query(alt, "", set_lang=EN)
        src = _toggle_hooks(src, ctx.site, alt)
    out = _transform(src, ctx)
    _CACHE[key] = out
    if len(_CACHE) > _CACHE_MAX:
        _CACHE.popitem(last=False)
    return out


# ── the middleware ───────────────────────────────────────────────────────────


def _header(scope, name: bytes) -> str:
    for k, v in scope.get("headers") or []:
        if k.lower() == name:
            return v.decode("latin-1")
    return ""


def _rehash_csp(headers: list, html: str) -> list:
    """A route's own hash-based CSP (#1027) recomputed for ``html``; a
    response without one is returned unchanged."""
    out = []
    for k, v in headers:
        if k.lower() == b"content-security-policy":
            v = with_script_hashes(v.decode("latin-1"), html).encode("latin-1")
        out.append((k, v))
    return out


async def _send_simple(send, status: int, body: bytes, media_type: str, extra=()) -> None:
    headers = [
        (b"content-type", media_type.encode("latin-1")),
        (b"content-length", str(len(body)).encode("latin-1")),
        *extra,
    ]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class SiteLangMiddleware:
    """Pure ASGI; off (``SK_SITE_URL`` empty) = the app called with the very
    same scope, receive and send. Installed innermost by
    ``server._OncofilesMCP.http_app`` (inside the rate limiter and the security
    headers)."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or not enabled():
            await self.app(scope, receive, send)
            return
        action = resolve(
            scope.get("method", ""),
            _header(scope, b"host"),
            scope.get("path", ""),
            (scope.get("query_string") or b"").decode("latin-1"),
        )
        if action.kind == "pass":
            await self.app(scope, receive, send)
            return
        if action.kind == "redirect":
            await _send_simple(
                send,
                action.status,
                b"",
                "text/plain; charset=utf-8",
                [(b"location", action.location.encode("latin-1"))],
            )
            return
        if action.kind in ("robots", "sitemap", "asset"):
            if action.kind == "robots":
                body, media = robots_txt(action.site).encode(), "text/plain; charset=utf-8"
            elif action.kind == "sitemap":
                body, media = sitemap_xml(action.site).encode(), "application/xml"
            else:
                body, media = asset_bytes(action.asset)
            extra = [(b"cache-control", b"public, max-age=3600")]
            await _send_simple(send, 200, body, media, extra)
            return
        if action.route != scope.get("path"):
            scope = dict(scope, path=action.route, raw_path=action.route.encode("latin-1"))
        if not action.render:
            await self.app(scope, receive, send)
            return
        await self._render(scope, receive, send, action)

    async def _render(self, scope, receive, send, action: Action) -> None:
        start: dict | None = None
        chunks: list[bytes] = []

        async def capture(message) -> None:
            nonlocal start
            if message["type"] == "http.response.start":
                start = message
                return
            if message["type"] != "http.response.body":
                await send(message)
                return
            chunks.append(message.get("body", b""))
            if message.get("more_body"):
                return
            body = b"".join(chunks)
            headers = list(start.get("headers") or []) if start else []
            ctype = next((v for k, v in headers if k.lower() == b"content-type"), b"")
            if start and start.get("status") == 200 and ctype.startswith(b"text/html") and body:
                try:
                    rendered = render_page(body.decode("utf-8"), action).encode("utf-8")
                except Exception as exc:  # never take a page down: serve it unrendered
                    logger.warning(
                        "site_lang: render failed page=%s lang=%s (%s)",
                        action.page.key if action.page else action.route,
                        action.lang,
                        type(exc).__name__,
                    )
                else:
                    body = rendered
                    headers = [(k, v) for k, v in headers if k.lower() != b"content-length"]
                    headers.append((b"content-length", str(len(body)).encode("latin-1")))
                    if scope.get("path") in HASHED_PATHS:
                        # #1027: the route hashed its own inline scripts;
                        # hash the RENDERED body instead
                        headers = _rehash_csp(headers, rendered.decode("utf-8"))
                    start = dict(start, headers=headers)
            await send(start)
            await send({"type": "http.response.body", "body": body})

        await self.app(scope, receive, capture)

"""Pin the external hosts every Content-Security-Policy of the app allows.

Each CSP the app sends (the per-route policies of #534: public HTML,
dashboard, movement atlas; the #950 quarantine page, the #976 quarantine
preview, the #898 OAuth consent page) is parsed directive by directive and
its external sources (hosts, wildcard hosts, bare schemes such as ``https:``)
are compared with the pinned ``ALLOWED_EXTERNAL`` below. Keywords
(``'self'``, ``'none'``, ``'unsafe-inline'``, nonces, hashes) and the local
schemes ``data:`` / ``blob:`` are not external.

The served assets (landing, dashboard, demo, consent.js, atlas) are scanned
too: every absolute ``https://`` URL a script, stylesheet, font or iframe is
loaded from must be allowed by the CSP of the route that serves the file.
Plain ``<a href>`` links, canonical/alternate links and JSON-LD are ignored.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "oncofiles"

APPROVAL_MESSAGE = (
    "a new external host is a CSP change and needs the maintainer's approval; "
    "update the allowlist in tests/test_csp_external_hosts.py only in the same "
    "PR as that approval"
)

# ── the pinned allowlist: policy → directive → external sources ──────────────
# A directive that allows no external source is simply absent.

_GOOGLE_SIGN_IN_FRAMES = frozenset(
    {
        "https://accounts.google.com",
        "https://drive.google.com",
        "https://docs.google.com",
    }
)
_GOOGLE_OAUTH_CONNECT = frozenset(
    {
        "https://accounts.google.com",
        "https://oauth2.googleapis.com",
        "https://www.googleapis.com",
    }
)

_GA_BEACON_HOSTS = frozenset(
    {
        "https://*.google-analytics.com",
        "https://*.analytics.google.com",
        "https://www.googletagmanager.com",
    }
)

ALLOWED_EXTERNAL: dict[str, dict[str, frozenset[str]]] = {
    # landing, /demo, topic, legal and every other public HTML route
    "public_html": {
        "script-src": frozenset(
            {
                "https://www.googletagmanager.com",
                "https://www.google-analytics.com",
                "https://accounts.google.com",
            }
        ),
        "style-src": frozenset({"https://accounts.google.com"}),
        # only the hosts the gtag beacon may fall back to an image for
        "img-src": _GA_BEACON_HOSTS,
        "connect-src": _GA_BEACON_HOSTS | _GOOGLE_OAUTH_CONNECT,
        "frame-src": _GOOGLE_SIGN_IN_FRAMES,
        "form-action": frozenset({"https://accounts.google.com"}),
    },
    # /dashboard* (#501/#525; no analytics host, #700)
    "dashboard": {
        "script-src": frozenset({"https://accounts.google.com"}),
        "script-src-elem": frozenset({"https://accounts.google.com"}),
        "style-src": frozenset({"https://accounts.google.com"}),
        "style-src-elem": frozenset({"https://accounts.google.com"}),
        # img-src: no external source at all ('self' data: only)
        "connect-src": _GOOGLE_OAUTH_CONNECT,
        "frame-src": _GOOGLE_SIGN_IN_FRAMES,
        "form-action": frozenset({"https://accounts.google.com"}),
    },
    # /movement-atlas and its assets (#830): same origin only
    "atlas": {},
    # /q/<token> (#950)
    "quarantine_page": {},
    # #1173 public read-only link page /s/<token>: nothing external
    "public_link_page": {},
    # /api/inbound-quarantine/preview (#976)
    "quarantine_preview": {},
    # /authorize consent page (#898)
    "oauth_consent": {},
    # every error response without a CSP of its own (unknown-path 404,
    # hidden-route 404s, 401/405/413/429, JSON errors): nothing external
    "error_response": {},
    # #1386 the play cell (demo MCP): JSON only, nothing external
    "play_cell": {},
}

# Paths and the policy the per-route CSP middleware must pick for them.
ROUTE_POLICY = {
    "/": "public_html",
    "/demo": "public_html",
    "/demo/assistant": "public_html",
    "/privacy": "public_html",
    "/sk/privacy": "public_html",
    "/terms": "public_html",
    "/oauth/callback": "public_html",
    "/pouzitie/pohybovy-atlas": "public_html",
    "/use-cases/movement-atlas": "public_html",
    "/dashboard": "dashboard",
    "/dashboard/verify": "dashboard",
    "/movement-atlas": "atlas",
    "/movement-atlas/app.js": "atlas",
}

# Every literal CSP in src/ (count of "default-src" per file). A new CSP
# anywhere must be added to `_policies()` and to ALLOWED_EXTERNAL.
DEFAULT_SRC_LITERALS = {
    "server.py": 6,  # incl. the error-response policy
    "atlas_showcase.py": 1,
    "public_links.py": 1,  # #1173 the public link page
    "play_server.py": 1,  # #1386 the play cell's fixed header
}

_LOCAL_SCHEMES = {"data:", "blob:", "mediastream:", "filesystem:"}


def _policies() -> dict[str, str]:
    from oncofiles import play_server, public_links, server
    from oncofiles.atlas_showcase import ATLAS_CSP

    consent = dict(server._CONSENT_HEADERS)[b"content-security-policy"].decode("latin-1")
    return {
        "public_html": server._PUBLIC_HTML_CSP,
        "dashboard": server._STRICT_DASHBOARD_CSP,
        "atlas": ATLAS_CSP,
        "quarantine_page": server._QUARANTINE_PAGE_CSP,
        "public_link_page": public_links.PAGE_CSP,
        "quarantine_preview": server.QUARANTINE_PREVIEW_HEADERS["Content-Security-Policy"],
        "oauth_consent": consent,
        "error_response": server._ERROR_CSP,
        "play_cell": play_server.PLAY_CSP,
    }


def parse_csp(policy: str) -> dict[str, list[str]]:
    directives: dict[str, list[str]] = {}
    for part in policy.split(";"):
        tokens = part.split()
        if not tokens:
            continue
        name = tokens[0].lower()
        assert name not in directives, f"directive {name!r} repeated in {policy!r}"
        directives[name] = tokens[1:]
    return directives


def is_external(source: str) -> bool:
    if source.startswith("'") and source.endswith("'"):
        return False  # 'self', 'none', 'unsafe-inline', 'nonce-…', 'sha256-…'
    return source.lower() not in _LOCAL_SCHEMES


def external_sources(policy: str) -> dict[str, frozenset[str]]:
    out: dict[str, frozenset[str]] = {}
    for name, values in parse_csp(policy).items():
        ext = frozenset(v for v in values if is_external(v))
        if ext:
            out[name] = ext
    return out


# ── the policies themselves ──────────────────────────────────────────────────


def test_every_policy_is_pinned() -> None:
    assert set(_policies()) == set(ALLOWED_EXTERNAL)


@pytest.mark.parametrize("name", sorted(ALLOWED_EXTERNAL))
def test_policy_external_hosts_match_the_allowlist(name: str) -> None:
    actual = external_sources(_policies()[name])
    expected = ALLOWED_EXTERNAL[name]
    for directive in sorted(set(actual) | set(expected)):
        got = actual.get(directive, frozenset())
        want = expected.get(directive, frozenset())
        assert got == want, (
            f"CSP {name!r}, directive {directive!r}: added {sorted(got - want)}, "
            f"removed {sorted(want - got)}. {APPROVAL_MESSAGE}"
        )


@pytest.mark.parametrize("path", sorted(ROUTE_POLICY))
def test_route_gets_the_pinned_policy(path: str) -> None:
    from oncofiles.server import _csp_for_path

    assert _csp_for_path(path) == _policies()[ROUTE_POLICY[path]], path


def test_no_unlisted_csp_literal_in_src() -> None:
    counts = {}
    for py in sorted(SRC.rglob("*.py")):
        n = py.read_text(encoding="utf-8").count("default-src")
        if n:
            counts[str(py.relative_to(SRC))] = n
    assert counts == DEFAULT_SRC_LITERALS, (
        f"CSP literals in src changed: {counts}. Pin every new policy in "
        f"_policies() and ALLOWED_EXTERNAL. {APPROVAL_MESSAGE}"
    )


def test_parser_on_synthetic_policy() -> None:
    policy = (
        "default-src 'self'; script-src 'self' 'nonce-abc' https://cdn.example.test; "
        "img-src 'self' data: blob: https:; connect-src https://*.example.test; "
        "upgrade-insecure-requests"
    )
    assert external_sources(policy) == {
        "script-src": frozenset({"https://cdn.example.test"}),
        "img-src": frozenset({"https:"}),
        "connect-src": frozenset({"https://*.example.test"}),
    }


# ── served assets ────────────────────────────────────────────────────────────

# asset file (relative to src/oncofiles) → the policies of the routes serving it
ASSET_POLICIES = {
    "landing.html": ("public_html",),
    # dashboard.html is the app (/dashboard) and the demo (/demo)
    "dashboard.html": ("dashboard", "public_html"),
    "dashboard.js": ("dashboard", "public_html"),
    "demo.html": ("public_html",),
    "demo.js": ("public_html",),
    "demo_head.html": ("public_html",),
    "demo_cookie_banner.html": ("public_html",),
    "consent.js": ("public_html",),
    "dashboard.css": ("dashboard", "public_html"),
    "demo.css": ("public_html",),
    # Zdravomat/SK language switch, injected into public pages (site_lang.py)
    "site_lang.js": ("public_html",),
    "site_lang.css": ("public_html",),
    # landing-v2: one stylesheet, one script and the shared-shell templates
    "site.css": ("public_html",),
    "site.js": ("public_html",),
    **{str(p.relative_to(SRC)): ("public_html",) for p in sorted((SRC / "site").rglob("*.html"))},
    "atlas/index.html": ("atlas",),
    "atlas/app.js": ("atlas",),
    "atlas/atlas.css": ("atlas",),
}

# resource kind → directives checked in order (CSP fallback chain)
_FALLBACK = {
    "script": ("script-src-elem", "script-src", "default-src"),
    "style": ("style-src-elem", "style-src", "default-src"),
    "font": ("font-src", "default-src"),
    "frame": ("frame-src", "child-src", "default-src"),
    "connect": ("connect-src", "default-src"),
}

_URL = r"""['"](https://[^'"\s]+)['"]"""
_HTML_PATTERNS = [
    ("script", re.compile(r"<script\b[^>]*\bsrc=" + _URL, re.I)),
    ("frame", re.compile(r"<iframe\b[^>]*\bsrc=" + _URL, re.I)),
]
_LINK_TAG = re.compile(r"<link\b[^>]*>", re.I)
_LINK_HREF = re.compile(r"\bhref=" + _URL, re.I)
_LINK_REL = re.compile(r"""\brel=['"]([^'"]+)['"]""", re.I)
_CSS_PATTERNS = [
    ("style", re.compile(r"@import\s+(?:url\()?\s*" + _URL, re.I)),
    ("font", re.compile(r"url\(\s*" + _URL, re.I)),
]
_JS_PATTERNS = [
    ("script", re.compile(r"\.src\s*=\s*" + _URL)),
    ("script", re.compile(r"\bimport\s*(?:[^'\"]*\bfrom\s*)?\(?\s*" + _URL)),
    ("connect", re.compile(r"\bfetch\(\s*" + _URL)),
]


def _link_kind(rel: str) -> str | None:
    rels = set(rel.lower().split())
    if "stylesheet" in rels:
        return "style"
    if "modulepreload" in rels:
        return "script"
    if "preload" in rels:
        return "font"  # the only preloads the pages use are fonts
    return None  # canonical, alternate, icon, …: no script/style/font/iframe


def asset_loads(name: str, text: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if name.endswith(".html"):
        for kind, pat in _HTML_PATTERNS:
            found += [(kind, m.group(1)) for m in pat.finditer(text)]
        for tag in _LINK_TAG.findall(text):
            href, rel = _LINK_HREF.search(tag), _LINK_REL.search(tag)
            kind = _link_kind(rel.group(1)) if rel else None
            if href and kind:
                found.append((kind, href.group(1)))
        for m in re.finditer(r"<style\b[^>]*>(.*?)</style\b[^>]*>", text, re.I | re.S):
            found += asset_loads("inline.css", m.group(1))
        inline_js = r"<script\b(?![^>]*\bsrc=)[^>]*>(.*?)</script\b[^>]*>"
        for m in re.finditer(inline_js, text, re.I | re.S):
            found += asset_loads("inline.js", m.group(1))
    elif name.endswith(".css"):
        for kind, pat in _CSS_PATTERNS:
            found += [(kind, m.group(1)) for m in pat.finditer(text)]
    elif name.endswith(".js"):
        for kind, pat in _JS_PATTERNS:
            found += [(kind, m.group(1)) for m in pat.finditer(text)]
    return found


def _origin(url: str) -> str:
    m = re.match(r"https://([^/?#:]+)", url)
    assert m, url
    return "https://" + m.group(1).lower()


def source_allows(sources: list[str], url: str) -> bool:
    origin = _origin(url)
    host = origin.removeprefix("https://")
    for src in sources:
        s = src.lower().rstrip("/")
        if s in ("https:", origin):
            return True
        if s.startswith("https://*.") and host.endswith(s.removeprefix("https://*")):
            return True
    return False


def _effective(policy: str, kind: str) -> list[str]:
    directives = parse_csp(policy)
    for name in _FALLBACK[kind]:
        if name in directives:
            return directives[name]
    return []


def test_asset_list_is_complete() -> None:
    served = {p.name for p in SRC.glob("*.html")} | {p.name for p in SRC.glob("*.js")}
    served |= {p.name for p in SRC.glob("*.css")}
    served |= {"atlas/" + p.name for p in (SRC / "atlas").glob("*.html")}
    served |= {"atlas/app.js", "atlas/atlas.css"}
    served |= {str(p.relative_to(SRC)) for p in (SRC / "site").rglob("*.html")}
    assert served == set(ASSET_POLICIES), "classify every served asset in ASSET_POLICIES"


@pytest.mark.parametrize("asset", sorted(ASSET_POLICIES))
def test_asset_external_loads_are_allowed(asset: str) -> None:
    text = (SRC / asset).read_text(encoding="utf-8")
    policies = _policies()
    for kind, url in asset_loads(asset, text):
        for name in ASSET_POLICIES[asset]:
            sources = _effective(policies[name], kind)
            assert source_allows(sources, url), (
                f"{asset} loads a {kind} from {_origin(url)}, which CSP {name!r} "
                f"does not allow. {APPROVAL_MESSAGE}"
            )


def test_known_external_loads_are_found() -> None:
    """The scanner sees the loads we know about (guards against a silent regex)."""
    dash = asset_loads("dashboard.html", (SRC / "dashboard.html").read_text(encoding="utf-8"))
    assert ("script", "https://accounts.google.com/gsi/client") in dash
    consent = asset_loads("consent.js", (SRC / "consent.js").read_text(encoding="utf-8"))
    assert any(_origin(u) == "https://www.googletagmanager.com" for _, u in consent)


def test_scanner_on_synthetic_assets() -> None:
    html = (
        '<a href="https://example.test/page">x</a>'
        '<link rel="canonical" href="https://example.test/">'
        '<link rel="stylesheet" href="https://styles.example.test/a.css">'
        '<script src="https://cdn.example.test/x.js"></script>'
        '<iframe src="https://frame.example.test/"></iframe>'
    )
    assert sorted(asset_loads("x.html", html)) == [
        ("frame", "https://frame.example.test/"),
        ("script", "https://cdn.example.test/x.js"),
        ("style", "https://styles.example.test/a.css"),
    ]
    assert not source_allows(["'self'", "https://*.other.test"], "https://cdn.example.test/x")
    assert source_allows(["https://*.example.test"], "https://cdn.example.test/x")


# ── images on the dashboard (logged in and out) ──────────────────────────────


def test_no_policy_allows_a_bare_https_scheme() -> None:
    for name, policy in _policies().items():
        for directive, values in parse_csp(policy).items():
            assert "https:" not in [v.lower() for v in values], (name, directive)


def test_dashboard_img_src_is_self_and_data_only() -> None:
    assert parse_csp(_policies()["dashboard"])["img-src"] == ["'self'", "data:"]


_IMG_ASSIGN = [
    re.compile(r"\.src\s*=\s*['\"]https?://", re.I),
    re.compile(r"setAttribute\(\s*['\"]src['\"]\s*,\s*['\"]https?://", re.I),
    re.compile(r"new\s+Image\b"),
    re.compile(r"background(?:-image)?\s*[:=][^;\n]*url\(\s*['\"]?https?://", re.I),
    re.compile(r"backgroundImage\s*=", re.I),
    re.compile(r"<img\b[^>]*\bsrc=['\"]https?://", re.I),
    re.compile(r"googleusercontent", re.I),
]


@pytest.mark.parametrize("asset", ["dashboard.js", "dashboard.html", "dashboard.css"])
def test_dashboard_sets_no_external_image(asset: str) -> None:
    """The logged-in dashboard draws only same-origin or data: images.

    Previews are data: URIs from /api/doc-thumbnails, the bug screenshot is a
    FileReader data: URL, the Drive preview is a frame (frame-src), and no
    Google profile picture is shown. A new external image needs a CSP change.
    """
    text = (SRC / asset).read_text(encoding="utf-8")
    for pat in _IMG_ASSIGN:
        assert not pat.search(text), f"{asset}: {pat.pattern}. {APPROVAL_MESSAGE}"


# ── inline styles on the dashboard ───────────────────────────────────────────

# The one inline <style> the Google Identity Services script injects for the
# sign-in button (read from Chrome's CSP console message, 2026-12-03). The
# value lives in server._GSI_INLINE_STYLE_HASH. A GIS update may change it:
# the console then names the new hash as a style-src-elem violation (button
# styling only, sign-in still works).
_SHA256_SOURCE = re.compile(r"'sha256-[A-Za-z0-9+/]{43}='")


def _gsi_hash() -> str:
    from oncofiles import server

    return server._GSI_INLINE_STYLE_HASH


def test_gsi_hash_is_one_well_formed_sha256_source() -> None:
    assert _SHA256_SOURCE.fullmatch(_gsi_hash())
    assert _gsi_hash().startswith("'sha256-88QphsXJ")  # the hash Chrome named


def test_dashboard_style_src_elem_is_pinned() -> None:
    """style-src-elem: same origin, the GIS host, and exactly one hash."""
    values = parse_csp(_policies()["dashboard"])["style-src-elem"]
    assert values == ["'self'", _gsi_hash(), "https://accounts.google.com"]


def test_no_policy_allows_unsafe_inline_in_elem_directives() -> None:
    for name, policy in _policies().items():
        for directive, values in parse_csp(policy).items():
            if directive.endswith("-elem"):
                assert "'unsafe-inline'" not in values, (name, directive)


def test_hash_sources_only_on_the_dashboard() -> None:
    for name, policy in _policies().items():
        hashes = [v for vs in parse_csp(policy).values() for v in vs if v.startswith("'sha")]
        assert hashes == ([_gsi_hash()] if name == "dashboard" else []), name


def test_dashboard_previews_accept_only_data_uris() -> None:
    js = (SRC / "dashboard.js").read_text(encoding="utf-8")
    assert js.count("src.indexOf('data:image/") >= 3

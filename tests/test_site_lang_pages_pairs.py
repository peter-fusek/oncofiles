"""site_lang.PAGES is a consistent table of English/Slovak page pairs (#1429).

Every English path and Slovak slug is unique, every old Slovak path belongs to
exactly one pair, going EN -> SK -> EN and SK -> EN -> SK through the module's
own lookups and routing returns the start, every route a pair names is served
by the app, and paths are lower-case without a trailing slash (root excepted).
"""

from __future__ import annotations

from collections import Counter

import pytest
from starlette.routing import Match

from oncofiles import config, site_lang
from oncofiles.site_lang import EN, PAGE_BY_KEY, PAGES, SK
from tests.test_redirect_location import production_http_app

SK_URL = "https://zdravomat.example.test"
EN_URL = "https://oncofiles.example.test"
SK_HOST = "zdravomat.example.test"
EN_HOST = "oncofiles.example.test"

PAIRS = [p for p in PAGES if p.en and p.sk]


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(config, "SK_SITE_URL", SK_URL)
    monkeypatch.setattr(config, "EN_SITE_URL", EN_URL)


def _all_paths(page) -> list[str]:
    return [x for x in (page.en, page.sk, page.route_sk, *page.legacy) if x]


# ── uniqueness ───────────────────────────────────────────────────────────────


def test_page_keys_are_unique():
    """No two PAGES rows share a key (PAGE_BY_KEY would silently drop one)."""
    keys = Counter(p.key for p in PAGES)
    assert [k for k, n in keys.items() if n > 1] == []
    assert len(PAGE_BY_KEY) == len(PAGES)


def test_english_paths_are_unique():
    """No two pages claim the same English path."""
    counts = Counter(p.en for p in PAGES if p.en)
    assert [path for path, n in counts.items() if n > 1] == []


def test_slovak_slugs_are_unique():
    """No two pages claim the same Slovak slug."""
    counts = Counter(p.sk for p in PAGES if p.sk)
    assert [path for path, n in counts.items() if n > 1] == []


def test_a_slovak_slug_equal_to_an_english_path_is_the_same_page():
    """A Slovak slug that is also some English path belongs to that very page
    (a shared path), never to a different page."""
    en = {p.en: p.key for p in PAGES if p.en}
    for p in PAGES:
        if p.sk in en:
            assert en[p.sk] == p.key, p.key


def test_every_old_slovak_path_maps_to_exactly_one_pair():
    """Each legacy Slovak path is listed by exactly one page, that page has a
    Slovak slug to redirect to, and the module's legacy lookup names it."""
    counts = Counter(old for p in PAGES for old in p.legacy)
    assert [old for old, n in counts.items() if n > 1] == []
    for p in PAGES:
        for old in p.legacy:
            assert p.sk, p.key
            assert site_lang._LEGACY[old] is p


def test_an_old_slovak_path_is_no_english_path_of_another_page():
    """A legacy Slovak path never doubles as a live English path elsewhere."""
    en = {p.en: p.key for p in PAGES if p.en}
    for p in PAGES:
        for old in p.legacy:
            assert en.get(old, p.key) == p.key, (p.key, old)


# ── round trips ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("page", PAIRS, ids=lambda p: p.key)
def test_lookup_round_trip_en_sk_en_and_sk_en_sk(page):
    """EN path -> its page's Slovak slug -> back to the same English path, and
    SK slug -> English path -> back to the same Slovak slug, via the module's
    own path tables and Page.path()."""
    sk = site_lang._EN_PATHS[page.en].path(SK)
    assert sk == page.sk
    assert site_lang._SK_PATHS[sk].path(EN) == page.en
    en = site_lang._SK_PATHS[page.sk].path(EN)
    assert en == page.en
    assert site_lang._EN_PATHS[en].path(SK) == page.sk


@pytest.mark.parametrize("page", PAIRS, ids=lambda p: p.key)
def test_page_url_round_trip_through_both_sites(on, page):
    """page_url gives each pair's URL on both sites, and the path of that URL
    resolves back to the same page on the same site."""
    assert site_lang.page_url(page, SK) == SK_URL + page.sk
    assert site_lang.page_url(page, EN) == EN_URL + page.en
    sk_action = site_lang.resolve("GET", SK_HOST, page.sk)
    en_action = site_lang.resolve("GET", EN_HOST, page.en)
    assert (sk_action.kind, sk_action.page) == ("serve", page)
    assert (en_action.kind, en_action.page) == ("serve", page)


@pytest.mark.parametrize("page", [p for p in PAIRS if not p.shared], ids=lambda p: p.key)
def test_routing_round_trip_sends_each_path_to_its_own_site(on, page):
    """SK slug asked on the English host -> 301 to the Slovak site, where it
    serves the same page; EN path asked on the Slovak host -> 301 to the
    English site, where it serves the same page."""
    to_sk = site_lang.resolve("GET", EN_HOST, page.sk)
    assert (to_sk.kind, to_sk.status, to_sk.location) == ("redirect", 301, SK_URL + page.sk)
    back = site_lang.resolve("GET", SK_HOST, page.sk)
    assert (back.kind, back.page) == ("serve", page)

    to_en = site_lang.resolve("GET", SK_HOST, page.en)
    assert (to_en.kind, to_en.status, to_en.location) == ("redirect", 301, EN_URL + page.en)
    back = site_lang.resolve("GET", EN_HOST, page.en)
    assert (back.kind, back.page) == ("serve", page)


@pytest.mark.parametrize(
    "old,page", [(old, p) for p in PAGES for old in p.legacy], ids=lambda v: str(v)
)
def test_old_slovak_path_on_the_english_host_redirects_to_its_slug(on, old, page):
    """A legacy Slovak path asked on the English host answers 301 to the
    Slovak slug of its one pair."""
    action = site_lang.resolve("GET", EN_HOST, old)
    assert (action.kind, action.status, action.location) == ("redirect", 301, SK_URL + page.sk)


# ── routes exist ─────────────────────────────────────────────────────────────


def test_every_route_a_pair_names_is_served_by_the_app(monkeypatch):
    """Every English path and every internal Slovak route (route_sk, else the
    slug) fully matches a GET route of the production app."""
    app = production_http_app(monkeypatch)

    def served(path: str) -> bool:
        scope = {"type": "http", "method": "GET", "path": path, "root_path": ""}
        return any(r.matches(scope)[0] is Match.FULL for r in app.routes)

    routes = {p.en for p in PAGES if p.en} | {p.route_sk or p.sk for p in PAGES if p.sk}
    missing = sorted(r for r in routes if not served(r))
    assert missing == []


# ── shape ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.key)
def test_paths_are_lowercase_absolute_without_trailing_slash(page):
    """Every path of a page (EN, SK, internal route, legacy) starts with '/',
    is lower-case, and has no trailing slash unless it is the root."""
    for path in _all_paths(page):
        assert path.startswith("/"), (page.key, path)
        assert path == path.lower(), (page.key, path)
        assert path == "/" or not path.endswith("/"), (page.key, path)

"""#1592: release notes from one source, ``src/oncofiles/releases.toml``.

Locks: the file passes every rule of ``releases.problems``; each rule refuses
what it should (synthetic entries); only ``live`` entries reach a page, a feed,
``llms.txt`` or the GitHub Release text; a live entry claims a page that
exists, names only user tools and no switch that is off in production; the
page pair ``/changelog`` (EN) + ``/novinky`` (SK) serves with the Slovak site
off and on, with anchors, hreflang, feed links and JSON-LD; the Atom and JSON
feeds are well formed and build absolute URLs from the configured origins; the
page keeps the public CSP and loads nothing from another host.
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from xml.etree import ElementTree as ET

import pytest

from oncofiles import mail_assets, releases, site_pages
from oncofiles.site_lang import EN, PAGE_BY_KEY, SK
from oncofiles.tool_surface import USER_TOOLS
from tests.test_redirect_location import production_http_app
from tests.test_site_lang import EN_URL, SK_URL, _links, get, off, on  # noqa: F401
from tests.test_synthetic_fixtures import LAB_LIKE, REAL_ERA_DATE

ATOM = "{http://www.w3.org/2005/Atom}"
TODAY = date(2027, 1, 15)  # a fixed "today" for the synthetic entries

# Switches that are off (or personal / allowlisted) in production today, per
# the infra flag list of 2026-12-21. A live entry may name none of them; a
# name leaves this list only with the infra session's confirmation.
OFF_IN_PRODUCTION = {
    "SHARING_ENABLED",
    "PUBLIC_LINKS_ENABLED",
    "BUILDER_KEYS_ENABLED",
    "GMAIL_CALENDAR_ENABLED",
    "SIGNAL_ENABLED",
    "WITHINGS_ENABLED",
    "DTC_GENETICS_ENABLED",
    "HEALTH_FACTS_ENABLED",
    "LLM_LAB_WRITE_ENABLED",
    "OAUTH_GRANT_NOTICE_ENABLED",
}
# Tools of features that are not announced.
UNANNOUNCED_TOOL_PREFIXES = (
    "health_facts",
    "genetic_",
    "outreach_",
    "care_",
    "artifact_",
    "exercise_",
)


@pytest.fixture(autouse=True)
def _no_rate_limit(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")


# ── the file itself ──────────────────────────────────────────────────────────


def test_the_file_passes_every_rule():
    assert releases.problems() == {}
    entries = releases.load()
    ids = [e.id for e in entries]
    assert len(ids) == len(set(ids))
    live = releases.published()
    assert 12 <= len(live) <= 60
    assert [e.day for e in live] == sorted((e.day for e in live), reverse=True)
    for e in live:
        assert e.status == releases.LIVE and e.claims and e.audience
        assert e.id.startswith(e.day.isoformat() + "-")
        assert releases.EARLIEST <= e.day <= date.today() + timedelta(days=1)
        for lang in (EN, SK):
            assert 0 < len(e.title[lang]) <= releases.TITLE_MAX
            assert 0 < len(e.body[lang]) <= releases.BODY_MAX
        assert e.title[EN] != e.title[SK] and e.body[EN] != e.body[SK]


def test_every_status_other_than_live_exists_in_the_enum_and_a_draft_is_kept_in_the_file():
    assert releases.STATUSES == ("live", "preview", "flag_gated", "personal_only", "draft")
    assert any(e.status != releases.LIVE for e in releases.load())


def test_live_entries_claim_pages_that_exist_and_name_only_live_things():
    anchors = releases.landing_anchors()
    for e in releases.published():
        for path in (*e.claims, *(link.path for link in e.links)):
            assert releases.path_problem(path) is None, (e.id, path)
            base, _, anchor = path.partition("#")
            if base == "/" and anchor:
                assert anchor in anchors
        assert set(e.mcp_tools) <= set(USER_TOOLS), e.id
        assert not any(t.startswith(UNANNOUNCED_TOOL_PREFIXES) for t in e.mcp_tools), e.id
        assert not set(e.flags) & OFF_IN_PRODUCTION, e.id
        assert not e.flags or e.flag_confirmed, e.id


def test_live_text_never_names_what_is_not_announced():
    for e in releases.published():
        text = " ".join((*e.title.values(), *e.body.values())).lower()
        for word in (
            "chatgpt", "withings", "signal", "whatsapp", "demo.oncofiles", "ofk_",
            "read-only link", "len na čítanie", "gmail label", "štítok", "calendar", "kalendár",
            "invite", "pozvánk", "http", "@", "diagnostic", "recommend", "odporúč",
        ):  # fmt: skip
            assert word not in text, (e.id, word)
        assert not re.search(r"\bdna\b", text), e.id


def test_the_file_holds_no_real_looking_lab_line_and_no_real_era_example_date():
    text = releases.SOURCE.read_text(encoding="utf-8")
    for n, line in enumerate(text.splitlines(), 1):
        assert not (LAB_LIKE.search(line) and REAL_ERA_DATE.search(line)), n
    # a date written inside a published text is an example: invented, 2027+
    for e in releases.load():
        for value in (*e.title.values(), *e.body.values()):
            assert not REAL_ERA_DATE.search(value), e.id
            assert not re.search(r"\b(19\d\d|20[01]\d|202[0-6])\b", value), e.id


def test_pictures_come_only_from_the_served_allowlist():
    assert "step-values" not in releases.IMAGES
    for name, (url, file) in releases.IMAGES.items():
        for lang in (EN, SK):
            served = url.format(lang=lang)
            assert served.startswith(mail_assets.ROUTE)
            assert served.removeprefix(mail_assets.ROUTE) in mail_assets.STEP_IMAGES
            assert (releases.SOURCE.parent / file.format(lang=lang)).is_file()
            width, height = releases.image_size(name, lang)
            assert width == releases.IMAGE_SLOT_PX and height > 0
    used = {e.image.name for e in releases.published() if e.image}
    assert used and used <= set(releases.IMAGES)


# ── every rule refuses what it should (synthetic entries) ────────────────────

_GOOD = """
schema = 1

[[release]]
id = "2027-01-10-example-one"
date = 2027-01-10
status = "live"
audience = ["patients"]
claims = ["/#provenance"]
title.en = "An invented title"
title.sk = "Vymyslený názov"
body.en = "An invented body of one sentence."
body.sk = "Vymyslený text jednou vetou."

[[release.links]]
path = "/demo"
label.en = "The demo"
label.sk = "Ukážka"
"""


def _codes(text: str) -> set[str]:
    return {code for errs in releases.parse(text)[1].values() for code in errs}


def test_the_synthetic_entry_is_valid():
    entries, found = releases.parse(_GOOD)
    assert found == {} and len(entries) == 1
    assert entries[0].links[0].label == {"en": "The demo", "sk": "Ukážka"}


@pytest.mark.parametrize(
    ("old", "new", "code"),
    [
        ("schema = 1", "schema = 2", "schema:unknown"),
        ('id = "2027-01-10-example-one"', 'id = "2027-01-11-example-one"', "id:date_prefix"),
        ('id = "2027-01-10-example-one"', 'id = "Example One"', "id:shape"),
        ("date = 2027-01-10", 'date = "2027-01-10"', "date:not_a_date"),
        ("date = 2027-01-10", "date = 2027-01-10T08:00:00", "date:not_a_date"),
        ('status = "live"', 'status = "shipped"', "status:unknown"),
        ('audience = ["patients"]', 'audience = ["everyone"]', "audience:invalid"),
        ('audience = ["patients"]', "audience = []", "audience:invalid"),
        ('claims = ["/#provenance"]', "claims = []", "claims:missing"),
        ('claims = ["/#provenance"]', 'claims = ["/#no-such-anchor"]',
         "claims:unknown_landing_anchor"),
        ('claims = ["/#provenance"]', 'claims = ["/no-such-page"]', "claims:unknown_page"),
        ('title.sk = "Vymyslený názov"', 'title.sk = ""', "title.sk:missing"),
        ('title.sk = "Vymyslený názov"', 'title.sk = "An invented title"',
         "title:same_in_both_languages"),
        ('title.en = "An invented title"', f'title.en = "{"x" * 91}"', "title.en:too_long"),
        ('body.en = "An invented body of one sentence."', f'body.en = "{"x " * 301}"',
         "body.en:too_long"),
        ("An invented body of one sentence.", "See https://example.test for more.",
         "body.en:markup_or_address"),
        ("An invented body of one sentence.", "Write to someone@example.test today.",
         "body.en:markup_or_address"),
        ("An invented body of one sentence.", "It works with ChatGPT now.",
         "text.en:guard_word"),
        ("Vymyslený text jednou vetou.", "Odporúčame vám to skúsiť.", "text.sk:guard_word"),
        ('path = "/demo"', 'path = "https://example.test/"', "links:not_a_site_path"),
        ('path = "/demo"', 'path = "/novinky"', "links:unknown_page"),
        ('label.sk = "Ukážka"', 'label.sk = ""', "links.label.sk:missing"),
        ('status = "live"', 'status = "live"\nflags = ["CHAT_ENABLED"]',
         "flag_confirmed:missing"),
        ('status = "live"', 'status = "live"\nflags = ["WITHINGS_ENABLED"]\n'
         'flag_confirmed = { on = 2027-01-10, by = "infra" }', "flags:personal_only"),
        ('status = "live"', 'status = "live"\nflags = ["CHAT_ENABLED"]\n'
         'flag_confirmed = { on = 2027-01-09, by = "infra" }', "flag_confirmed:invalid"),
        ('status = "live"', 'status = "live"\nmcp_tools = ["query_db"]',
         "mcp_tools:not_a_user_tool"),
        ('status = "live"', 'status = "live"\nmcp_tools = ["artifact_list"]',
         "mcp_tools:gated_tool_without_flag"),
        ('status = "live"', 'status = "live"\nimage = { name = "step-values", '
         'alt = { en = "a", sk = "b" } }', "image:not_allowed"),
        ('status = "live"', 'status = "live"\nimage = { name = "step-chat", '
         'alt = { en = "a" } }', "image.alt.sk:missing"),
        ('status = "live"', 'status = "live"\nupdated = 2027-01-09', "updated:invalid"),
        ('status = "live"', 'status = "live"\nteaser = "x"', "unknown_key:teaser"),
        ('status = "live"', 'status = "live"\nissues = [0]', "issues:invalid"),
    ],
)  # fmt: skip
def test_each_rule_refuses_its_case(old, new, code):
    assert old in _GOOD
    assert code in _codes(_GOOD.replace(old, new, 1))


def test_duplicate_ids_order_and_unreadable_files_are_refused():
    second = _GOOD.partition("schema = 1")[2]
    assert "id:duplicate" in _codes(_GOOD + second)
    later = second.replace("2027-01-10", "2027-01-12")
    assert "order:not_newest_first" in _codes(_GOOD + later)
    assert releases.parse("this is [not toml") == ((), {"file": ["toml:unreadable"]})
    assert "date:too_early" in _codes(_GOOD.replace("2027-01-10", "2026-04-22"))


def _use(monkeypatch, text: str) -> None:
    monkeypatch.setattr(releases, "_loaded", lambda: releases.parse(text))


def test_a_date_in_the_future_is_a_problem_and_is_not_published(monkeypatch):
    _use(monkeypatch, _GOOD)
    before = date(2027, 1, 9)
    assert releases.problems(before) == {"2027-01-10-example-one": ["date:in_the_future"]}
    assert releases.published(before) == ()
    assert [e.id for e in releases.published(TODAY)] == ["2027-01-10-example-one"]


def _outputs(today: date) -> dict[str, str]:
    out = {}
    for lang in (EN, SK):
        out[f"html-{lang}"] = releases.page_html(lang, today=today)
        out[f"head-{lang}"] = releases.head_html(lang, today)
        out[f"atom-{lang}"] = releases.atom(lang, today).decode("utf-8")
        out[f"json-{lang}"] = releases.json_feed(lang, today).decode("utf-8")
    out["github"] = releases.release_body(releases.EARLIEST, today=today)
    return out


def test_only_live_entries_reach_any_output(monkeypatch):
    text = _GOOD
    hidden = []
    for n, status in enumerate(s for s in releases.STATUSES if s != releases.LIVE):
        rid = f"2027-01-0{n + 1}-hidden-{status.replace('_', '-')}"
        hidden.append((rid, f"Hidden {status} title", f"Skrytý názov {status}"))
        text += (
            f'\n[[release]]\nid = "{rid}"\ndate = 2027-01-0{n + 1}\nstatus = "{status}"\n'
            f'audience = ["builders"]\ntitle.en = "Hidden {status} title"\n'
            f'title.sk = "Skrytý názov {status}"\nbody.en = "Hidden {status} body."\n'
            f'body.sk = "Skrytý text {status}."\nnote = "secret note {status}"\n'
        )
    # a broken live entry is left out as well, and takes nothing else down
    text += (
        '\n[[release]]\nid = "2027-01-01-broken-live"\ndate = 2027-01-01\nstatus = "live"\n'
        'audience = ["patients"]\ntitle.en = "Broken live title"\ntitle.sk = "Pokazený názov"\n'
        'body.en = "Broken body."\nbody.sk = "Pokazený text."\n'
    )
    _use(monkeypatch, text)
    assert [e.id for e in releases.published(TODAY)] == ["2027-01-10-example-one"]
    assert "2027-01-01-broken-live" in releases.problems(TODAY)
    for name, out in _outputs(TODAY).items():
        assert "An invented title" in out or "Vymyslený názov" in out, name
        for rid, en, sk in hidden:
            assert rid not in out and en not in out and sk not in out, (name, rid)
        assert "secret note" not in out and "Broken" not in out and "Pokazen" not in out, name
        assert "Hidden" not in out and "Skryt" not in out, name


def test_the_real_draft_is_in_no_output():
    drafts = [e for e in releases.load() if e.status != releases.LIVE]
    assert drafts
    for name, out in _outputs(date.today()).items():
        for e in drafts:
            assert e.id not in out and e.title[EN] not in out and e.title[SK] not in out, name


# ── the page body ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("lang", [EN, SK])
def test_page_has_one_article_per_entry_with_its_anchor(lang):
    body = releases.page_html(lang)
    live = releases.published()
    assert body.count("<h1>") == 1
    assert re.findall(r'<article class="rel" id="([^"]+)"', body) == [e.id for e in live]
    for e in live:
        assert f'<h3 id="t-{e.id}">' in body and f'href="#{e.id}"' in body
        assert f'<time datetime="{e.day.isoformat()}">' in body
    months = re.findall(r'<h2 class="rel-month" id="(m-[0-9-]+)">', body)
    assert months == sorted(set(months), reverse=True)
    # #1645 (U-055): no audience pill or shape per entry (the filter says it);
    # a plain line only on the entries of no use to a patient
    assert "rel-tag" not in body and "rel-shape" not in body
    only = "For developers only" if lang == EN else "Len pre vývojárov"
    assert body.count(only) == sum(e.audience == ("builders",) for e in live) > 0
    # tool names and issue numbers are for the developers' list and the JSON feed
    assert "/issues/" not in body and "rel-small" not in body
    technical = releases.page_html(lang, "builders")
    assert "/issues/" in technical and "rel-small" in technical
    assert ("What's new in Oncofiles" if lang == EN else "Novinky v Zdravomate") in (
        releases.TITLE[lang]
    )


@pytest.mark.parametrize("lang", [EN, SK])
def test_markup_is_csp_safe_and_loads_nothing_from_another_host(lang):
    body = releases.page_html(lang)
    head = releases.head_html(lang)
    assert not re.search(r"\son[a-z]+\s*=", body + head)
    assert "<script" not in body and "<style" not in body and "style=" not in body
    assert head.count("<script") == 1 and '<script type="application/ld+json">' in head
    assert "javascript:" not in (body + head).lower()
    # resources (pictures, feeds) are site-relative; plain links go to GitHub only
    for src in re.findall(r'<(?:img|script|link)\b[^>]*?(?:src|href)="([^"]+)"', body + head):
        assert src.startswith("/") and not src.startswith("//"), src
    hosts = set(re.findall(r'href="https?://([^/"]+)', body))
    assert hosts <= {"github.com"}, hosts
    for img in re.findall(r"<img\b[^>]*>", body):
        assert 'alt="' in img and "width=" in img and "height=" in img and 'loading="lazy"' in img
    data = json.loads(head.split('<script type="application/ld+json">')[1].split("</script>")[0])
    assert data["@type"] == "CollectionPage" and data["inLanguage"] == lang
    assert len(data["hasPart"]) == len(releases.published())
    assert all(p["url"].startswith("https://") and "#" in p["url"] for p in data["hasPart"])


def test_the_audience_filter_keeps_only_its_entries():
    builders = releases.published(audience="builders")
    patients = releases.published(audience="patients")
    assert builders and patients and len(builders) < len(releases.published())
    body = releases.page_html(EN, "builders")
    assert re.findall(r'<article class="rel" id="([^"]+)"', body) == [e.id for e in builders]
    assert '<a href="/changelog?for=builders" aria-current="page">' in body
    assert (
        f"Developers ({len(builders)})" in body
        and f"Everyone ({len(releases.published())})" in body
    )
    assert releases.audience_of("x") is None and releases.audience_of(None) is None
    assert releases.page_html(EN, "nonsense") == releases.page_html(EN)


def test_an_empty_list_says_so(monkeypatch):
    _use(monkeypatch, "schema = 1\n")
    assert "No updates here yet." in releases.page_html(EN)
    assert "Zatiaľ tu nie sú žiadne novinky." in releases.page_html(SK)
    feed = ET.fromstring(releases.atom(EN))
    assert feed.find(f"{ATOM}updated") is not None and not feed.findall(f"{ATOM}entry")
    assert json.loads(releases.json_feed(EN))["items"] == []


# ── feeds ────────────────────────────────────────────────────────────────────

_RFC3339 = re.compile(r"^\d+-\d\d-\d\dT\d\d:\d\d:\d\dZ$")


def _check_atom(raw: bytes, lang: str, page: str, self_url: str) -> None:
    assert raw.startswith(b"<?xml")
    feed = ET.fromstring(raw)
    assert feed.tag == f"{ATOM}feed"
    assert feed.get("{http://www.w3.org/XML/1998/namespace}lang") == lang
    for tag in ("id", "title", "updated"):
        assert feed.findtext(f"{ATOM}{tag}"), tag
    assert _RFC3339.match(feed.findtext(f"{ATOM}updated"))
    assert feed.find(f"{ATOM}author/{ATOM}name").text
    links = {el.get("rel"): el.get("href") for el in feed.findall(f"{ATOM}link")}
    assert links == {"self": self_url, "alternate": page}
    entries = feed.findall(f"{ATOM}entry")
    live = releases.published()
    assert len(entries) == len(live)
    ids = [e.findtext(f"{ATOM}id") for e in entries]
    assert len(set(ids)) == len(ids) and all(i.startswith("tag:oncofiles.com,2026:") for i in ids)
    for el, entry in zip(entries, live, strict=True):
        assert el.findtext(f"{ATOM}title") == entry.title[lang]
        assert _RFC3339.match(el.findtext(f"{ATOM}updated"))
        assert _RFC3339.match(el.findtext(f"{ATOM}published"))
        assert el.find(f"{ATOM}link").get("href") == f"{page}#{entry.id}"
        content = el.find(f"{ATOM}content")
        assert content.get("type") == "text" and content.text.startswith(entry.body[lang])
        assert {c.get("term") for c in el.findall(f"{ATOM}category")} == set(entry.audience)
    assert feed.findtext(f"{ATOM}updated") == max(e.findtext(f"{ATOM}updated") for e in entries)


def _check_json(raw: bytes, lang: str, page: str, self_url: str, origin: str) -> None:
    doc = json.loads(raw)
    assert doc["version"] == "https://jsonfeed.org/version/1.1"
    assert doc["title"] and doc["language"] == lang
    assert doc["home_page_url"] == page and doc["feed_url"] == self_url
    assert all(key.startswith("_") or key in {
        "version", "title", "description", "home_page_url", "feed_url", "language",
        "authors", "items",
    } for key in doc)  # fmt: skip
    live = releases.published()
    assert len(doc["items"]) == len(live)
    ids = [item["id"] for item in doc["items"]]
    assert len(set(ids)) == len(ids)
    for item, entry in zip(doc["items"], live, strict=True):
        assert item["id"] == releases.entry_tag(entry, lang)
        assert item["url"] == f"{page}#{entry.id}"
        assert item["title"] == entry.title[lang] and item["content_text"] == entry.body[lang]
        assert _RFC3339.match(item["date_published"]) and _RFC3339.match(item["date_modified"])
        ext = item["_oncofiles"]
        assert ext["audience"] == list(entry.audience)
        assert ext["mcp_tools"] == list(entry.mcp_tools)
        other = ext["other_language"]
        assert other["language"] != lang and other["title"] == entry.title[other["language"]]
        assert other["url"].startswith("https://") and other["url"].endswith("#" + entry.id)
        for link in ext["links"]:
            assert link["url"].startswith("https://") and link["title"]
        if "image" in item:
            assert item["image"].startswith(origin + "/mail-assets/")
    text = raw.decode("utf-8")
    assert "flag" not in text.lower() and "note" not in json.dumps(list(doc))


def test_feeds_are_well_formed_while_the_slovak_site_is_off(off):  # noqa: F811
    _check_atom(releases.atom(EN), EN, f"{EN_URL}/changelog", f"{EN_URL}/changelog.atom")
    _check_atom(releases.atom(SK), SK, f"{EN_URL}/novinky", f"{EN_URL}/novinky.atom")
    _check_json(
        releases.json_feed(EN), EN, f"{EN_URL}/changelog", f"{EN_URL}/changelog.json", EN_URL
    )
    _check_json(releases.json_feed(SK), SK, f"{EN_URL}/novinky", f"{EN_URL}/novinky.json", EN_URL)


def test_feeds_use_the_configured_origin_of_each_site(on):  # noqa: F811
    _check_atom(releases.atom(EN), EN, f"{EN_URL}/changelog", f"{EN_URL}/changelog.atom")
    _check_atom(releases.atom(SK), SK, f"{SK_URL}/novinky", f"{SK_URL}/novinky.atom")
    _check_json(releases.json_feed(SK), SK, f"{SK_URL}/novinky", f"{SK_URL}/novinky.json", SK_URL)
    doc = json.loads(releases.json_feed(SK))
    assert doc["_oncofiles"]["other_language_feed"] == f"{EN_URL}/changelog.json"
    assert doc["_oncofiles"]["docs"] == f"{SK_URL}/dokumentacia/pre-tvorcov"
    urls = [link["url"] for item in doc["items"] for link in item["_oncofiles"]["links"]]
    assert f"{SK_URL}/ochrana-sukromia" in urls and f"{SK_URL}/navody/ezk" in urls
    assert not any(u.startswith(EN_URL + "/sk/") for u in urls)
    # a link of the Slovak page is a Slovak page of the same site
    body = releases.page_html(SK)
    assert 'href="/ochrana-sukromia"' in body and 'href="/navody/ezk"' in body
    assert 'href="/guides/ezk"' in releases.page_html(EN)


def test_release_text_for_github_and_the_command_line(capsys):
    live = releases.published()
    newest = live[0].day
    text = releases.release_body(newest, newest)
    assert f"### {live[0].title[EN]}" in text and "/changelog#" + live[0].id in text
    assert "Every change: " in text
    assert "No published entry" in releases.release_body(date(2027, 6, 1), date(2027, 6, 2))
    assert releases.main(["--check"]) == 0
    assert f"{len(live)} published, 0 with problems" in capsys.readouterr().out
    assert releases.main(["--since", newest.isoformat()]) == 0
    assert live[0].title[EN] in capsys.readouterr().out


# ── routes ───────────────────────────────────────────────────────────────────


def test_page_pair_and_feeds_are_in_the_table():
    page = PAGE_BY_KEY["changelog"]
    assert (page.en, page.sk) == (releases.EN_PATH, releases.SK_PATH) == ("/changelog", "/novinky")
    assert page.render and page.priority
    atom, feed = PAGE_BY_KEY["changelog_atom"], PAGE_BY_KEY["changelog_json"]
    assert (atom.en, atom.sk) == ("/changelog.atom", "/novinky.atom") and not atom.render
    assert (feed.en, feed.sk) == ("/changelog.json", "/novinky.json") and not feed.render
    assert not atom.priority and not feed.priority  # feeds are no sitemap pages


def _feeds(page: str) -> dict[str, str]:
    """The page's own feed links (the shell also links /llms.txt)."""
    links = [a for a in _links(page, "alternate") if "type" in a]
    return {a["type"]: a["href"] for a in links if a["type"] != "text/plain"}


def _body(lang: str, audience: str | None = None) -> str:
    """The page body below its title band (the shell moves the h1 and intro)."""
    return site_pages.split_h1(releases.page_html(lang, audience))[2]


async def test_routes_serve_while_the_slovak_site_is_off(monkeypatch, off):  # noqa: F811
    app = production_http_app(monkeypatch)
    en = await get(app, "oncofiles.com", "/changelog")
    sk = await get(app, "oncofiles.com", "/novinky")
    assert en.status_code == sk.status_code == 200
    assert '<html lang="en"' in en.text and '<html lang="sk"' in sk.text
    assert en.headers["content-type"].startswith("text/html")
    assert en.headers["cache-control"] == releases.CACHE_CONTROL
    assert 'hreflang="sk" href="https://oncofiles.com/novinky"' in en.text
    assert 'hreflang="en" href="https://oncofiles.com/changelog"' in sk.text
    assert '<link rel="canonical" href="https://oncofiles.com/changelog">' in en.text
    for html, atom_href, json_href in (
        (en.text, "/changelog.atom", "/changelog.json"),
        (sk.text, "/novinky.atom", "/novinky.json"),
    ):
        feeds = {
            a["type"]: a["href"]
            for a in _links(html, "alternate")
            if a.get("type", "text/plain") != "text/plain"
        }
        assert feeds == {"application/atom+xml": atom_href, "application/feed+json": json_href}
        assert html.count("<h1>") == 1 and "<title>" in html
    assert _body(EN) in en.text and _body(SK) in sk.text
    # same public policy as the other topic pages: nothing new is allowed
    docs = await get(app, "oncofiles.com", "/docs/builders")
    assert en.headers["content-security-policy"] == docs.headers["content-security-policy"]
    assert sk.headers["content-security-policy"] == docs.headers["content-security-policy"]
    for path, kind in (
        ("/changelog.atom", "application/atom+xml"),
        ("/novinky.atom", "application/atom+xml"),
        ("/changelog.json", "application/feed+json"),
        ("/novinky.json", "application/feed+json"),
    ):
        r = await get(app, "oncofiles.com", path)
        assert r.status_code == 200, path
        assert r.headers["content-type"] == f"{kind}; charset=utf-8"
        assert r.headers["cache-control"] == releases.CACHE_CONTROL
        assert r.headers["x-content-type-options"] == "nosniff"
        lang = SK if "novinky" in path else EN
        expected = releases.atom(lang) if path.endswith(".atom") else releases.json_feed(lang)
        assert r.content == expected
    for method in ("POST", "PUT", "DELETE"):
        assert (await get(app, "oncofiles.com", "/changelog", method)).status_code == 405
    smap = (await get(app, "oncofiles.com", "/sitemap.xml")).text
    assert "<loc>https://oncofiles.com/changelog</loc>" in smap
    assert "<loc>https://oncofiles.com/novinky</loc>" in smap


async def test_filter_parameter_only_filters(monkeypatch, off):  # noqa: F811
    app = production_http_app(monkeypatch)
    r = await get(app, "oncofiles.com", "/changelog?for=builders")
    assert r.status_code == 200
    assert _body(EN, "builders") in r.text
    assert '<link rel="canonical" href="https://oncofiles.com/changelog">' in r.text
    odd = await get(app, "oncofiles.com", "/changelog?for=%3Cscript%3E&x=y")
    assert odd.status_code == 200 and _body(EN) in odd.text
    # nothing of the query reaches the page: its one inline script is the shell's
    assert odd.text.count("<script>") == 1 and site_pages.JS_CLASS_SCRIPT in odd.text


async def test_each_host_serves_its_page_and_redirects_the_other(monkeypatch, on):  # noqa: F811
    app = production_http_app(monkeypatch)
    sk = await get(app, "zdravomat.sk", "/novinky")
    en = await get(app, "oncofiles.com", "/changelog")
    assert sk.status_code == en.status_code == 200
    for host, path, target in (
        ("oncofiles.com", "/novinky", SK_URL + "/novinky"),
        ("zdravomat.sk", "/changelog", EN_URL + "/changelog"),
        ("oncofiles.com", "/novinky.atom", SK_URL + "/novinky.atom"),
        ("zdravomat.sk", "/changelog.atom", EN_URL + "/changelog.atom"),
        ("oncofiles.com", "/novinky.json", SK_URL + "/novinky.json"),
        ("zdravomat.sk", "/changelog.json", EN_URL + "/changelog.json"),
    ):
        r = await get(app, host, path)
        assert (r.status_code, r.headers["location"]) == (301, target), (host, path)
    for html in (sk.text, en.text):
        alts = {a["hreflang"]: a["href"] for a in _links(html, "alternate") if "hreflang" in a}
        assert alts == {
            "sk": SK_URL + "/novinky",
            "en": EN_URL + "/changelog",
            "x-default": EN_URL + "/changelog",
        }
    assert _links(sk.text, "canonical") == [{"rel": "canonical", "href": SK_URL + "/novinky"}]
    assert 'data-en="oncofiles">zdravomat</span>' in sk.text
    feeds = {
        a["type"]: a["href"]
        for a in _links(sk.text, "alternate")
        if a.get("type", "text/plain") != "text/plain"
    }
    assert feeds == {
        "application/atom+xml": "/novinky.atom",
        "application/feed+json": "/novinky.json",
    }
    # the JSON-LD block survives the per-site rendering and names the Slovak site
    block = sk.text.split('<script type="application/ld+json">')[1].split("</script>")[0]
    data = json.loads(block)
    assert data["url"] == SK_URL + "/novinky" and data["about"]["name"] == "Zdravomat"
    assert all(p["url"].startswith(SK_URL + "/novinky#") for p in data["hasPart"])
    # the feeds are served on their own host with that host's addresses
    atom = await get(app, "zdravomat.sk", "/novinky.atom")
    assert atom.status_code == 200 and atom.content == releases.atom(SK)
    assert f"{SK_URL}/novinky#".encode() in atom.content
    feed = await get(app, "zdravomat.sk", "/novinky.json")
    assert (
        feed.status_code == 200 and json.loads(feed.content)["feed_url"] == SK_URL + "/novinky.json"
    )
    smap_sk = (await get(app, "zdravomat.sk", "/sitemap.xml")).text
    smap_en = (await get(app, "oncofiles.com", "/sitemap.xml")).text
    assert f"<loc>{SK_URL}/novinky</loc>" in smap_sk and f"<loc>{EN_URL}/changelog</loc>" in smap_en
    assert ".atom" not in smap_sk + smap_en and "changelog.json" not in smap_en


async def test_llms_files_point_at_the_page_and_the_feeds(monkeypatch, off):  # noqa: F811
    app = production_http_app(monkeypatch)
    en = (await get(app, "oncofiles.com", "/llms.txt")).text
    sk = (await get(app, "oncofiles.com", "/llms-sk.txt")).text
    assert releases.llms_line(EN) in en and releases.llms_line(SK) in sk
    assert "https://oncofiles.com/changelog.atom" in en and "/changelog.json" in en
    assert "/novinky" in sk and "/novinky.json" in sk

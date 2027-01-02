"""#1392: the builder docs page pair /docs/builders (EN) + /dokumentacia/pre-tvorcov (SK).

Locks: both routes serve with the Slovak site off and on (each on its own
host, the other host redirects), the hreflang pair, the Markdown copies, the
dated header, only what is live (no price, no keys for apps), the HUMAN_ONLY
list and the tool count rendered from the code, CSP-safe markup, listed in
llms.txt and llms-sk.txt, not in the landing navigation.

#1588: the anonymous demo MCP server (#1411, live) is described near the top
of both pages, in both llms files and in the README. Its address is text (never
a link or a loaded resource, so no CSP names it), the JSON value shown is what
the demo seed returns, and every tool the copy names as answering is one the
demo answers. The copy states no tool count, shows no error body and names no
link field of the demo, so it stays true while the demo changes (its error
envelope, its tool list and its links are being brought in line with production).
"""

from __future__ import annotations

import html as html_lib
import json
import re
from pathlib import Path

import pytest

from oncofiles import builders_docs, cells
from oncofiles import connect_guide as cg
from oncofiles.human_only import live_actions
from oncofiles.mcp_reference import user_tool_count
from oncofiles.site_lang import EN, PAGE_BY_KEY, SK
from oncofiles.tool_surface import USER_TOOLS
from tests.test_1393_demo_seed import ctx, seeded  # noqa: F401
from tests.test_redirect_location import production_http_app
from tests.test_site_lang import EN_URL, SK_URL, _links, get, off, on  # noqa: F401

SRC = Path(builders_docs.__file__).parent
ROOT = SRC.parent.parent
DEMO_HOST = "demo.oncofiles.com"
CODE_BLOCKS = [builders_docs.DEMO_CURL, builders_docs.DEMO_VALUE_JSON]


def _demo_section(lang: str) -> str:
    """The "try without sign-in" section of the page Markdown."""
    md = builders_docs.markdown(lang)
    head = "## Vyskúšajte bez prihlásenia\n" if lang == SK else "## Try it without signing in\n"
    nxt = "## Adresa MCP servera\n" if lang == SK else "## The MCP address\n"
    assert md.count(head) == 1 and md.count(nxt) == 1
    # near the top: right after the agent step (landing-v2), before the reference sections
    human = (
        "## Jediný krok, ktorý musí urobiť človek\n"
        if lang == SK
        else "## The one step only a person can do\n"
    )
    assert md.index("\n## ") + 1 == md.index(human) < md.index(head) < md.index(nxt)
    assert md[md.index(human) + len(human) : md.index(head)].count("\n## ") == 0
    return md[md.index(head) : md.index(nxt)]


@pytest.fixture(autouse=True)
def _no_rate_limit(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")


def test_page_pair_is_in_the_table():
    page = PAGE_BY_KEY["builders_docs"]
    assert (page.en, page.sk) == (builders_docs.EN_PATH, builders_docs.SK_PATH)
    assert (page.en, page.sk) == ("/docs/builders", "/dokumentacia/pre-tvorcov")
    assert page.render and page.priority


async def test_both_routes_serve_while_the_feature_is_off(monkeypatch, off):  # noqa: F811
    app = production_http_app(monkeypatch)
    sk = await get(app, "oncofiles.com", "/dokumentacia/pre-tvorcov")
    en = await get(app, "oncofiles.com", "/docs/builders")
    assert sk.status_code == en.status_code == 200
    assert '<html lang="sk"' in sk.text and '<html lang="en"' in en.text
    assert 'hreflang="en" href="https://oncofiles.com/docs/builders"' in sk.text
    assert 'hreflang="sk" href="https://oncofiles.com/dokumentacia/pre-tvorcov"' in en.text
    smap = (await get(app, "oncofiles.com", "/sitemap.xml")).text
    assert "<loc>https://oncofiles.com/docs/builders</loc>" in smap
    assert "<loc>https://oncofiles.com/dokumentacia/pre-tvorcov</loc>" in smap


async def test_markdown_copies_are_served(monkeypatch, off):  # noqa: F811
    app = production_http_app(monkeypatch)
    for lang, path in builders_docs.MD_ROUTES.items():
        r = await get(app, "oncofiles.com", path)
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/markdown")
        assert r.text == builders_docs.markdown(lang)


async def test_each_host_serves_its_page_and_redirects_the_other(monkeypatch, on):  # noqa: F811
    app = production_http_app(monkeypatch)
    sk = await get(app, "zdravomat.sk", "/dokumentacia/pre-tvorcov")
    en = await get(app, "oncofiles.com", "/docs/builders")
    assert sk.status_code == en.status_code == 200
    r = await get(app, "oncofiles.com", "/dokumentacia/pre-tvorcov")
    assert (r.status_code, r.headers["location"]) == (301, SK_URL + "/dokumentacia/pre-tvorcov")
    r = await get(app, "zdravomat.sk", "/docs/builders")
    assert (r.status_code, r.headers["location"]) == (301, EN_URL + "/docs/builders")
    for html in (sk.text, en.text):
        alts = {a["hreflang"]: a["href"] for a in _links(html, "alternate") if "hreflang" in a}
        assert alts == {
            "sk": SK_URL + "/dokumentacia/pre-tvorcov",
            "en": EN_URL + "/docs/builders",
            "x-default": EN_URL + "/docs/builders",
        }
    assert 'data-en="oncofiles">zdravomat</span>' in sk.text
    # the Markdown copy is served unchanged on the Slovak host too
    md = await get(app, "zdravomat.sk", builders_docs.MD_ROUTES["sk"])
    assert md.status_code == 200 and md.text == builders_docs.markdown(SK)


@pytest.mark.parametrize("lang", [SK, EN])
def test_page_is_dated_and_describes_only_what_is_live(lang):
    md = builders_docs.markdown(lang)
    stamp = "Aktualizované" if lang == SK else "Updated"
    assert f"{stamp} {builders_docs.UPDATED}" in md
    assert builders_docs.UPDATED == "2027-01-02"
    assert builders_docs.GLAMA_URL in md  # the directory listing's backlink
    # #1256: the Claude connector directory listing, worded as a community
    # connector (never "verified" / "official"); the URL is never fetched here.
    from oncofiles.connect_guide import CLAUDE_DIRECTORY_URL

    assert CLAUDE_DIRECTORY_URL in md
    assert ("komunitný konektor" if lang == SK else "community connector") in md
    low = md.lower()
    # the credential without sign-in is the app key; the old token is retired
    assert ("kľúč aplikácie" if lang == SK else "an app key") in low and "onco_" not in low
    for word in ("€", "eur ", "price", "cena", "api key", "api kľúč",
                 "ofk_", "pricing", "subscription", "predplatné"):  # fmt: skip
        assert word not in low, word
    # the two MCP addresses, sign-in options and the read contract
    for part in (
        "https://oncofiles.com/mcp",
        "https://zdravomat.sk/mcp",
        "oauth",
        "claude mcp add --transport http",
        "authorization: bearer",
        "`id`",
        "version_id",
        "source_ref",
        "drive_url",
        "dashboard_url",
        "dashboard_feed",
        "next_cursor",
        "tools/list",
    ):
        assert part in low, part
    if lang == SK:
        assert "kedy zdravomat nie je správna voľba" in low
        assert "nie je zdravotnícka pomôcka" in low
        assert "záznamami iných ľudí" in low
    else:
        assert "when oncofiles is not the right choice" in low
        assert "not a medical device" in low
        assert "other people's records" in low


@pytest.mark.parametrize("lang", [SK, EN])
def test_demo_section_names_the_live_demo(lang):
    """#1588: the zero-click way to try: address, what it is, a curl example,
    what a write answers, the Claude Code command, the next step to real data."""
    section = _demo_section(lang)
    low = section.lower()
    assert cg.DEMO_MCP_URL == "https://demo.oncofiles.com/mcp"
    assert f"`{cg.DEMO_MCP_URL}`" in section
    assert f"`{cg.DEMO_CLAUDE_CODE_CMD}`" in section
    assert cg.DEMO_CLAUDE_CODE_CMD == (
        "claude mcp add --transport http oncofiles-demo https://demo.oncofiles.com/mcp"
    )
    for header in cg.MCP_HEADERS:
        assert f"-H '{header}'" in section
    for method in ('"method":"initialize"', '"method":"tools/list"', '"method":"tools/call"'):
        assert method in section
    assert f"(`{cg.DEMO_READ_ONLY_CODE}`)" in section and "429" in section and "406" in section
    # true before and after the demo is brought in line with production: no tool
    # count, no error body, no link field of the demo, no "every other tool"
    assert not re.search(r"\b\d+\s+(tools|nástroj)", low)
    assert '"error"' not in section and "tool_not_available" not in low
    for word in (
        "drive_url",
        "dashboard_url",
        "whoami",
        "list_patients",
        "every other",
        "každý iný",
    ):
        assert word not in low, word
    assert f" {builders_docs.DEMO_TESTED})" in section
    # the next step to real data: both production addresses, sign-in, consent
    assert f"`{cg.MCP_URL}`" in section and f"`{cg.SK_MCP_URL}`" in section
    for name in builders_docs.DEMO_READ_TOOLS:
        assert f"`{name}`" in section
    said = {
        SK: (
            "vymyslená pacientka",
            "vymyslené",
            "len na čítanie",
            "nič neukladá",
            "netreba sa prihlásiť",
            "prihláste sa cez google",
            "stránke so súhlasom",
        ),
        EN: (
            "invented patient",
            "made up",
            "read-only",
            "stores nothing",
            "no sign-in",
            "sign in with google",
            "consent page",
        ),
    }
    for part in said[lang]:
        assert part in low, part
    # off in production, so never offered here: keys for apps, read-only sharing
    # and links, saving health facts from a chat
    for word in ("key", "kľúč", "ofk_", "share", "sharing", "zdieľa", "public link",
                 "health_facts", "health facts", "zdravotné fakty"):  # fmt: skip
        assert word not in low, word
    # the three code blocks, fenced, in order
    fenced = re.findall(r"^```[a-z]*\n(.*?)\n```$", section, flags=re.S | re.M)
    assert fenced == CODE_BLOCKS


def test_demo_copy_names_only_tools_the_demo_answers():
    named = set(builders_docs.DEMO_READ_TOOLS) | set(cg.DEMO_EXAMPLE_TOOLS)
    assert named <= cells.PLAY_READ_TOOLS, named - cells.PLAY_READ_TOOLS
    assert set(cg.DEMO_EXAMPLE_TOOLS) <= set(builders_docs.DEMO_READ_TOOLS)
    assert named <= set(USER_TOOLS)
    assert '"name":"fact_series"' in builders_docs.DEMO_CURL
    # the script names the one demo address and sends both transport headers
    assert builders_docs.DEMO_CURL.startswith(f"URL={cg.DEMO_MCP_URL}\n")
    assert builders_docs.DEMO_CURL.count("https://") == 1
    for header in cg.MCP_HEADERS:
        assert f"-H '{header}'" in builders_docs.DEMO_CURL


def test_read_only_error_name_is_the_demo_one():
    """The copy names the refusal only by its stable name; the body it comes in
    is not shown (it moves into the documented error envelope)."""
    from oncofiles import mcp_errors, play_server

    assert play_server.DEMO_READ_ONLY == cg.DEMO_READ_ONLY_CODE == "demo_read_only"
    assert cg.DEMO_READ_ONLY_CODE in mcp_errors.REASONS


def _is_part_of(example, actual) -> bool:
    if isinstance(example, dict):
        return isinstance(actual, dict) and all(
            k in actual and _is_part_of(v, actual[k]) for k, v in example.items()
        )
    return example == actual


async def test_demo_value_example_is_what_the_seed_returns(ctx):  # noqa: F811
    """The JSON value in the docs is the first HGB value of the demo patient
    (the play DB is built by ``demo_seed`` at every start, #1411)."""
    from oncofiles.tools import clinical_facts as cf

    request = json.loads(builders_docs.DEMO_CURL.splitlines()[-1].split("'")[1])
    assert request["params"] == {"name": "fact_series", "arguments": {"codes": ["HGB"]}}
    out = json.loads(await cf.fact_series(ctx, **request["params"]["arguments"]))
    example = json.loads(builders_docs.DEMO_VALUE_JSON)
    first = out["series"]["HGB"]["values"][0]
    assert _is_part_of(example, first), first
    assert example["at"].startswith("2027-")
    # no link field: where the demo's links lead may change
    assert set(example["source_ref"]) == {"document_id", "page", "date_kind"}


@pytest.mark.parametrize("lang", [SK, EN])
def test_generated_parts_follow_the_code(lang):
    from oncofiles.patient_middleware import _TOOL_RATE_LIMIT
    from oncofiles.tools.clinical_facts import FEED_DEFAULT_LIMIT, FEED_MAX_LIMIT

    md = builders_docs.markdown(lang)
    # #1591: the count a caller sees before sign-in
    assert f" {user_tool_count()} " in md and f" {len(USER_TOOLS)} " not in md
    for action in live_actions():
        assert f"| {getattr(action, lang)} |" in md
    assert "cell" not in md.lower().replace("excel", "")
    for n in (_TOOL_RATE_LIMIT, FEED_DEFAULT_LIMIT, FEED_MAX_LIMIT):
        assert str(n) in md
    assert "docs/mcp-reference.md" in md


@pytest.mark.parametrize("lang", [SK, EN])
def test_markup_is_csp_safe_and_escaped(lang):
    body = builders_docs.page_html(lang)
    assert not re.search(r"\son[a-z]+\s*=", body)
    assert "<script" not in body and "<style" not in body
    key = "kľúč" if lang == SK else "key"
    assert f"<{key}>" not in body and f"&lt;{key}&gt;" in body
    assert body.count("<h1>") == 1 and "<table>" in body
    assert '<p class="updated">' in body
    hosts = set(re.findall(r'href="https?://([^/"]+)', body))
    # plain links only (no resource is loaded, so no CSP change); glama.ai = the
    # connector directory listing the awesome-remote-mcp-servers list requires;
    # claude.ai = the Claude connector directory listing (community connector, #1256)
    assert hosts <= {"github.com", "oncofiles.com", "glama.ai", "claude.ai"}, hosts
    # #1588: the demo MCP address is text (an endpoint, not a page to open):
    # never a link, an image or any other loaded resource
    assert f"<code>{cg.DEMO_MCP_URL}</code>" in body
    for attr in re.findall(r'(?:href|src|action)="([^"]*)"', body):
        assert DEMO_HOST not in attr, attr
    blocks = re.findall(r"<pre><code>(.*?)</code></pre>", body, flags=re.S)
    assert [html_lib.unescape(b) for b in blocks] == CODE_BLOCKS
    assert "&lt;" not in "".join(blocks) and "<" not in "".join(blocks)


async def test_served_pages_keep_the_code_blocks_and_no_csp_names_the_demo(monkeypatch, on):  # noqa: F811
    app = production_http_app(monkeypatch)
    for host, path in (
        ("zdravomat.sk", builders_docs.SK_PATH),
        ("oncofiles.com", builders_docs.EN_PATH),
    ):
        r = await get(app, host, path)
        assert r.status_code == 200
        blocks = re.findall(r"<pre><code>(.*?)</code></pre>", r.text, flags=re.S)
        assert [html_lib.unescape(b) for b in blocks] == CODE_BLOCKS
        assert DEMO_HOST not in r.headers["content-security-policy"]
        for attr in re.findall(r'(?:href|src|action)="([^"]*)"', r.text):
            assert DEMO_HOST not in attr, attr


def test_converter_escapes_and_renders_the_subset():
    html = builders_docs.to_html(
        "# T <x>\n\n- a `<b>` **c**\n- [d](https://example.test/?q=1&r=2)\n\n"
        "| h | i |\n| --- | --- |\n| 1 | 2 |\n\nplain & text"
    )
    assert "<h1>T &lt;x&gt;</h1>" in html
    assert "<li>a <code>&lt;b&gt;</code> <strong>c</strong></li>" in html
    assert '<a href="https://example.test/?q=1&amp;r=2">d</a>' in html
    assert "<th>h</th>" in html and "<td>2</td>" in html
    assert "<p>plain &amp; text</p>" in html


def test_converter_renders_fenced_code_blocks():
    code = "x() { echo \"$1\" <a> & 'b'; }\n\n- not a list\n# not a heading"
    html = builders_docs.to_html(f"intro\n\n```bash\n{code}\n```\n\nafter `c`\n\n```\nlast\n```")
    assert html == (
        "<p>intro</p>\n"
        f"<pre><code>{html_lib.escape(code, quote=False)}</code></pre>\n"
        "<p>after <code>c</code></p>\n"
        "<pre><code>last</code></pre>\n"
    )
    assert "&lt;a&gt; &amp; 'b'" in html and "<li>" not in html and "<h1>" not in html
    # a page without a fence renders as before
    assert builders_docs.to_html("# T\n\ntext") == "<h1>T</h1>\n<p>text</p>\n"


async def test_llms_txt_lists_the_page_and_counts_user_tools(monkeypatch, off):  # noqa: F811
    app = production_http_app(monkeypatch)
    en = (await get(app, "oncofiles.com", "/llms.txt")).text
    sk = (await get(app, "oncofiles.com", "/llms-sk.txt")).text
    assert "https://oncofiles.com/docs/builders" in en
    assert "https://oncofiles.com/docs/builders.md" in en
    assert "https://zdravomat.sk/dokumentacia/pre-tvorcov" in sk
    assert "docs/mcp-reference.md" in en and "docs/mcp-reference.md" in sk
    assert f"It provides {user_tool_count()} tools" in en
    assert f"poskytuje {user_tool_count()}\n" in sk


async def test_llms_files_name_the_demo_mcp_for_agents(monkeypatch, off):  # noqa: F811
    """#1588: an agent reading llms.txt finds the zero-click demo and learns how
    the production address differs (tools/list public, the rest needs sign-in)."""
    app = production_http_app(monkeypatch)
    en = (await get(app, "oncofiles.com", "/llms.txt")).text
    sk = (await get(app, "oncofiles.com", "/llms-sk.txt")).text
    assert "\n## Try without sign-in (for agents)\n" in en
    assert "\n## Vyskúšanie bez prihlásenia (pre agentov)\n" in sk
    for lang, text in ((EN, en), (SK, sk)):
        for line in cg.demo_llms_lines(lang):
            assert line + "\n" in text, line
        block = "\n".join(cg.demo_llms_lines(lang))
        assert cg.DEMO_MCP_URL in block and cg.DEMO_CLAUDE_CODE_CMD in block
        assert cg.MCP_URL in block and cg.SK_MCP_URL in block
        assert f"({cg.DEMO_READ_ONLY_CODE})" in block and "2027" in block
        assert not re.search(r"\b\d+\s+(tools|nástroj)", block.lower())
        assert "every other" not in block.lower() and "každý iný" not in block.lower()
        for header in cg.MCP_HEADERS:
            assert header in block
        for name in cg.DEMO_EXAMPLE_TOOLS:
            assert name in block
        assert "tools/list" in block and "initialize" in block
        # the block and the Links entry; the demo before the connect guide
        assert text.count(cg.DEMO_MCP_URL) == 3
        # #1613: the Slovak file names the Slovak connector command
        connect_cmd = cg.SK_CLAUDE_CODE_CMD if lang == SK else cg.CLAUDE_CODE_CMD
        assert text.index(cg.DEMO_MCP_URL) < text.index(connect_cmd)
    assert "only tools/list answers without sign-in" in en
    assert "need sign-in" in en and "invented patient" in en
    assert "Tools that write are refused with a read-only error" in en
    assert "Nástroje, ktoré zapisujú, odmietne chybou" in sk
    assert "bez prihlásenia odpovie len tools/list" in sk
    assert "vyžadujú prihlásenie" in sk and "vymyslená pacientka" in sk
    assert "https://oncofiles.com/docs/builders.md" in "\n".join(cg.demo_llms_lines(EN))
    assert "https://zdravomat.sk/dokumentacia/pre-tvorcov.md" in "\n".join(cg.demo_llms_lines(SK))
    # llms says only what the builder docs say: every fact of the block is there
    for lang in (EN, SK):
        section = _demo_section(lang)
        facts = (cg.DEMO_MCP_URL, cg.DEMO_CLAUDE_CODE_CMD, cg.DEMO_READ_ONLY_CODE, "2027")
        for part in (*facts, *cg.MCP_HEADERS, *cg.DEMO_EXAMPLE_TOOLS, cg.MCP_URL, cg.SK_MCP_URL):
            assert part in section, part


async def test_slovak_host_llms_names_the_demo_too(monkeypatch, on):  # noqa: F811
    app = production_http_app(monkeypatch)
    sk = (await get(app, "zdravomat.sk", "/llms.txt")).text
    assert "## Vyskúšanie bez prihlásenia (pre agentov)" in sk and cg.DEMO_MCP_URL in sk


def test_readme_names_the_demo_and_links_the_example():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert cg.DEMO_MCP_URL in readme and cg.DEMO_CLAUDE_CODE_CMD in readme
    assert "refused with a read-only error" in readme and "invented patient" in readme
    assert "docs/builders.md#try-it-without-signing-in" in readme
    # the anchor the README links exists in the committed Markdown copy
    assert "\n## Try it without signing in\n" in builders_docs.MD_PATHS[EN].read_text(
        encoding="utf-8"
    )


def test_not_in_the_landing_navigation():
    """D2: no builder link on the landing. landing-v2: neither in the shared
    header, footer or closing block; the door is /ask#developers."""
    from tests import site_source

    for text in (
        (SRC / "landing.html").read_text(encoding="utf-8"),
        (SRC / "site" / "_header.html").read_text(encoding="utf-8"),
        (SRC / "site" / "_footer.html").read_text(encoding="utf-8"),
        site_source.landing(),
    ):
        assert "/docs/builders" not in text
        assert "/dokumentacia/pre-tvorcov" not in text
        assert "builders_docs" not in text
    ask = site_source.page("ask")
    assert 'data-en-href="/docs/builders"' in ask[ask.index('id="developers"') :]

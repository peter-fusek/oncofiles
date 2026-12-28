"""One client-status table drives every public surface (#1591).

``connect_guide.CLIENTS`` says which AI clients work in production. The page
templates cannot import Python, so this test compares them with the table: the
``data-verified`` flags, the "coming soon" badges and every sentence that says
"coming soon". Turning a client live in the table fails here until every page
says the same.
"""

from __future__ import annotations

import html as html_lib
import re

import pytest

from oncofiles.connect_guide import CLIENTS, SOON
from tests.test_site_truth import _llms, _rendered, on  # noqa: F401 - the shared fixture

BY_KEY = {c.key: c for c in CLIENTS}
WAITING = [c for c in CLIENTS if not c.live]
SOON_RE = re.compile("|".join(map(re.escape, SOON.values())), re.I)
# sources that also wait, and the plain Slovak phrase "what we are preparing"
NOT_CLIENTS = re.compile(r"Gmail|Calendar|Kalend|čo pripravujeme")


def _demo_assistant() -> str:
    from oncofiles import server

    return (server.Path(server.__file__).parent / "demo.html").read_text(encoding="utf-8")


def _markup(site: str) -> dict[str, str]:
    return _rendered(site) | {"demo_assistant": _demo_assistant()}


def test_the_table_names_each_client_once():
    assert len(BY_KEY) == len(CLIENTS)
    assert WAITING and any(c.live for c in CLIENTS)


@pytest.mark.parametrize("site", ["sk", "en"])
def test_flags_in_the_markup_equal_the_table(on, site):  # noqa: F811
    seen = set()
    for key, html in _markup(site).items():
        for tag in re.findall(r"<[a-z]+ [^>]*data-client(?:-ref)?=[^>]*>", html):
            client = re.search(r'data-client(?:-ref)?="([^"]+)"', tag).group(1)
            assert client in BY_KEY, (site, key, client)
            seen.add(client)
            flag = re.search(r'data-verified="([^"]+)"', tag)
            if flag:
                assert flag.group(1) == str(BY_KEY[client].live).lower(), (site, key, client)
    assert {"claude", "chatgpt", "gemini-cli"} <= seen


@pytest.mark.parametrize("site", ["sk", "en"])
def test_a_badge_belongs_only_to_a_client_that_waits(on, site):  # noqa: F811
    badges = 0
    for key, html in _markup(site).items():
        for m in re.finditer(r'<span class="soon"', html):
            before = html[max(0, m.start() - 500) : m.start()]
            nearest = max(CLIENTS, key=lambda c: before.rfind(c.name))
            assert nearest.name in before and not nearest.live, (site, key, before[-60:])
            badges += 1
    assert badges


def _soon_sentences(text: str) -> list[str]:
    """Text and attribute sentences (meta descriptions, the other language)."""
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)  # script comments
    plain = html_lib.unescape(re.sub(r"</?[a-z][a-z0-9]*|>", " ", text))
    return [s for s in re.split(r"(?<=[.!?])\s+|\n|[\"“”„]", plain) if SOON_RE.search(s)]


@pytest.mark.parametrize("site", ["sk", "en"])
async def test_every_coming_soon_sentence_names_a_client_that_waits(on, site):  # noqa: F811
    from oncofiles import builders_docs

    texts = {k: re.sub(r'<span class="soon".*?</span>', " ", v) for k, v in _rendered(site).items()}
    texts["llms"] = (await _llms())[site]
    texts["builders"] = builders_docs.markdown(site)
    found = 0
    for key, text in texts.items():
        for sentence in _soon_sentences(text):
            if NOT_CLIENTS.search(sentence):
                continue
            assert any(c.name in sentence for c in WAITING), (site, key, sentence[:160])
            found += 1
    assert found >= 3

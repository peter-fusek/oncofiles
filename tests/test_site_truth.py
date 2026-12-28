"""The split site says only what is true in production (landing-v2, spec §8.3).

A contradiction test over the rendered home page, the seven subpages and the
shared partials on both hosts, the rebuilt topic pages, the EZK guide and the
movement-atlas page, and both llms files. Legal bodies, the builder docs and
the release notes have their own locks (test_857, test_1392, test_releases).
"""

from __future__ import annotations

import re

import pytest

from tests import site_source


def _rendered(site: str) -> dict[str, str]:
    """Every page of the shared shell rendered for ``site`` (Slovak site on)."""
    from oncofiles import site_lang, site_pages
    from oncofiles.site_lang import Action, render_page

    out = {}
    for key in ("landing", *site_pages.SHELL_PAGES):
        page = site_lang.PAGE_BY_KEY[key]
        src = site_source.landing() if key == "landing" else site_source.page(key)
        out[key] = render_page(src, Action("serve", site, page=page, lang=site))
    # #1645: the pages written in one language, inside the same shell
    from oncofiles import atlas_showcase, server

    for key, build in (
        ("ezk_guide", server._ezk_guide_html),
        ("movement_atlas_use_case", atlas_showcase.use_case_page_html),
    ):
        page = site_lang.PAGE_BY_KEY[key]
        out[key] = render_page(build(site), Action("serve", site, page=page, lang=site))
    return out


@pytest.fixture
def on(monkeypatch):
    from oncofiles import config

    monkeypatch.setattr(config, "SK_SITE_URL", "https://zdravomat.sk")
    monkeypatch.setattr(config, "EN_SITE_URL", "https://oncofiles.com")


def _text(html: str) -> str:
    """Visible text plus attribute values a reader or an agent may see."""
    body = re.sub(r"<script\b[^>]*>(?!\s*\[|\s*\{).*?</script[^>]*>", " ", html, flags=re.S | re.I)
    body = re.sub(r"<style\b.*?</style[^>]*>", " ", body, flags=re.S | re.I)
    return re.sub(r"\s+", " ", body)


async def _llms() -> dict[str, str]:
    from starlette.requests import Request

    from oncofiles import server

    def req(path: str) -> Request:
        return Request({"type": "http", "method": "GET", "path": path, "headers": []})

    return {
        "en": (await server.llms_txt(req("/llms.txt"))).body.decode(),
        "sk": (await server.llms_sk_txt(req("/llms-sk.txt"))).body.decode(),
    }


_CHATGPT_OK = re.compile(
    r"pripravujeme|coming soon|ChatGPT Free|ChatGPT Settings|ChatGPT Team|ChatGPT ani Claude"
    r"|No ChatGPT or Claude|Potrebujem ChatGPT|Do I need ChatGPT|ChatGPT netreba|no ChatGPT needed"
    r"|ChatGPT nepotrebujete|need ChatGPT or Claude|ChatGPT je ochranná|ChatGPT is a trademark"
    r"|bezplatný ChatGPT|ChatGPT Free or Plus|bez ChatGPT a Claude|whether you need ChatGPT|či treba ChatGPT"  # noqa: E501
    r"|A čo ChatGPT|What about ChatGPT|Nemáte ChatGPT ani Claude|No ChatGPT or Claude, or"
    r"|ChatGPT, EZK|ChatGPT zatiaľ|ChatGPT: coming soon|ChatGPT: pripravujeme"
    r"|ChatGPT alebo iného|ChatGPT or another|trademark of OpenAI|ochranná známka OpenAI",
    re.I,
)


def _sentences(text: str) -> list[str]:
    plain = re.sub(r"<[^>]+>", " ", text)
    plain = re.sub(r"\s+", " ", plain)
    return re.split(r"(?<=[.!?“”\"])\s+|\\n|\"[,}\]]", plain)


def _chatgpt_violations(text: str) -> list[str]:
    bad = []
    for s in _sentences(text):
        if "ChatGPT" in s and not _CHATGPT_OK.search(s):
            bad.append(s.strip()[:160])
    return bad


BANNED = (
    "Gemini",
    "opäť v norme",
    "back in range",
    "v referenčnom rozsahu",
    "within the reference range",
    "horná hranica",
    "Withings",
    "-dev",
    "prepíše, čo zaznelo",
    "transcribes what was said",
    "založí skúšku",
)


@pytest.mark.parametrize("site", ["sk", "en"])
def test_rendered_pages_never_contradict_production(on, site):
    for key, html in _rendered(site).items():
        text = _text(html)
        for word in BANNED:
            assert word not in text, (site, key, word)
        assert not _chatgpt_violations(text), (site, key, _chatgpt_violations(text)[:3])


def test_slovak_pages_show_the_slovak_connector_and_no_dashboard_word(on):
    for key, html in _rendered("sk").items():
        text = _text(html)
        shown = re.sub(
            r'\sdata-en[a-z-]*="[^"]*"', " ", text
        )  # the English twins stay for the script
        assert not re.search(r"(?<!demo\.)oncofiles\.com/mcp", shown), key
        no_code = re.sub(
            r"<script\b.*?</script[^>]*>|<style\b.*?</style[^>]*>", " ", html, flags=re.S | re.I
        )
        words = re.sub(r"<[^>]+>", " ", no_code) + " ".join(
            re.findall(r'data-sk="([^"]*)"', no_code)
        )
        assert "dashboard" not in re.sub(r"\S*/dashboard\S*", "", words).lower(), key
        assert "v prehľade po prihlásení" not in text, key


def test_prehlad_never_links_the_dashboard(on):
    for key, html in _rendered("sk").items():
        for a in re.findall(r'<a [^>]*href="[^"]*/dashboard[^"]*"[^>]*>(.*?)</a>', html, re.S):
            assert "prehľad" not in a.lower(), (key, a)


async def test_llms_files_never_contradict_production():
    files = await _llms()
    for lang, text in files.items():
        for word in ("Gemini", "Withings", "-dev", "Version:", "Verzia:"):
            assert word not in text, (lang, word)
        assert not any(
            line.startswith("- ChatGPT:")
            and "coming soon" not in line
            and "pripravujeme" not in line
            for line in text.splitlines()
        )
        assert not _chatgpt_violations(text), (lang, _chatgpt_violations(text)[:3])
        assert "already holds your documents" not in text and "v ktorom už správy máte" not in text
    sk_lines = [
        ln for ln in files["sk"].splitlines() if re.search(r"(?<!demo\.)oncofiles\.com/mcp", ln)
    ]
    assert all("ten istý server po anglicky" in ln or "po anglicky" in ln for ln in sk_lines), (
        sk_lines
    )


async def test_llms_files_list_every_rendered_page_pair():
    from oncofiles import site_lang, site_pages

    files = await _llms()
    for key in site_pages.SHELL_PAGES:
        page = site_lang.PAGE_BY_KEY[key]
        assert f"https://oncofiles.com{page.en}\n" in files["en"], key
        assert f"https://zdravomat.sk{page.sk}\n" in files["sk"], key


def test_own_folder_always_names_the_no_subfolders_condition():
    for html in site_source.subpages().values():
        assert "already holds" not in html and "v ktorom už správy máte" not in html
    assert "if it has no subfolders" in site_source.landing()
    assert "ak v ňom nie sú podpriečinky" in site_source.page("start")


# ── Unslop pass (#1645) ─────────────────────────────────────────────────────


@pytest.mark.parametrize("site", ["sk", "en"])
def test_no_history_of_an_old_server_and_no_review_called_a_check_up(on, site):
    """U-077: visitors never knew an old server; U-021: "kontrola" is the
    everyday word for a check-up visit, so a review is "potvrdené podľa zdroja"."""
    for key, html in _rendered(site).items():
        text = _text(html)
        for phrase in ("new server", "novom serveri", "re-verified", "pri kontrole"):
            assert phrase not in text, (site, key, phrase)


def test_cost_answer_says_what_happens_past_500_documents():
    """U-079: the limit behaviour and the no-lock-in fact, the funding sentence kept."""
    for key in ("landing", "about", "faq"):
        src = site_source.landing() if key == "landing" else site_source.page(key)
        assert "Above 500 documents per patient, new documents are not added or read" in src
        assert "nothing already stored is deleted" in src
        assert "Peter Fusek currently funds the server and the domain personally" in src
        assert "Nad 500 dokumentov na pacienta sa nové dokumenty nepridajú ani neprečítajú" in src


def test_your_data_lists_the_chat_history():
    """U-092: the server list names what /privacy names (kept encrypted, 90 days,
    then 30 days in the trash)."""
    page = site_source.page("your_data")
    assert "your chat questions and answers, encrypted; after 90 days" in page
    assert "vaše otázky a odpovede z chatu, šifrované; po 90 dňoch" in page


def test_ezk_guide_and_faq_use_the_real_folder_name():
    """U-078: the folder people see is "00-inbox", never "Inbox"."""
    from oncofiles import ezk_guide

    for lang in ("sk", "en"):
        assert "Inbox" not in ezk_guide.BODY[lang]
    for html in site_source.subpages().values():
        for val in re.findall(r'data-(?:sk|en)="([^"]*)"', html):
            assert not re.search(r"\bInbox\b", val), val[:120]

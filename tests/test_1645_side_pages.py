"""#1645 WP10: the server-rendered side pages.

* /s/<token>: a generic flag says so (U-022), Slovak labels, local dates and
  numbers, each fact once, sorted latest values, no "alias" (U-023), rows
  stack on phones (U-074), the header (U-075), neutral og tags and one
  og-only page for link-preview fetchers, never counted (U-029);
* /q/<token>: one language (U-107); the neutral page follows only the
  browser's Accept-Language;
* the OAuth consent page in one language (U-105) and one sentence per
  /authorize refusal code (U-106).

Invented patients and addresses only (example.test); dates 2031 or later.
"""

# the ``ldb`` / ``links_on`` fixtures are imported from the #1173 tests
# ruff: noqa: F811

from __future__ import annotations

import asyncio
import json
import re
from datetime import date

import pytest

from oncofiles import public_links, server
from tests.helpers import make_doc
from tests.test_1173_public_links import (  # noqa: F401 - fixtures
    A,
    _create,
    _page_request,
    ldb,
    links_on,
)

GENERIC_META = json.dumps({"flag_source": "generic"})


async def _fact(db, **kw) -> int:
    row = {
        "patient_id": A, "record_type": "lab", "source": "manual",
        "verification": "machine", "extracted_by": "rule:test",
    }  # fmt: skip
    row.update(kw)
    cols = ", ".join(row)
    async with db.db.execute(
        f"INSERT INTO clinical_records ({cols}) VALUES ({','.join('?' * len(row))})",  # noqa: S608
        tuple(row.values()),
    ) as cur:
        rid = cur.lastrowid
    await db.db.commit()
    return rid


async def _seed(db) -> int:
    doc = await db.insert_document(
        make_doc(
            file_id="side-pages-1",
            filename="20310303_A_SynthClinic_Labs_SidePages.pdf",
            document_date=date(2031, 3, 3),
        ),
        patient_id=A,
    )
    await _fact(
        db, code="SYNTH_ZINC", param="Zinc synth", value_num=127.0, unit="g/L", flag="L",
        metadata_json=GENERIC_META, occurred_at="2031-03-03", source_document_id=doc.id,
        page_number=2,
    )  # fmt: skip
    await _fact(
        db, code="SYNTH_ALPHA", param="Alpha synth", value_num=3.8, unit="mmol/L", flag="H",
        occurred_at="2031-03-03", source_document_id=doc.id, page_number=1,
    )  # fmt: skip
    await _fact(
        db, record_type="imaging", code="IMAGING_CONCLUSION", param="Synth conclusion",
        value_text="synth stable finding", occurred_at="2031-03-04",
        source_document_id=doc.id,
    )  # fmt: skip
    return doc.id


async def _page(db, token: str, lang: str = "en", ua: str | None = None) -> str:
    request = _page_request(db, token, lang)
    if ua is not None:
        request.headers["user-agent"] = ua
    return (await server.public_link_page(request)).body.decode()


# ── /s: values and labels ────────────────────────────────────────────────


async def test_generic_flag_is_labelled_in_both_tables(ldb):
    await _seed(ldb)
    _, token = await _create(ldb)
    en = await _page(ldb, token)
    sk = await _page(ldb, token, "sk")
    assert "127 g/L (L, generic range)" in en
    assert "127 g/L (L, všeobecný rozsah)" in sk
    assert "(L)<" not in en and "127.0" not in en
    # a lab's own flag in the timeline is spelled out, plain in latest values
    assert "3.8 mmol/L (H, outside the printed range)" in en
    assert "3.8 mmol/L (H)<" in en
    assert "3,8 mmol/L (H, mimo vytlačeného rozsahu)" in sk


@pytest.mark.parametrize("lang", ["en", "sk"])
async def test_printed_label_with_the_patient_name_never_reaches_the_page(ldb, lang):
    """A fact without a vocabulary name falls back to its printed label
    (``param``); one holding the patient's name is replaced by the code in the
    latest values and in the timeline."""
    doc_id = await _seed(ldb)
    await _fact(
        ldb, code="SYNTH_NAMED", param="Linda Invented synthmarker", value_num=5.0,
        unit="g/L", flag="H", occurred_at="2031-03-05", source_document_id=doc_id,
    )  # fmt: skip
    # no code: only in the timeline (a flagged lab row), with nothing left to show as its title
    await _fact(
        ldb, param="Invented Linda uncodedmarker", value_num=6.0, unit="g/L",
        flag="H", occurred_at="2031-03-06", source_document_id=doc_id,
    )  # fmt: skip
    _, token = await _create(ldb)
    page = await _page(ldb, token, lang)
    # both rows are shown, so the name is missing because it was refused
    assert "5 g/L" in page, "coded row"
    assert "6 g/L" in page, "uncoded row"
    assert page.count("SYNTH_NAMED") == 2
    assert "synthmarker" not in page and "uncodedmarker" not in page
    # the page heading names the patient on purpose, no table row does
    rows = re.findall(r"<tr>.*?</tr>", page, re.S)
    assert rows and not any("Linda" in r for r in rows)
    # a label without the name stays as printed
    assert "Alpha synth" in page


async def test_slovak_page_has_slovak_kinds_dates_and_no_iso(ldb):
    await _seed(ldb)
    _, token = await _create(ldb)
    sk = await _page(ldb, token, "sk")
    assert "Laboratórna hodnota" in sk and "Zobrazovanie" in sk
    assert ">lab<" not in sk and ">imaging<" not in sk
    assert "3. 3. 2031" in sk and "2031-03-03" not in sk
    assert "s. 2" in sk
    en = await _page(ldb, token)
    assert "3 Mar 2031" in en and "Lab value" in en


async def test_imaging_conclusion_shows_once_and_values_sort_by_name(ldb):
    await _seed(ldb)
    _, token = await _create(ldb)
    en = await _page(ldb, token)
    assert en.count("synth stable finding") == 1
    heading = "<h2>"
    latest = en.partition(heading + "Latest values")[2].partition(heading)[0]
    assert latest.index("Alpha synth") < latest.index("Zinc synth")


async def test_documents_table_has_no_duplicate_column_and_no_alias(ldb):
    _, token = await _create(ldb)
    sk = await _page(ldb, token, "sk")
    heading = "<h2>"
    docs = sk.partition(heading + "Dokumenty")[2]
    assert "<th>Údaj</th>" not in docs
    assert "alias" not in sk.lower()


async def test_header_names_the_service_and_the_neutral_creator(ldb):
    _, token = await _create(ldb)
    en = await _page(ldb, token)
    sk = await _page(ldb, token, "sk")
    assert "The person who manages these records created this link" in en
    assert "does not replace the treating physician" in en
    assert "shown by Oncofiles." in en and "As of " in en and "Valid until" in en
    assert "nenahrádza ošetrujúceho lekára" in sk and "zobrazuje Zdravomat." in sk
    assert "Stav k " in sk and "Oncofiles" not in sk
    for page in (en, sk):
        assert "caregiver" not in page and "opatrovateľ" not in page
        assert "href=" not in page  # the service line is plain text


async def test_rows_stack_on_phones(ldb):
    await _seed(ldb)
    _, token = await _create(ldb)
    en = await _page(ldb, token)
    assert "@media (max-width:600px)" in en
    assert 'data-label="Value"' in en and 'data-label="Source"' in en
    assert '<span class="nw">' in en


def test_number_and_date_formats():
    assert public_links.fmt_number("127.0", "en") == "127"
    assert public_links.fmt_number("3.80", "sk") == "3,8"
    assert public_links.fmt_number(100, "en") == "100"
    assert public_links.fmt_number("positive", "sk") == "positive"
    assert public_links.fmt_date("2031-02-20", "sk") == "20. 2. 2031"
    assert public_links.fmt_date("2031-02-20T08:00:00", "en") == "20 Feb 2031"
    assert public_links.fmt_date("2031-02", "en") == "Feb 2031"
    assert public_links.fmt_date("2031-13-01", "en") == "2031-13-01"


# ── /s: link previews (U-029) ────────────────────────────────────────────


async def test_real_page_has_neutral_og_tags_and_no_url(ldb):
    _, token = await _create(ldb)
    en = await _page(ldb, token)
    assert 'property="og:title" content="Shared health records (read-only)"' in en
    assert "og:url" not in en and "og:image" not in en
    assert token not in en
    sk = await _page(ldb, token, "sk")
    assert 'content="Zdieľané zdravotné záznamy (len na čítanie)"' in sk


@pytest.mark.parametrize(
    "ua",
    [
        "Slackbot-LinkExpanding 1.0 (+https://api.slack.com/robots)",
        "facebookexternalhit/1.1",
        "TelegramBot (like TwitterBot)",
        "WhatsApp/2.31.1 A",
        "Mozilla/5.0 (compatible; Discordbot/2.0)",
        "LinkedInBot/1.0",
        "Mozilla/5.0 SkypeUriPreview Preview/0.5",
    ],
)
async def test_preview_fetcher_gets_one_og_page_and_no_view(ldb, ua):
    _, token = await _create(ldb)
    live = await _page(ldb, token, ua=ua)
    unknown = await _page(ldb, "A" * 43, ua=ua)
    assert live == unknown == public_links.preview_page("en")
    assert "Linda" not in live and "og:title" in live
    assert (await public_links.list_links(ldb, A))[0]["view_count"] == 0


async def test_preview_page_headers_are_the_page_headers(ldb):
    _, token = await _create(ldb)
    request = _page_request(ldb, token)
    request.headers["user-agent"] = "Slackbot 1.0"
    resp = await server.public_link_page(request)
    assert resp.status_code == 200 and resp.background is None
    for k, v in public_links.PAGE_HEADERS.items():
        assert resp.headers[k] == v


async def test_browser_still_gets_the_records_and_a_view(ldb):
    _, token = await _create(ldb)
    request = _page_request(ldb, token)
    request.headers["user-agent"] = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0) Safari/604.1"
    resp = await server.public_link_page(request)
    await resp.background()
    assert "Linda Invented" in resp.body.decode()
    assert (await public_links.list_links(ldb, A))[0]["view_count"] == 1


async def test_preview_fetcher_gets_the_same_page_with_the_feature_off(ldb, monkeypatch):
    _, token = await _create(ldb)
    monkeypatch.setenv("PUBLIC_LINKS_ENABLED", "false")
    page = await _page(ldb, token, ua="Slackbot 1.0")
    assert page == public_links.preview_page("en")
    assert await _page(ldb, token) == public_links.gone_page("en")


def test_gone_page_copy_is_neutral():
    assert "Ask the person who sent it for a new one." in public_links.gone_page("en")
    sk = public_links.gone_page("sk")
    assert "Neplatný odkaz" in sk and "Požiadajte toho, kto vám ho poslal, o nový." in sk


# ── /q: one language (U-107) ─────────────────────────────────────────────


def _q_request(lang: str):
    from unittest.mock import MagicMock

    request = MagicMock()
    request.path_params = {"token": "x" * 43}
    request.headers = {"accept-language": lang}
    request.app.state.fastmcp_server._lifespan_result = {"db": None}
    return request


@pytest.mark.parametrize(
    ("lang", "title", "brand", "other"),
    [
        ("sk-SK,sk", "Odkaz už neplatí.", "Zdravomat", "This link"),
        ("en-GB", "This link is no longer valid.", "Oncofiles", "Odkaz"),
    ],
)
def test_quarantine_neutral_page_follows_accept_language_only(lang, title, brand, other):
    resp = asyncio.run(server.quarantine_link_page(_q_request(lang)))
    page = resp.body.decode()
    assert resp.status_code == 200
    assert title in page and f"<title>{brand}</title>" in page and other not in page
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["referrer-policy"] == "no-referrer"


# ── consent page (U-105) and /authorize refusals (U-106) ─────────────────


class _Client:
    client_id = "client-side-pages"
    client_name = "Example Assistant"


def _consent(lang: str) -> str:
    return server._consent_page(
        _Client(), "https://claude.ai/api/mcp/auth_callback", "a@example.test", "q=1", "n.o",
        lang=lang,
    ).decode()  # fmt: skip


def test_consent_page_in_one_language():
    en, sk = _consent("en"), _consent("sk")
    assert '<html lang="en">' in en and "Zrušiť" not in en and "Povoliť" not in en
    assert ">Allow access</button>" in en and '<a href="/dashboard">Cancel</a>' in en
    assert '<html lang="sk">' in sk and "Pripojiť Oncofiles?" in sk
    assert "na čítanie a zápis vašich záznamov v Oncofiles" in sk
    assert ">Povoliť prístup</button>" in sk and '<a href="/dashboard">Zrušiť</a>' in sk
    assert "Ak vám tento odkaz niekto poslal, kliknite na Zrušiť." in sk
    # the form is the same in both languages (the nonce never sees the language)
    for part in ('name="q" value="q=1"', 'name="nonce" value="n.o"'):
        assert part in en and part in sk


def test_zdravomat_consent_cancel_goes_to_the_dashboard():
    sk = server._consent_page_sk(
        _Client(), "https://claude.ai/api/mcp/auth_callback", "a@example.test", "q=1", "n.o"
    ).decode()
    assert '<a href="/dashboard">Zrušiť</a>' in sk and "Oncofiles" not in sk


def test_scope_lang_reads_accept_language():
    assert server._scope_lang({"headers": [(b"accept-language", b"sk-SK,sk;q=0.9")]}) == "sk"
    assert server._scope_lang({"headers": [(b"accept-language", b"de-DE")]}) == "en"
    assert server._scope_lang({"headers": []}) == "en"


def _refusal(code: str, **kw) -> str:
    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    asyncio.run(server._send_authorize_refusal(send, code, **kw))
    return b"".join(m.get("body", b"") for m in sent).decode("utf-8")


def test_refusal_says_what_happened_per_code():
    assert _refusal("nonce_expired") == (
        "The consent page expired after 5 minutes. Start the connection again in your AI "
        "assistant. (Code: nonce_expired)"
    )
    assert _refusal("nonce_expired", lang="sk") == (
        "Stránka so súhlasom vypršala po 5 minútach. Spustite pripojenie znova vo svojom AI "
        "asistentovi. (Kód: nonce_expired)"
    )
    assert "Sign in" not in _refusal("redirect_uri_not_allowed")
    assert "na https://oncofiles.com/dashboard" in _refusal("no_session", lang="sk")
    assert "oncofiles" not in _refusal("no_session", sk=True).lower()


def test_every_english_refusal_is_ascii():
    for code in [*server._AUTHORIZE_REFUSAL_TEXT, "no_session", "anything_else"]:
        _refusal(code).encode("ascii")


@pytest.mark.parametrize("rate_limited", [True, False])
@pytest.mark.parametrize("lang", ["sk", "en"])
def test_refused_quarantine_link_uses_the_browser_language(lang, rate_limited):
    """The rate limiter's own answer for /q (too many or too large) is the
    route's neutral page in the browser's language, byte for byte."""
    from oncofiles import ratelimit

    accept = {"sk": b"sk-SK,sk;q=0.9,en;q=0.8", "en": b"en-GB,en;q=0.9"}[lang]
    scope = {"headers": [(b"accept-language", accept)]}
    body, _ = ratelimit._neutral_body(ratelimit.QLINK, scope, rate_limited)
    assert body == bytes(server._quarantine_neutral(lang).body)
    assert f'<html lang="{lang}"'.encode() in body


IOS = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148"
ANDROID = "Mozilla/5.0 (Linux; Android 15; wv) AppleWebKit/537.36 Chrome/131.0 Mobile Safari/537.36"


@pytest.mark.parametrize(
    ("ua", "fetcher"),
    [
        ("WhatsApp/2.23.20.0", True),
        ("WhatsApp/2.22.20.72 A", True),
        ("Viber/17.8.0.0", True),
        ("ViberBot/1.0", True),
        ("Pinterest/0.2 (+https://www.pinterest.com/bot.html)", True),
        ("Mozilla/5.0 (compatible; Pinterestbot/1.0; +https://www.pinterest.com/bot.html)", True),
        ("Snap URL Preview Service; bot; snapchat; https://developers.snap.com/robots", True),
        (f"{IOS} WhatsApp/2.23.20.0", False),
        (f"{ANDROID} Viber/26.1.2.0", False),
        (f"{IOS} [Pinterest/iOS]", False),
        (f"{ANDROID} [Pinterest/Android]", False),
        (f"{IOS} Snapchat/13.40.0.46 (like Safari/8620.1.16, panda)", False),
        (IOS, False),
        ("", False),
        (None, False),
    ],
)
def test_app_fetcher_is_told_from_the_apps_own_browser(ua, fetcher):
    """#1651: a reader who opens the link inside the app gets the records."""
    assert public_links.is_preview_agent(ua) is fetcher


@pytest.mark.parametrize("lang", ["en", "sk"])
async def test_printed_text_value_is_shown_as_printed(ldb, lang):
    """#1651: only ``value_num`` gets the page's number format."""
    day = "2031-03-04"
    for code, value in (("SYNTH_TA", "1.50"), ("SYNTH_TB", "007")):
        await _fact(ldb, code=code, param=code, value_text=value, flag="H", occurred_at=day)
    await _fact(ldb, code="SYNTH_TC", param="SYNTH_TC", value_num=6.0, flag="H", occurred_at=day)
    await _fact(ldb, code="SYNTH_TD", param="SYNTH_TD", value_num=2.5, flag="H", occurred_at=day)
    _, token = await _create(ldb)
    page = await _page(ldb, token, lang)
    for shown in ("1.50", "007", "6", "2,5" if lang == "sk" else "2.5"):
        # once in the latest values, once in the timeline (a flagged fact stands in both)
        assert len(re.findall(rf"<td[^>]*>{re.escape(shown)} \(H[,)]", page)) == 2, shown

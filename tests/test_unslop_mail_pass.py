"""The mail pass of the unslop audit (issue #1645, package WP5).

Links land on the reader's language and brand, mails render the same in
every client (light only, the preview line without the greeting, addresses
that break only before ``@``, no zero rows, no all-caps text headings), one
date format, no brand prefix in subjects. Copy approved by the maintainer.
Synthetic data only (invented addresses, dates in 2027 and later).
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import date

import pytest

from oncofiles import (
    connected_assistants,
    inbound_email,
    inbound_quarantine,
    inbound_welcome,
    lifecycle_mail,
    mail_kit,
    mail_text,
    sharing,
    site_lang,
    trial_funnel,
)

ADDRESS = "jana.unslop-k7m2qd@docs.oncofiles.com"


@pytest.fixture(params=["", "https://zdravomat.sk"], ids=["sk-site-off", "sk-site-on"])
def sk_site(request, monkeypatch):
    monkeypatch.setattr("oncofiles.config.SK_SITE_URL", request.param)
    return request.param


# ── one link helper (U-012) ──────────────────────────────────────────────


def test_dashboard_links_follow_the_language_and_the_slovak_site(sk_site):
    sk = site_lang.mail_dashboard_url("sk")
    if sk_site:
        assert sk == "https://zdravomat.sk/dashboard"
        assert site_lang.mail_dashboard_url("sk", "mail-pref") == (
            "https://zdravomat.sk/dashboard#mail-pref"
        )
    else:
        assert sk == "https://oncofiles.com/dashboard?lang=sk"
        assert site_lang.mail_dashboard_url("sk", "filter=attention") == (
            "https://oncofiles.com/dashboard?lang=sk#filter=attention"
        )
    assert site_lang.mail_dashboard_url("en") == "https://oncofiles.com/dashboard"
    assert site_lang.mail_dashboard_url("de") == "https://oncofiles.com/dashboard"


def test_page_links_go_to_the_subpages(sk_site):
    if sk_site:
        assert site_lang.mail_page_url("sk", "ask", "connect") == (
            "https://zdravomat.sk/pytajte-sa#connect"
        )
        assert site_lang.mail_page_url("sk", "demo") == "https://zdravomat.sk/demo"
        assert site_lang.mail_page_url("sk", "privacy") == "https://zdravomat.sk/ochrana-sukromia"
    else:
        # the Slovak routes on oncofiles.com, ?lang=sk for a shared page
        assert site_lang.mail_page_url("sk", "ask", "connect") == (
            "https://oncofiles.com/pytajte-sa#connect"
        )
        assert site_lang.mail_page_url("sk", "demo") == "https://oncofiles.com/demo?lang=sk"
        assert site_lang.mail_page_url("sk", "privacy") == "https://oncofiles.com/sk/privacy"
    assert site_lang.mail_page_url("en", "how_it_works", "provenance") == (
        "https://oncofiles.com/how-it-works#provenance"
    )


def _slovak_mails() -> dict[str, str]:
    ctx = lifecycle_mail.PREVIEW_CONTEXT
    out = {
        f"lifecycle_{k}": lifecycle_mail.render(k, "sk", ctx).text
        for k in (*lifecycle_mail.KINDS, *lifecycle_mail.NUDGE_KINDS, *lifecycle_mail.TIP_KINDS)
    }
    out["welcome_reply"] = inbound_welcome.welcome_text(2, Counter(), ADDRESS, "sk")[1]
    out["trial_ended_reply"] = inbound_welcome.trial_ended_text("sk")[1]
    out["ready"] = trial_funnel.ready_text(2, "sk")[1]
    out["end"] = trial_funnel.end_text("sk")[1]
    out["invitation"] = sharing.invitation_mail("sk", "2027-03-05")[1]
    out["assistant"] = connected_assistants.notice_text("sk", "claude", "2027-03-05")[1]
    return out


def test_slovak_mails_link_the_slovak_dashboard(sk_site):
    """Every dashboard link of a Slovak mail goes through the one helper: the
    Slovak site while it is on, else oncofiles.com with ?lang=sk; never the
    bare English dashboard."""
    for kind, text in _slovak_mails().items():
        for url in re.findall(r"https://\S+/dashboard\S*", text):
            assert url.startswith(site_lang.mail_dashboard_url("sk")), (kind, url)
        assert "https://oncofiles.com/dashboard\n" not in text, kind
        assert not re.search(r"https://oncofiles\.com/dashboard(?![?\w])", text), kind


def test_the_slovak_connector_address_is_the_brand_s_own(sk_site):
    """U-046: Slovak mails give the Zdravomat connector while its site is on."""
    mcp = lifecycle_mail.links("sk").mcp
    assert mcp == ("https://zdravomat.sk/mcp" if sk_site else "https://oncofiles.com/mcp")
    assert lifecycle_mail.links("en").mcp == "https://oncofiles.com/mcp"


# ── rendering (U-101, U-102, U-103, U-118, U-141, U-143) ─────────────────


def test_zero_count_rows_are_left_out():
    filed, none = 3, 0
    ctx = lifecycle_mail.MailContext(
        recipient="r@example.test", filed=filed, review=none, values=none
    )
    for lang in ("sk", "en"):
        mail = lifecycle_mail.render("digest", lang, ctx)
        assert not re.search(r": 0$", mail.text, re.M), lang
        assert ">0</td>" not in mail.html
    kept = ("b", 2)
    assert mail_kit._counts(("a", 0), kept) == ("counts", [kept])
    assert mail_kit._html_block(mail_kit._counts(("a", 0))) == ""


@pytest.mark.parametrize("lang", ["sk", "en"])
def test_text_headings_are_never_all_caps(lang):
    mail = lifecycle_mail.render("welcome", lang, lifecycle_mail.PREVIEW_CONTEXT)
    for line in mail.text.splitlines():
        letters = re.sub(r"[^A-Za-zÀ-ž]", "", line)
        assert not (len(letters) > 3 and letters.isupper()), line
    assert mail_kit._text_block(mail_kit._h("Ako to vyzerá")) == "Ako to vyzerá"


def test_html_declares_light_only_and_hides_the_greeting_from_the_preview():
    page = lifecycle_mail.render("attention", "en", lifecycle_mail.PREVIEW_CONTEXT).html
    assert '<meta name="color-scheme" content="light">' in page
    assert '<meta name="supported-color-schemes" content="light">' in page
    assert "light dark" not in page and "prefers-color-scheme" not in page
    hidden = re.search(r'<div style="display:none[^>]*>(.*?)</div>', page, re.S).group(1)
    assert hidden.startswith("For some documents we were not sure about a detail")
    assert hidden.endswith(mail_kit.PREHEADER_SPACER)


def test_an_address_breaks_only_before_the_at_and_is_tappable():
    html = mail_kit._html_block(mail_kit._box(ADDRESS))
    local, domain = ADDRESS.split("@")
    assert f'href="mailto:{ADDRESS}"' in html
    assert f'<span style="white-space:nowrap;">{local}</span><wbr>' in html
    assert f'<span style="white-space:nowrap;">@{domain}</span>' in html
    assert "overflow-wrap:anywhere" not in html
    assert "\u2011" not in html  # never a non-breaking hyphen (it would be copied)
    inline = mail_kit._seg_html(mail_kit.Code(ADDRESS, mailto=True))
    assert f'href="mailto:{ADDRESS}"' in inline and "<wbr>" in inline
    # a connector URL is no address: it may wrap anywhere
    assert "overflow-wrap:anywhere" in mail_kit._seg_html(mail_kit.Code("https://x.test/mcp"))


def test_three_text_sizes_in_the_body():
    page = lifecycle_mail.render("welcome", "en", lifecycle_mail.PREVIEW_CONTEXT).html
    body = page.partition('<td style="padding:28px')[2].partition("border-top")[0]
    sizes = set(re.findall(r"font-size:(\d+)px", body))
    assert sizes <= {"18", "16", "13"}, sizes


# ── one date format (U-033) ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "sk", "en"),
    [
        ("2027-01-20", "20. 1. 2027", "20 January 2027"),
        ("2027-11-05T23:59Z", "5. 11. 2027", "5 November 2027"),
        (date(2028, 2, 29), "29. 2. 2028", "29 February 2028"),
    ],
)
def test_format_day(value, sk, en):
    assert mail_text.format_day("sk", value) == sk
    assert mail_text.format_day("en", value) == en


def test_format_day_returns_unreadable_values_unchanged():
    assert mail_text.format_day("en", "soon") == "soon"
    assert mail_text.format_day("sk", "2027-13-01") == "2027-13-01"
    assert mail_text.format_day("en", None) == ""


def test_no_mail_shows_an_iso_date():
    texts = [
        sharing.invitation_mail("en", "2027-01-20")[1],
        sharing.invitation_mail("sk", "2027-01-20")[1],
        connected_assistants.notice_text("en", "claude", "2027-01-06")[1],
        connected_assistants.notice_text("sk", "claude", "2027-01-06")[1],
    ]
    for text in texts:
        assert not re.search(r"\b20\d\d-\d\d-\d\d\b", text), text


# ── subjects and copy (U-063, U-104, U-140, U-144, U-145, B5) ────────────


@pytest.mark.parametrize("lang", ["sk", "en"])
def test_no_lifecycle_subject_has_a_brand_prefix(lang):
    kinds = (*lifecycle_mail.KINDS, *lifecycle_mail.NUDGE_KINDS, *lifecycle_mail.TIP_KINDS)
    for kind in kinds:
        subject = lifecycle_mail.render(kind, lang, lifecycle_mail.PREVIEW_CONTEXT).subject
        assert not re.match(r"^(Oncofiles|Zdravomat):", subject), (kind, subject)


@pytest.mark.parametrize(
    ("n", "sk", "en"),
    [
        (1, "dokument je pripravený", "document is ready"),
        (3, "dokumenty sú pripravené", "documents are ready"),
        (7, "dokumentov je pripravených", "documents are ready"),
    ],
)
def test_count_subjects_agree_with_the_count(n, sk, en):
    ctx = lifecycle_mail.MailContext(recipient="r@example.test", filed=n, review=n)
    assert lifecycle_mail.render("first_ready", "sk", ctx).subject == f"{n} {sk}"
    assert lifecycle_mail.render("first_ready", "en", ctx).subject == f"{n} {en}"


def test_buttons_name_the_action():
    ctx = lifecycle_mail.PREVIEW_CONTEXT
    expected = {
        "welcome": ("Prihlásiť sa cez Google", "Sign in with Google"),
        "first_ready": ("Pozrieť dokumenty", "See the documents"),
        "digest": ("Pozrieť nové dokumenty", "See the new documents"),
        "attention": ("Skontrolovať dokumenty", "Check the documents"),
        "nudge_documents": ("Pridať dokumenty", "Add documents"),
    }
    for kind, (sk, en) in expected.items():
        assert f"{sk}: https://" in lifecycle_mail.render(kind, "sk", ctx).text, kind
        assert f"{en}: https://" in lifecycle_mail.render(kind, "en", ctx).text, kind


def test_attention_links_the_filtered_dashboard():
    text = lifecycle_mail.render("attention", "en", lifecycle_mail.PREVIEW_CONTEXT).text
    assert "Check the documents: https://oncofiles.com/dashboard#filter=attention" in text


def test_english_mails_continue_with_a_capital_after_the_greeting():
    texts = [
        inbound_email.receipt_text(2, Counter(), "en")[1],
        inbound_welcome.welcome_text(2, Counter(), ADDRESS, "en")[1],
        trial_funnel.ready_text(2, "en")[1],
        trial_funnel.end_text("en")[1],
        inbound_welcome.trial_ended_text("en")[1],
        sharing.invitation_mail("en", "2027-01-20")[1],
        *(
            lifecycle_mail.render(k, "en", lifecycle_mail.PREVIEW_CONTEXT).text
            for k in (*lifecycle_mail.KINDS, *lifecycle_mail.NUDGE_KINDS)
        ),
    ]
    for text in texts:
        if text.startswith("Hello,"):
            first = text.split("\n\n", 2)[1]
            assert first[:1].isupper() or first[:1].isdigit(), first


def test_example_questions_never_assume_the_reader_is_the_patient():
    for lang in ("sk", "en"):
        text = "\n".join(
            lifecycle_mail.render(k, lang, lifecycle_mail.PREVIEW_CONTEXT).text
            for k in ("first_ready", "nudge_ask", "tip_chat")
        )
        assert not re.search(r"\b(my|moje|mám|mal som)\b", text, re.I), lang


def test_slovak_mails_name_the_dashboard_by_the_brand():
    """U-040: "prehľad" is the visit brief only; Slovak mails never say
    "dashboard" either."""
    for kind, text in _slovak_mails().items():
        assert "prehľad" not in text.lower(), kind
        assert "dashboard" not in re.sub(r"https://\S+", "", text).lower(), kind


def test_slovak_mails_explain_an_oncofiles_address_once():
    """B5 / U-053: the one parenthesis at the first oncofiles.com address."""
    welcome = lifecycle_mail.render("welcome", "sk", lifecycle_mail.PREVIEW_CONTEXT).text
    assert welcome.count(mail_text.SK_BRAND_NOTE) == 1
    assert f"{lifecycle_mail.PREVIEW_CONTEXT.document_address} {mail_text.SK_BRAND_NOTE}" in welcome
    reply = inbound_welcome.welcome_text(2, Counter(), ADDRESS, "sk")[1]
    assert reply.count(mail_text.SK_BRAND_NOTE) == 1 and f"{ADDRESS} (" in reply
    english = inbound_welcome.welcome_text(2, Counter(), ADDRESS, "en")[1]
    assert mail_text.SK_BRAND_NOTE not in english


def test_quarantine_notice_wording():
    entry = {
        "sender": "stranger.unslop@example.test",
        "count": 1,
        "files": [("PDF", 2048)],
        "reason": "unknown_sender",
        "approve": inbound_quarantine.LINK_BASE + "approve-unslop",
        "reject": inbound_quarantine.LINK_BASE + "reject-unslop",
    }
    _, en = inbound_quarantine.notice_text([entry], 0, "en")
    assert "Someone sent attachments to your document address at Oncofiles." in en
    assert "Nothing happens to them until you decide." in en
    assert "If you do not know the sender, reject the attachments." in en
    _, sk = inbound_quarantine.notice_text([entry], 0, "sk")
    assert "niekto poslal prílohy na vašu adresu pre dokumenty v Zdravomate." in sk
    assert "Ak odosielateľa nepoznáte, prílohy odmietnite." in sk
    assert sk.count(mail_text.SK_BRAND_NOTE) == 1  # the links are on oncofiles.com

"""The plain-text mails get an HTML part in the landing look (#1262 phase 2).

Receipts, welcome@ replies and the trial mails keep their text body and send
the same words as HTML (``mail_kit.plain_mail_html``) with the wordmark. The
quarantine notice stays text/plain (#950). Synthetic data only.
"""

from __future__ import annotations

import html
import re
from collections import Counter

import pytest

from oncofiles import (
    inbound_email,
    inbound_welcome,
    mail_assets,
    mail_kit,
    mailer,
    sharing,
    trial_funnel,
)

ADDRESS = "jana-ab12cd@docs.oncofiles.com"
SKIPPED = Counter({"duplicate": 1, "code_nobody_knows": 2})


def _bodies(lang):
    return {
        "receipt": inbound_email.receipt_text(3, SKIPPED, lang),
        "receipt_none": inbound_email.receipt_text(0, SKIPPED, lang),
        "welcome": inbound_welcome.welcome_text(1, Counter(), ADDRESS, lang),
        "ready": trial_funnel.ready_text(4, lang),
        "end": trial_funnel.end_text(lang),
        "invitation": sharing.invitation_mail(lang, "2031-05-14T10:00:00Z"),
    }


def _visible(page: str) -> str:
    body = page.split("<body", 1)[1]
    body = re.sub(r"<div style=\"display:none[^>]*>.*?</div>", " ", body, count=1, flags=re.S)
    # an address is two no-wrap spans with a break opportunity (U-103): no space
    body = re.sub(r"<wbr>|</?span[^>]*>", "", body)
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", body)).split())


@pytest.mark.parametrize("lang", ["sk", "en"])
@pytest.mark.parametrize(
    "which", ["receipt", "receipt_none", "welcome", "ready", "end", "invitation"]
)
def test_the_html_says_what_the_text_says(lang, which):
    subject, body = _bodies(lang)[which]
    page = mail_kit.plain_mail_html(lang, subject, body)
    seen = _visible(page)
    for line in body.splitlines():
        words = " ".join(line.strip().removeprefix("- ").split())
        if words:
            assert words in seen, words
    # every link of the text is a link of the HTML, nothing else is
    urls = {u.rstrip(".,;:)") for u in re.findall(r"https://\S+", body)}
    hrefs = {html.unescape(h) for h in re.findall(r'href="([^"]+)"', page)}
    assert {h for h in hrefs if not h.startswith("mailto:")} == urls
    # every e-mail address of the text is tappable (U-103), nothing else is
    addresses = set(re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", body))
    assert {h.removeprefix("mailto:") for h in hrefs if h.startswith("mailto:")} == addresses
    assert f'lang="{lang}"' in page and f"<title>{html.escape(subject)}</title>" in page


@pytest.mark.parametrize("lang", ["sk", "en"])
def test_the_wordmark_is_the_only_remote_resource(lang):
    subject, body = _bodies(lang)["welcome"]
    page = mail_kit.plain_mail_html(lang, subject, body)
    url, width, height = mail_assets.logo(lang)
    assert f'<img src="{url}" alt="{"zdravomat" if lang == "sk" else "oncofiles"}."' in page
    assert page.count("<img") == 1 and page.count(" src=") == 1
    for needle in ("<link", "url(", "@import", "<script", "<style", "http://"):
        assert needle not in page.lower()


def test_reasons_become_one_sentence_and_the_brand_the_footer():
    subject, body = inbound_email.receipt_text(3, SKIPPED, "en")
    blocks, footer = mail_kit.blocks_from_text(body, "Oncofiles")
    assert footer == [mail_kit._p("Oncofiles")]
    texts = [mail_kit._text_block(b) for b in blocks]
    # U-084: one sentence with the total and both reasons, then how to ask why
    dup, other = SKIPPED["duplicate"], SKIPPED["code_nobody_knows"]
    total = dup + other
    assert (
        f"Not saved: {total} (already among the documents: {dup}, other reason: {other})." in texts
    )
    assert "To find out why, reply to this e-mail and we will check." in texts
    assert not any(b[0] == "ul" for b in blocks)
    assert not any("code_nobody_knows" in t for t in texts)


def test_the_preheader_is_the_first_sentence_after_the_greeting():
    subject, body = trial_funnel.ready_text(4, "en")
    page = mail_kit.plain_mail_html("en", subject, body)
    hidden = re.search(r'<div style="display:none[^>]*>(.*?)</div>', page, re.S).group(1)
    assert hidden.startswith("We have read the 4 documents")
    # an invisible spacer keeps the start of the body out of the preview (U-102)
    assert hidden.endswith(mail_kit.PREHEADER_SPACER)


def test_a_derived_preheader_starts_with_a_capital_letter():
    page = mail_kit.plain_mail_html("en", "S", "Hello,\n\nlower case start.\n\nOncofiles\n")
    hidden = re.search(r'<div style="display:none[^>]*>(.*?)</div>', page, re.S).group(1)
    assert hidden.startswith("Lower case start.")


def test_a_link_keeps_its_trailing_full_stop_as_text():
    blocks, _ = mail_kit.blocks_from_text("Open https://example.test/a. Then go on.", "X")
    assert blocks == [
        mail_kit._p("Open ", mail_kit.A(*["https://example.test/a"] * 2), ". Then go on.")
    ]


class _Capture:
    def __init__(self):
        self.calls = []

    async def __call__(self, to, subject, text, **kw):
        self.calls.append({"subject": subject, "text": text, **kw})
        return True


@pytest.fixture
def capture(monkeypatch):
    cap = _Capture()
    monkeypatch.setattr(mailer, "send_mail", cap)
    return cap


async def test_the_receipt_and_the_welcome_reply_send_both_parts(capture, monkeypatch):
    monkeypatch.setattr(inbound_email._state, "last_reply", {})
    sender = mailer.sender_for("sk")
    await inbound_email._send_receipt("t1", "a@example.test", 2, Counter(), 0.0, sender=sender)
    await inbound_email._send_receipt(
        "t2", "b@example.test", 1, Counter(), 0.0, welcome_address=ADDRESS, sender=sender
    )
    await inbound_welcome._send("c@example.test", trial_funnel.end_text("en"), "trial_ended")
    await sharing._send_invitation("d@example.test", "sk", "2031-05-14T10:00:00Z")
    assert len(capture.calls) == 4
    for call in capture.calls:
        assert call["html"] and call["subject"] in call["html"]
        assert "logo-" in call["html"]


def test_the_quarantine_notice_has_no_link_element():
    """With ``links=False`` a URL and an address are text, never a link."""
    import inspect

    from oncofiles import inbound_quarantine

    body = (
        "Hello,\n\nSender: person@example.test\n"
        "Approve: https://example.test/q/abc-DEF_123\n\nOncofiles\n"
    )
    linked = mail_kit.plain_mail_html("en", "S", body)
    assert mail_kit.has_link(linked) and 'href="https://example.test/q/abc-DEF_123"' in linked
    plain = mail_kit.plain_mail_html("en", "S", body, links=False)
    assert not mail_kit.has_link(plain)
    assert "<a" not in plain.lower() and "mailto:" not in plain
    assert plain.count("https://example.test/q/abc-DEF_123") == 1
    assert "person" in plain and "@example.test" in plain
    src = inspect.getsource(inbound_quarantine)
    assert src.count("plain_mail_html(") == 1 and "links=False" in src

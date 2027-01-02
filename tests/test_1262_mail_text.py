"""#1262 phase 0: the plain-text mails are written in ONE language, with
correct plural forms, a short subject without the brand prefix and without
internal reason codes. Everything here is invented."""

from __future__ import annotations

import ast
import inspect
import re
from collections import Counter

import pytest

from oncofiles import (
    inbound_email,
    inbound_quarantine,
    inbound_welcome,
    mail_text,
    site_lang,
    trial_funnel,
)

ADDRESS = "synthetic-ab12cd@docs.example.test"
SENDER = "stranger1262@example.test"
SUBJECT_MAX = 50  # the brief of #1262: short enough for a phone
ONE, TWO, THREE, FOUR, FIVE = range(1, 6)
MANY = 21


def _entry(count: int = 1, reason: str = "unknown_sender") -> dict:
    entry = {
        "sender": SENDER,
        "count": count,
        "files": [("PDF", 4096)] * count,
        "reason": reason,
        "reject": inbound_quarantine.LINK_BASE + "reject-token-1262",
    }
    if reason != "auth_failed":
        entry["approve"] = inbound_quarantine.LINK_BASE + "approve-token-1262"
    return entry


def _one_language_mails(lang: str) -> dict[str, tuple[str, str]]:
    skipped = Counter(duplicate=1, type_not_allowed=2)
    return {
        "receipt": inbound_email.receipt_text(3, skipped, lang),
        "receipt_none": inbound_email.receipt_text(0, skipped, lang),
        "welcome": inbound_welcome.welcome_text(2, skipped, ADDRESS, lang),
        "welcome_none": inbound_welcome.welcome_text(0, skipped, ADDRESS, lang),
        "trial_ended_reply": inbound_welcome.trial_ended_text(lang),
        "ready": trial_funnel.ready_text(4, lang),
        "end": trial_funnel.end_text(lang),
        "quarantine": inbound_quarantine.notice_text([_entry()], 0, lang),
        "quarantine_forged": inbound_quarantine.notice_text([_entry(2, "auth_failed")], 3, lang),
    }


# ── the plural helper ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("n", "sk", "en"),
    [
        (0, "súborov", "files"),
        (1, "súbor", "file"),
        (2, "súbory", "files"),
        (4, "súbory", "files"),
        (5, "súborov", "files"),
        (21, "súborov", "files"),
    ],
)
def test_plural_forms(n, sk, en):
    assert mail_text.plural("sk", n, mail_text.FILES) == sk
    assert mail_text.plural("en", n, mail_text.FILES) == en
    assert mail_text.count_phrase("sk", n, mail_text.FILES) == f"{n} {sk}"
    assert mail_text.count_phrase("en", n, mail_text.FILES) == f"{n} {en}"


def test_plural_takes_the_forms_of_one_language_too():
    assert mail_text.plural("sk", 3, ("dokument", "dokumenty", "dokumentov")) == "dokumenty"
    assert mail_text.plural("en", 3, ("document", "documents")) == "documents"
    with pytest.raises(ValueError):
        mail_text.plural("en", 1, "file")
    with pytest.raises(ValueError):
        mail_text.plural("en", 1, ())


@pytest.mark.parametrize("value", [None, "", "en", "EN", "cs", "de", 7, "sk-SK"])
def test_any_language_but_slovak_is_english(value):
    assert mail_text.mail_lang(value) == "en"
    assert mail_text.plural(value, 2, mail_text.FILES) == "files"


def test_slovak_is_recognised_in_any_case():
    assert mail_text.mail_lang("sk") == mail_text.mail_lang(" SK ") == "sk"


def test_the_helper_module_is_stdlib_only():
    tree = ast.parse(inspect.getsource(mail_text))
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            modules.add((node.module or "").split(".")[0])
    assert modules <= {"__future__", "collections"}


# ── one language, one brand, a short subject ─────────────────────────────


@pytest.mark.parametrize(
    ("lang", "brand", "other", "greeting", "other_greeting"),
    [
        ("sk", "Zdravomat", "Oncofiles", "Dobrý deň,", "Hello,"),
        ("en", "Oncofiles", "Zdravomat", "Hello,", "Dobrý deň,"),
    ],
)
def test_every_mail_is_one_language(lang, brand, other, greeting, other_greeting):
    for kind, (subject, body) in _one_language_mails(lang).items():
        assert body.startswith(greeting + "\n"), kind
        assert other_greeting not in body, kind
        assert "\n---\n" not in body, kind
        assert body.endswith(f"\n\n{brand}\n"), kind
        # B5 (maintainer decision, unslop #1645): a Slovak mail may name the
        # English brand once, only inside the one note at an oncofiles.com address
        assert body.count(mail_text.SK_BRAND_NOTE) <= 1, kind
        assert other not in body.replace(mail_text.SK_BRAND_NOTE, ""), kind
        assert other not in subject, kind
        # subject: one language, no brand prefix, short
        assert " / " not in subject and brand not in subject, kind
        assert not re.match(r"^\w+: ", subject), kind
        assert 0 < len(subject) <= SUBJECT_MAX, (kind, subject)
        assert "\n" not in subject


@pytest.mark.parametrize("lang", ["sk", "en"])
def test_no_mail_has_a_bracketed_plural_or_a_reason_code(lang):
    for kind, (subject, body) in _one_language_mails(lang).items():
        text = subject + "\n" + body
        for marker in ("(ov)", "(s)", "(y)"):
            assert marker not in text, kind
        for code in inbound_email.REASON_TEXT:
            assert f"({code})" not in text, (kind, code)
            if "_" in code:  # a code with an underscore is never a word of the text
                assert code not in text, (kind, code)


def test_an_unknown_language_gives_the_english_mail():
    assert inbound_email.receipt_text(2, Counter(), "de") == inbound_email.receipt_text(
        2, Counter(), "en"
    )
    assert trial_funnel.end_text("cs") == trial_funnel.end_text("en")
    assert inbound_quarantine.notice_text([_entry()], 0, None) == (
        inbound_quarantine.notice_text([_entry()], 0, "en")
    )


def test_path_defaults_are_kept():
    """The receipt and the quarantine notice default to English, welcome@ and
    trial mails to Slovak (the same defaults their senders have)."""
    assert inbound_email.receipt_text(1, Counter()) == inbound_email.receipt_text(
        1, Counter(), "en"
    )
    assert inbound_quarantine.notice_text([_entry()], 0) == (
        inbound_quarantine.notice_text([_entry()], 0, "en")
    )
    assert inbound_welcome.welcome_text(1, Counter(), ADDRESS) == (
        inbound_welcome.welcome_text(1, Counter(), ADDRESS, "sk")
    )
    assert inbound_welcome.trial_ended_text() == inbound_welcome.trial_ended_text("sk")
    assert trial_funnel.ready_text(1) == trial_funnel.ready_text(1, "sk")
    assert trial_funnel.end_text() == trial_funnel.end_text("sk")


# ── receipt ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("n", "sk", "en"),
    [
        (ONE, "súbor", "file"),
        (TWO, "súbory", "files"),
        (FOUR, "súbory", "files"),
        (FIVE, "súborov", "files"),
        (MANY, "súborov", "files"),
    ],
)
def test_receipt_subject_and_body_carry_the_count_with_its_form(n, sk, en):
    sk, en = f"{n} {sk}", f"{n} {en}"
    subject, body = inbound_email.receipt_text(n, Counter(), "sk")
    assert subject == f"Uložili sme {sk}"
    assert f"uložili sme {sk} bez zmeny do priečinka pacienta." in body
    subject, body = inbound_email.receipt_text(n, Counter(), "en")
    assert subject == f"We saved {en}"
    assert f"We saved {en} unchanged into the patient folder." in body


def test_receipt_with_nothing_accepted_says_so_in_the_subject():
    skipped = Counter(duplicate=2)
    subject, body = inbound_email.receipt_text(0, skipped, "sk")
    assert subject == "Žiadny súbor sme neuložili"
    assert "žiadny súbor sme neuložili." in body and " 0 " not in body
    # one reason: the total only, the reason in plain words (U-084)
    assert "Neuložené: 2 (už je medzi dokumentmi).\n" in body
    subject, body = inbound_email.receipt_text(0, skipped, "en")
    assert subject == "We did not save any file"
    assert "We did not save any file." in body and " 0 " not in body
    assert "Not saved: 2 (already among the documents).\n" in body
    # no "other reason": nothing to ask about
    assert "reply to this e-mail" not in inbound_email.receipt_text(0, skipped, "en")[-1]


def test_several_reasons_get_a_count_each():
    skipped = Counter(duplicate=ONE, type_not_allowed=TWO)
    _, sk = inbound_email.receipt_text(THREE, skipped, "sk")
    assert (
        f"Neuložené: {THREE} (už je medzi dokumentmi: {ONE}, nepodporovaný typ súboru: {TWO})."
        in sk
    )
    _, en = inbound_email.receipt_text(THREE, skipped, "en")
    assert (
        f"Not saved: {THREE} (already among the documents: {ONE}, file type not accepted: {TWO})."
        in en
    )


def test_an_unknown_reason_code_is_shown_as_other_reason_never_raw():
    skipped = Counter(duplicate=ONE)
    skipped["invented_code_a"] = TWO
    skipped["invented_code_b"] = THREE
    for lang, other in (("sk", "iný dôvod"), ("en", "other reason")):
        _, body = inbound_email.receipt_text(1, skipped, lang)
        assert "invented_code" not in body
        assert body.count(other) == 1 and f", {other}: 5)." in body
        assert ": 6 (" in body  # the total still counts every skipped file
        # an "other reason" gets its own sentence on how to find out why (U-084)
        assert mail_text.ASK_WHY[lang] in body
        _, body = inbound_welcome.welcome_text(1, skipped, ADDRESS, lang)
        assert "invented_code" not in body and f", {other}: 5)." in body


def test_the_consent_sentence_is_word_for_word_in_its_language():
    _, sk = inbound_email.receipt_text(1, Counter(), "sk")
    _, en = inbound_email.receipt_text(1, Counter(), "en")
    assert inbound_email.TERMS_SENTENCE_SK in sk and inbound_email.TERMS_SENTENCE_EN not in sk
    assert inbound_email.TERMS_SENTENCE_EN in en and inbound_email.TERMS_SENTENCE_SK not in en
    assert inbound_email.TERMS_SENTENCE_SK == (
        "Poslaním dokumentov na túto adresu súhlasíte s podmienkami používania "
        "a so spracovaním týchto údajov: " + inbound_email.TERMS_URL_SK
    )
    assert inbound_email.TERMS_SENTENCE_EN == (
        "By sending documents to this address you agree to the terms of service "
        "and to the processing of this data: " + inbound_email.TERMS_URL
    )
    _, sk = inbound_welcome.welcome_text(1, Counter(), ADDRESS, "sk")
    _, en = inbound_welcome.welcome_text(1, Counter(), ADDRESS, "en")
    assert (
        "Poslaním dokumentov ste súhlasili s podmienkami používania a so spracovaním "
        "týchto údajov: " + inbound_email.TERMS_URL_SK
    ) in sk
    assert (
        "By sending them you agreed to the terms of service and to the processing of "
        "this data: " + inbound_email.TERMS_URL
    ) in en


# ── welcome reply ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("n", "sk", "en"),
    [
        (ONE, "dokument. Čítame ho", "document. We read it"),
        (THREE, "dokumenty. Čítame ich", "documents. We read them"),
        (FIVE, "dokumentov. Čítame ich", "documents. We read them"),
    ],
)
def test_welcome_reply_plurals(n, sk, en):
    sk, en = f"prijali sme {n} {sk}", f"We received {n} {en}"
    assert sk in inbound_welcome.welcome_text(n, Counter(), ADDRESS, "sk")[1]
    assert en in inbound_welcome.welcome_text(n, Counter(), ADDRESS, "en")[1]


def test_welcome_reply_keeps_sign_in_address_and_trial_days():
    from oncofiles import site_lang

    for lang in ("sk", "en"):
        _, body = inbound_welcome.welcome_text(2, Counter(), ADDRESS, lang)
        assert site_lang.mail_dashboard_url(lang) in body and ADDRESS in body
        assert str(inbound_welcome.TRIAL_DAYS) in body
        # the only query is the language switch of the Slovak dashboard link
        assert "token" not in body.lower() and "?" not in body.replace("?lang=sk", "")


def test_welcome_reply_says_nothing_is_deleted_and_values_need_drive():
    """U-011: the trial becomes read-only, never "documents wait at most 30
    days" (which read as deletion); values with their page need Drive."""
    _, sk = inbound_welcome.welcome_text(2, Counter(), ADDRESS, "sk")
    _, en = inbound_welcome.welcome_text(2, Counter(), ADDRESS, "en")
    assert "nič sa samo nezmaže" in sk and "najviac" not in sk
    assert "nothing is deleted automatically" in en and "at most" not in en
    assert "Hodnoty so zdrojovou stranou pribudnú" in sk
    assert "Values with their source page appear" in en
    # the consent sentence stays the last line before the brand
    assert sk.rstrip().splitlines()[-3].startswith("Poslaním dokumentov ste súhlasili")
    assert en.rstrip().splitlines()[-3].startswith("By sending them you agreed")


def test_welcome_reply_announces_the_ready_mail_only_while_it_is_pending():
    for lang, line in (("sk", "pošleme vám ešte jeden e-mail"), ("en", "one more e-mail")):
        assert line not in inbound_welcome.welcome_text(2, Counter(), ADDRESS, lang)[1]
        pending = inbound_welcome.welcome_text(
            2, Counter(), ADDRESS, lang, ready_mail_pending=True
        )[1]
        assert line in pending
        # nothing accepted: nothing to announce
        none = inbound_welcome.welcome_text(
            0, Counter(duplicate=1), ADDRESS, lang, ready_mail_pending=True
        )[1]
        assert line not in none


# ── the reply to a stranger keeps both languages ─────────────────────────


def test_not_open_reply_keeps_both_languages_slovak_first():
    subject, body = inbound_welcome.not_open_text()
    assert " / " in subject
    assert "Zdravomat" not in subject and "Oncofiles" not in subject
    sk, en = body.split("\n\n---\n\n")
    assert sk.startswith("Dobrý deň,") and en.startswith("Hello,")
    for half in (sk, en):
        assert inbound_welcome.DEMO_URL in half and inbound_welcome.SIGN_IN_URL in half
    assert body.endswith("\n\nZdravomat / Oncofiles\n")
    assert not inspect.signature(inbound_welcome.not_open_text).parameters


# ── quarantine notice ────────────────────────────────────────────────────


def test_quarantine_notice_in_each_language():
    subject, body = inbound_quarantine.notice_text([_entry()], 0, "sk")
    assert subject == "Príloha čaká na vaše schválenie"
    assert f"Odosielateľ: {SENDER}" in body and "Príloh: 1 (PDF " in body
    assert "Schváliť: " in body and "Odmietnuť: " in body
    assert "Approve:" not in body and "Sender:" not in body
    assert "do 7 dní" in body and "na 30 dní do koša" in body
    subject, body = inbound_quarantine.notice_text([_entry()], 0, "en")
    assert subject == "An attachment is waiting for your approval"
    assert f"Sender: {SENDER}" in body and "Attachments: 1 (PDF " in body
    assert "Approve: " in body and "Reject: " in body
    assert "Schváliť:" not in body and "Odosielateľ:" not in body
    assert "within 7 days" in body and "trash for 30 days" in body


def test_quarantine_subject_is_plural_for_several_attachments():
    cases = [([_entry(TWO)], 0)]
    cases.append(([_entry(), _entry()], 0))
    cases.append(([_entry()], ONE))
    for entries, more in cases:
        assert inbound_quarantine.notice_text(entries, more, "sk")[0] == (
            "Prílohy čakajú na vaše schválenie"
        )
        assert inbound_quarantine.notice_text(entries, more, "en")[0] == (
            "Attachments are waiting for your approval"
        )


def test_forged_claim_has_the_warning_and_no_approve_link_in_each_language():
    _, sk = inbound_quarantine.notice_text([_entry(1, "auth_failed")], 0, "sk")
    assert "váš poskytovateľ pošty ju nepodpísal" in sk
    assert "Schváliť:" not in sk and "Odmietnuť: " in sk
    _, en = inbound_quarantine.notice_text([_entry(1, "auth_failed")], 0, "en")
    assert "not signed by your mail provider" in en
    assert "Approve:" not in en and "Reject: " in en
    for body, lang in ((sk, "sk"), (en, "en")):
        assert "approve-token" not in body
        assert site_lang.mail_dashboard_url(lang) in body
    # U-145: the generic "do you know the sender" line would undo the warning
    assert "Ak odosielateľa nepoznáte" not in sk and "do not know the sender" not in en


def test_quarantine_links_are_the_only_ones_and_are_unchanged():
    entry = _entry()
    for lang in ("sk", "en"):
        _, body = inbound_quarantine.notice_text([entry], 0, lang)
        assert entry["approve"] in body and entry["reject"] in body
        urls = set(re.findall(r"https://\S+", body))
        assert urls == {entry["approve"], entry["reject"], site_lang.mail_dashboard_url(lang)}


# ── the text follows the sender's language at every call site ────────────


def _calls(module, name):
    tree = ast.parse(inspect.getsource(module))
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == name)
            or (isinstance(node.func, ast.Attribute) and node.func.attr == name)
        )
    ]


@pytest.mark.parametrize(
    ("module", "builder", "position"),
    [
        (inbound_email, "receipt_text", 2),
        (inbound_email, "welcome_text", 3),
        (inbound_welcome, "trial_ended_text", 0),
        (trial_funnel, "ready_text", 1),
        (trial_funnel, "end_text", 0),
        (inbound_quarantine, "notice_text", 2),
    ],
)
def test_callers_pass_the_language_of_the_sender(module, builder, position):
    """Lock: where a mail is sent, its text is built with ``<sender>.lang``,
    the very object passed as ``sender=`` (so From and text cannot differ)."""
    calls = _calls(module, builder)
    assert calls, builder
    for call in calls:
        assert len(call.args) > position, ast.unparse(call)
        lang = call.args[position]
        assert isinstance(lang, ast.Attribute) and lang.attr == "lang", ast.unparse(call)
        assert isinstance(lang.value, ast.Name) and "sender" in lang.value.id


def test_quarantine_notice_html_never_has_link_elements():
    source = inspect.getsource(inbound_quarantine.notify_due)
    assert "plain_mail_html(sender.lang, subject, body, links=False)" in source
    assert "mail_kit.has_link(html)" in source

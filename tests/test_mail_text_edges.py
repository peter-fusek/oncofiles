"""Edge cases of the plain-text mail helpers (#1270, code of #1266).

Complements tests/test_1262_mail_text.py; no case of it is repeated here.
Synthetic only: invented reason codes and texts.
"""

from __future__ import annotations

from collections import Counter

import pytest

from oncofiles import mail_text

SK_FILES = mail_text.FILES["sk"]
EN_FILES = mail_text.FILES["en"]
ONE, FEW, MANY = SK_FILES

A, B, C = (2**k for k in range(3))  # invented skip counts: one, two, four
REASONS = {
    "code_alpha": ("dôvod alfa", "reason alpha"),
    "code_beta": ("dôvod beta", "reason beta"),
}


# ── plural ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("n", [-1, -2, -5])
def test_a_negative_count_takes_the_form_of_its_absolute_value(n):
    assert mail_text.plural("sk", n, SK_FILES) == mail_text.plural("sk", abs(n), SK_FILES)
    assert mail_text.plural("en", n, EN_FILES) == mail_text.plural("en", abs(n), EN_FILES)


@pytest.mark.parametrize(
    ("n", "form"),
    [(11, MANY), (12, MANY), (14, MANY), (22, MANY), (101, MANY), (3, FEW)],
)
def test_slovak_counts_above_four_always_take_the_many_form(n, form):
    # the helper's rule: only 2-4 take the few form, every larger number the last
    assert mail_text.plural("sk", n, SK_FILES) == form


def test_a_two_form_tuple_in_slovak_never_breaks():
    two = ("vec", "veci")
    assert mail_text.plural("sk", 1, two) == "vec"
    assert mail_text.plural("sk", 3, two) == "veci"  # the few form falls back to the last
    assert mail_text.plural("sk", 7, two) == "veci"


def test_a_one_form_tuple_is_used_for_every_count():
    assert {mail_text.plural("sk", n, ("kus",)) for n in range(10)} == {"kus"}


def test_a_mapping_without_the_language_raises():
    with pytest.raises(KeyError):
        mail_text.plural("sk", 2, {"en": ("file", "files")})


@pytest.mark.parametrize("forms", [(), [], "files", None, 7])
def test_no_usable_forms_raise_value_error(forms):
    with pytest.raises(ValueError):
        mail_text.plural("en", 2, forms)


# ── mail_lang and count_phrase ───────────────────────────────────────────


@pytest.mark.parametrize("value", ["SK", " sk ", "Sk\n"])
def test_slovak_in_any_spelling(value):
    assert mail_text.mail_lang(value) == "sk"


@pytest.mark.parametrize("value", [None, "", "  ", "cs", "slovak", 0, 3.5])
def test_everything_else_is_english(value):
    assert mail_text.mail_lang(value) == "en"


def test_count_phrase_prints_an_integer():
    assert mail_text.count_phrase("en", 3.0, mail_text.FILES) == "3 files"
    assert mail_text.count_phrase("sk", 2.0, mail_text.FILES) == f"2 {FEW}"
    assert "." not in mail_text.count_phrase("sk", 5.0, mail_text.DOCUMENTS)


# ── reason_lines ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("skipped", [Counter(), {}, None])
def test_nothing_skipped_gives_no_lines(skipped):
    assert mail_text.reason_lines("sk", skipped, REASONS) == []


def test_reasons_are_sorted_by_code_and_counted():
    lines = mail_text.reason_lines("en", Counter({"code_beta": B, "code_alpha": A}), REASONS)
    # one sentence: the total, then each reason with its count (unslop U-084)
    total = A + B
    assert lines == [f"{mail_text.NOT_SAVED['en']}: {total} (reason alpha: {A}, reason beta: {B})."]


def test_one_reason_shows_the_total_only():
    lines = mail_text.reason_lines("en", Counter({"code_beta": B}), REASONS)
    assert lines == [f"{mail_text.NOT_SAVED['en']}: {B} (reason beta)."]


def test_unknown_codes_are_summed_into_one_other_reason():
    skipped = Counter({"code_alpha": A, "unknown_one": B, "unknown_two": C})
    lines = mail_text.reason_lines("sk", skipped, REASONS)
    other = mail_text.OTHER_REASON["sk"]
    total, others = A + B + C, B + C
    assert lines[0] == f"{mail_text.NOT_SAVED['sk']}: {total} (dôvod alfa: {A}, {other}: {others})."
    assert lines[0].count(other) == 1
    # an "other reason" gets its own sentence on how to find out why
    assert lines[1:] == [mail_text.ASK_WHY["sk"]]


def test_no_line_ever_shows_a_code():
    skipped = Counter(["code_alpha", "code_beta", "unknown_one"])
    for lang in ("sk", "en"):
        body = "\n".join(mail_text.reason_lines(lang, skipped, REASONS))
        for code in skipped:
            assert code not in body


def test_the_total_equals_the_sum_of_the_reasons():
    skipped = Counter({"code_alpha": C, "code_beta": A, "unknown_one": B})
    [sentence, _ask] = mail_text.reason_lines("en", skipped, REASONS)
    head, _, detail = sentence.partition(" (")
    counts = [int(part.rpartition(":")[2]) for part in detail.rstrip(").").split(", ")]
    assert int(head.rpartition(":")[2]) == sum(counts) == sum(skipped.values())


def test_the_language_picks_the_column():
    lines_sk = mail_text.reason_lines("sk", Counter({"code_alpha": 1}), REASONS)
    lines_en = mail_text.reason_lines("en", Counter({"code_alpha": 1}), REASONS)
    assert "dôvod alfa" in lines_sk[0] and "reason alpha" in lines_en[0]


# ── assemble ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("lang", "brand"), [("sk", "Zdravomat"), ("en", "Oncofiles")])
def test_assemble_ends_with_the_brand_and_one_newline(lang, brand):
    body = mail_text.assemble(lang, ["Riadok", "", "Ďalší"])
    assert body.endswith(f"\n\n{brand}\n") and not body.endswith("\n\n\n")
    assert body.startswith("Riadok\n\nĎalší")


@pytest.mark.parametrize("lang", [None, "de", ""])
def test_an_unknown_language_gets_the_english_brand(lang):
    assert mail_text.assemble(lang, ["x"]).endswith("\n\nOncofiles\n")

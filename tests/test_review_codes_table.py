"""Table tests for ``curated.review_codes`` (#1493): ``code_of``, ``codes_of``, ``safe_codes``.

Every reason sentence below is hand-written and synthetic (invented tokens,
dates in 2027 or later); none is generated from the module's regexes.
"""

from __future__ import annotations

import pytest

from oncofiles.curated import review_codes as rc
from oncofiles.curated.review_codes import (
    CODE_RE,
    KNOWN_CODES,
    MAX_CODES,
    OTHER,
    code_of,
    codes_of,
    safe_codes,
)

# One hand-built synthetic sentence per rule of ``_RULES`` (code -> sentence).
RULE_SENTENCES: list[tuple[str, str]] = [
    ("name_not_standard", "name_not_standard: built name failed the checker"),
    ("no_date", "no valid clinical date printed in the text"),
    ("birth_date", "date 2027-04-11 is the patient's birth date"),
    ("future_date", "date 2031-01-02 is in the future"),
    ("implausible_date", "date 2027-05-06 is implausible"),
    ("date_not_printed", "date 2027-08-09 does not appear in the document text"),
    ("date_too_old", "date 2027-02-03 is more than 2 years old"),
    ("unknown_type", "doc_type 'Brochure' not in contract"),
    ("institution_unknown", "institution unknown in the document"),
    ("near_vocabulary", "new institution 'Lucnicka' is close to README token Lucnica"),
    ("new_vocabulary", "new doctor 'Testovsky' not in README vocabulary"),
    ("split_needed", "looks like several documents in one file"),
    ("low_confidence", "model confidence 0.41 below the threshold"),
    ("other_person", "document names another person than the patient"),
    ("chart_page", "chart on page 2"),
    ("rotated_region", "rotated region on page 3"),
    ("orientation_unsure", "orientation unsure on page 1"),
    ("archive_not_opened", "extraction failed: unsupported file type .zip"),
    ("extraction_failed", "extraction failed: TimeoutError"),
    ("classification_failed", "classification failed: ValueError"),
    ("no_text", "no text to classify"),
    ("raw_genotype_excluded", "raw_genotype_excluded: rsid markers"),
    ("target_folder_missing", "target folder 'labs' does not exist"),
    ("transcript_no_folder", "transcript, but README §2 has no Transcript folder"),
    ("transcript_no_date", "transcript without a clear date"),
    ("video_no_folder", "video, but README §2 has no Video folder"),
    ("video_no_date", "video without a recording date"),
    ("video_too_large", "video larger than 1024 MB"),
    ("video_unreadable", "video file is not a readable container"),
]

# Extra sentences for the optional groups of a few rules.
EXTRA_SENTENCES: list[tuple[str, str]] = [
    ("near_vocabulary", "new doctor 'Novakk' is close to README token Novak"),
    ("new_vocabulary", "new institution 'Lipovec' not in README vocabulary"),
    ("transcript_no_date", "transcript without a date"),
    ("video_no_date", "video without a date"),
    ("video_no_date", "video without a clear date"),
]

UNMATCHED = "something the runner never writes on 2027-06-07"


@pytest.mark.parametrize(("code", "sentence"), RULE_SENTENCES + EXTRA_SENTENCES)
def test_code_of_maps_each_rule_sentence_to_its_code(code, sentence):
    """A synthetic sentence matching a rule gives exactly that rule's code."""
    assert code_of(sentence) == code


def test_rule_table_covers_every_rule():
    """Every rule in ``_RULES`` has a sentence in the table (a new rule fails here)."""
    rule_codes = [code for code, _ in rc._RULES]
    table_codes = [code for code, _ in RULE_SENTENCES]
    assert sorted(table_codes) == sorted(rule_codes)


@pytest.mark.parametrize(("code", "sentence"), RULE_SENTENCES)
def test_rule_sentence_matches_its_own_pattern(code, sentence):
    """Each table sentence matches its own rule's regex, not only via an earlier rule."""
    pattern = dict(rc._RULES)[code]
    assert pattern.search(sentence)


@pytest.mark.parametrize("code", sorted(KNOWN_CODES))
def test_code_of_returns_a_known_code_unchanged(code):
    """A known code passed as itself is returned unchanged."""
    assert code_of(code) == code


@pytest.mark.parametrize("value", [None, 42, ["no_date"], {"code": "no_date"}, 1.5])
def test_code_of_non_string_gives_other(value):
    """A non-string reason gives ``OTHER``."""
    assert code_of(value) == OTHER


def test_code_of_unmatched_sentence_gives_other():
    """A sentence no rule matches gives ``OTHER``."""
    assert code_of(UNMATCHED) == OTHER


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ("   chart on page 4  ", "chart_page"),
        ("\tno text to classify\n", "no_text"),
        ("  no_date  ", "no_date"),
    ],
)
def test_code_of_ignores_surrounding_whitespace(raw, code):
    """Leading and trailing whitespace around a sentence or a code is ignored."""
    assert code_of(raw) == code


def test_codes_of_single_string_becomes_one_code():
    """A plain string becomes a list of one code."""
    assert codes_of("chart on page 2") == ["chart_page"]


@pytest.mark.parametrize("value", [{"a": "chart on page 2"}, 7, None, ("no_date",)])
def test_codes_of_non_list_gives_empty(value):
    """A value that is neither a list nor a string gives ``[]``."""
    assert codes_of(value) == []


def test_codes_of_removes_duplicates_and_keeps_order():
    """Duplicate codes are dropped and first-seen order is kept."""
    value = [
        "rotated region on page 2",
        "no valid clinical date printed",
        "rotated region on page 5",
        "no_date",
        UNMATCHED,
        "something else unknown",
    ]
    assert codes_of(value) == ["rotated_region", "no_date", OTHER]


def test_codes_of_is_cut_at_max_codes():
    """More distinct codes than ``MAX_CODES`` are cut to the first ``MAX_CODES``."""
    sentences = [s for _, s in RULE_SENTENCES]
    assert len(sentences) > MAX_CODES
    out = codes_of(sentences)
    assert out == [c for c, _ in RULE_SENTENCES][:MAX_CODES]


CODES_OF_CASES = [
    "chart on page 2",
    [s for _, s in RULE_SENTENCES],
    [s for _, s in EXTRA_SENTENCES],
    [None, 42, UNMATCHED, "  no_date "],
    {"x": 1},
    5,
    [],
]


@pytest.mark.parametrize("value", CODES_OF_CASES)
def test_codes_of_returns_only_safe_shaped_codes(value):
    """Every code ``codes_of`` returns matches ``CODE_RE``."""
    assert all(CODE_RE.match(c) for c in codes_of(value))


def test_safe_codes_drops_unknown_non_string_and_duplicates():
    """Unknown codes, non-strings and duplicates are dropped; known codes keep order."""
    value = ["chart_page", "made_up_code", 3, None, "chart_page", "no_date", "No_Date"]
    assert safe_codes(value) == ["chart_page", "no_date"]


@pytest.mark.parametrize("value", ["chart_page", {"chart_page": 1}, 9, None])
def test_safe_codes_non_list_gives_empty(value):
    """A non-list value (a string included) gives ``[]``."""
    assert safe_codes(value) == []


def test_safe_codes_is_cut_at_max_codes():
    """More known codes than ``MAX_CODES`` are cut to the first ``MAX_CODES``."""
    codes = [c for c, _ in RULE_SENTENCES]
    assert safe_codes(codes) == codes[:MAX_CODES]


@pytest.mark.parametrize("value", CODES_OF_CASES + [[s for _, s in RULE_SENTENCES][::-1]])
def test_safe_codes_of_codes_of_is_identity(value):
    """Property: ``safe_codes(codes_of(x)) == codes_of(x)``."""
    assert safe_codes(codes_of(value)) == codes_of(value)


def test_every_known_code_matches_code_re():
    """Lock: every code in ``KNOWN_CODES`` matches ``CODE_RE``."""
    assert all(CODE_RE.match(c) for c in KNOWN_CODES)


def test_only_an_archive_type_gets_the_archive_code():
    """#1701: another unsupported type stays a plain extraction failure."""
    assert rc.code_of("extraction failed: unsupported file type .7z") == ("archive_not_opened")
    assert rc.code_of("extraction failed: unsupported file type .docx") == ("extraction_failed")
    assert rc.code_of("extraction failed: unsupported file type .zipx") == ("extraction_failed")

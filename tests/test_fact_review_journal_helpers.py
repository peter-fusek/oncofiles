"""Table tests for the pure helpers of the fact review journal (#1492, #1052, #1388).

``by_of`` (the journal's ``by`` field), ``holds_value`` (is the journaled value
still in the row) and ``same_review`` (the backfill's idempotence check).
Synthetic values only.
"""

from __future__ import annotations

import pytest

from oncofiles.curated.fact_review_journal import by_of, holds_value, same_review

HASH = "ABCdef0123456789abcd"  # mixed case, longer than the 12-char token
HASH_TOKEN = "abcdef012345"

BY_OF_ROWS = [
    # (agent_user, expected, case id)
    (f"user:{HASH}", HASH_TOKEN, "user_hash_gives_lowercase_12_hex_token"),
    ("user:unkeyed", "unkeyed", "user_unkeyed_gives_unkeyed"),
    ("user:zzzz", "unkeyed", "user_without_hex_gives_unkeyed"),
    ("mcp-bearer:operator", "operator", "bearer_operator_gives_operator"),
    ("mcp-bearer:patient", "patient", "bearer_patient_gives_patient"),
    ("mcp-bearer:other", "unknown", "bearer_other_gives_unknown"),
    ("assistant:claude:operator", "asst-operator", "assistant_operator_gives_asst_operator"),
    (f"assistant:chatgpt:{HASH}", f"asst-{HASH_TOKEN}", "assistant_hash_gives_asst_token"),
    (f"dashboard:{HASH}", f"dash-{HASH_TOKEN}", "dashboard_hash_gives_dash_token"),
    ("journal:dash-abcdef012345", "dash-abcdef012345", "journal_valid_by_is_kept"),
    ("journal:asst-operator", "asst-operator", "journal_valid_asst_by_is_kept"),
    ("journal:has space", "unknown", "journal_by_failing_regex_gives_unknown"),
    ("journal:" + "x" * 25, "unknown", "journal_by_too_long_gives_unknown"),
    ("journal:", "unknown", "journal_empty_by_gives_unknown"),
    (None, "local", "none_gives_local"),
    ("", "local", "empty_gives_local"),
    ("local", "local", "local_gives_local"),
    ("  local  ", "local", "padded_local_gives_local"),
    ("something-else", "unknown", "other_string_gives_unknown"),
    ("a@example.test", "unknown", "bare_email_gives_unknown"),
    ("journal:a@example.test", "unknown", "journal_email_gives_unknown"),
    ("user:a@example.test", "aeaee", "user_email_keeps_only_hex_chars"),
    ("dashboard:a@example.test", "dash-aeaee", "dashboard_email_keeps_only_hex_chars"),
    ("assistant:claude:a@example.test", "asst-aeaee", "assistant_email_keeps_only_hex_chars"),
]


@pytest.mark.parametrize(
    ("agent_user", "expected"),
    [(a, e) for a, e, _ in BY_OF_ROWS],
    ids=[i for _, _, i in BY_OF_ROWS],
)
def test_by_of_maps_agent_user_to_expected_by_token(agent_user, expected):
    """by_of returns the documented token for each agent_user form."""
    assert by_of(agent_user) == expected


@pytest.mark.parametrize(
    "agent_user", [a for a, _, _ in BY_OF_ROWS], ids=[i for _, _, i in BY_OF_ROWS]
)
def test_by_of_result_never_contains_an_at_sign(agent_user):
    """No by_of result ever holds an '@' (never an e-mail), whatever the input."""
    assert "@" not in by_of(agent_user)


HOLDS_ROWS = [
    # (row, entry, expected, case id)
    ({"value_num": 1.0000004}, {"value_num": 1.0}, True, "num_equal_at_six_decimals"),
    ({"value_num": 1.00001}, {"value_num": 1.0}, False, "num_differs_at_fifth_decimal"),
    ({"value_num": 12}, {"value_num": 12.0}, True, "int_row_equals_float_entry"),
    ({"value_num": None}, {"value_num": 4.2}, False, "row_num_none_entry_num_is_false"),
    ({"value_text": "4.2"}, {"value_num": 4.2}, False, "row_text_only_entry_num_is_false"),
    ({"value_text": "  Positive "}, {"value_text": "positive"}, True, "text_stripped_casefolded"),
    ({"value_text": "NEGATIVE"}, {"value_text": "negative"}, True, "text_case_folded"),
    ({"value_text": "negative"}, {"value_text": "positive"}, False, "text_differs"),
    ({"value_text": None}, {"value_text": "positive"}, False, "row_text_none_is_false"),
    ({}, {}, True, "no_value_entry_matches_row_without_value"),
    ({"value_text": "   "}, {}, True, "no_value_entry_matches_blank_text_row"),
    ({"value_num": 3.0}, {}, False, "no_value_entry_rejects_row_with_num"),
    ({"value_text": "trace"}, {}, False, "no_value_entry_rejects_row_with_text"),
    (
        {"value_num": 5.0, "unit": "µmol/L"},
        {"value_num": 5.0, "unit": "umol/l"},
        True,
        "unit_micro_sign_and_case_equal_by_unit_key",
    ),
    (
        {"value_num": 5.0, "unit": "x10^9/L"},
        {"value_num": 5.0, "unit": "10⁹/l"},
        True,
        "unit_power_of_ten_spellings_equal_by_unit_key",
    ),
    (
        {"value_num": 5.0, "unit": "mmol/L"},
        {"value_num": 5.0, "unit": "umol/L"},
        False,
        "unit_different_scale_not_equal",
    ),
    (
        {"value_num": 5.0, "unit": "mmol/L"},
        {"value_num": 5.0},
        True,
        "entry_without_unit_ignores_row_unit",
    ),
    (
        {"value_num": 5.0},
        {"value_num": 5.0, "unit": "mmol/L"},
        False,
        "entry_unit_vs_row_without_unit_is_false",
    ),
]


@pytest.mark.parametrize(
    ("row", "entry", "expected"),
    [(r, e, x) for r, e, x, _ in HOLDS_ROWS],
    ids=[i for _, _, _, i in HOLDS_ROWS],
)
def test_holds_value_compares_value_and_unit_as_documented(row, entry, expected):
    """holds_value says whether the row still holds the journaled value and unit."""
    assert holds_value(row, entry) is expected


BASE_REVIEW = {
    "action": "verified",
    "at": "2027-08-23T07:41:58Z",
    "value_num": 7.31,
    "value_text": None,  # synthetic
    "unit": "mmol/L",
    "occurred_at": "2027-03-01",
}

SAME_REVIEW_KEYS = ("action", "at", "value_num", "value_text", "unit", "occurred_at")
CHANGED = {
    "action": "corrected",
    "at": "2027-08-24T07:41:58Z",
    "value_num": 7.32,
    "value_text": "synthetic-text",
    "unit": "umol/L",
    "occurred_at": "2027-03-02",
}


@pytest.mark.parametrize(
    ("a", "b"),
    [(None, BASE_REVIEW), (BASE_REVIEW, None), (None, None), ({}, BASE_REVIEW), (BASE_REVIEW, {})],
    ids=["a_none", "b_none", "both_none", "a_empty", "b_empty"],
)
def test_same_review_is_false_for_none_or_empty_input(a, b):
    """same_review is False when either side is None or empty."""
    assert same_review(a, b) is False


def test_same_review_is_true_for_identical_reviews():
    """same_review is True for two entries with the same keys and values."""
    assert same_review(BASE_REVIEW, dict(BASE_REVIEW)) is True


def test_same_review_ignores_keys_outside_the_compared_set():
    """same_review ignores keys it does not compare (fact_id, by, day)."""
    a = {**BASE_REVIEW, "fact_id": "f-1", "by": "operator", "day": "2027-03-01"}
    b = {**BASE_REVIEW, "fact_id": "f-2", "by": "patient", "day": "2027-04-01"}
    assert same_review(a, b) is True


@pytest.mark.parametrize("key", SAME_REVIEW_KEYS)
def test_same_review_is_false_when_one_compared_key_differs(key):
    """same_review is False when exactly one compared key differs."""
    other = {**BASE_REVIEW, key: CHANGED[key]}
    assert same_review(BASE_REVIEW, other) is False


@pytest.mark.parametrize("key", SAME_REVIEW_KEYS)
def test_same_review_is_false_when_one_compared_key_is_missing_on_one_side(key):
    """same_review is False when a compared key present on one side is absent on the other."""
    base = {**BASE_REVIEW, "value_text": "synthetic-text"}  # every key non-None
    other = {k: v for k, v in base.items() if k != key}
    assert same_review(base, other) is False

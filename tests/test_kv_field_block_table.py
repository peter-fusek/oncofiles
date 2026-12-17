"""Table tests for ``verifier.kv_field(line)`` and ``kv_block(evidence, page_text)``
(#1248, key/value forms).

Tests the raw parsing helpers directly (not through ``verify``):
``kv_field(line)`` returns ``(key, value)`` or ``None``, and
``kv_block(evidence, page_text)`` returns the matching page lines or ``None``.
Everything here is invented (2027+, invented codes).
"""

from __future__ import annotations

import pytest

from oncofiles.curated import verifier

# ── kv_field tests (at least 15 rows) ─────────────────────────────────────


def test_kv_field_parses_a_normal_line():
    """``"Hemoglobín: 135 g/l"`` gives the key and the value."""
    assert verifier.kv_field("Hemoglobín: 135 g/l") == ("Hemoglobín", "135 g/l")


def test_kv_field_key_starting_with_digit_gives_none():
    """A key that starts with a digit is rejected."""
    assert verifier.kv_field("123abc: value") is None


def test_kv_field_key_containing_pipe_gives_none():
    """A key containing ``|`` is rejected (pipe is a table separator)."""
    assert verifier.kv_field("Hemoglobín | RBC: 135") is None


def test_kv_field_second_colon_splits_at_the_first():
    """A second ``:`` stays in the value: the key ends at the first colon."""
    assert verifier.kv_field("Hemoglobín: 135 g/l") == ("Hemoglobín", "135 g/l")
    # The regex is non-greedy: ``Hemoglobin`` is the key, ``in: 135`` is the value
    assert verifier.kv_field("Hemoglobin:in: 135") == ("Hemoglobin", "in: 135")


def test_kv_field_key_over_40_characters_gives_none():
    """A key over 40 characters is rejected."""
    long_key = "A" * 41
    assert verifier.kv_field(f"{long_key}: value") is None


def test_kv_field_key_exactly_40_characters_works():
    """A key of exactly 40 characters is accepted."""
    exact_key = "B" * 40
    result = verifier.kv_field(f"{exact_key}: value")
    assert result is not None
    assert result[0] == exact_key


def test_kv_field_empty_value_gives_none():
    """A line with no value (empty after the colon) is rejected."""
    assert verifier.kv_field("Hemoglobín:") is None
    assert verifier.kv_field("Hemoglobín:  ") is None


def test_kv_field_leading_and_trailing_spaces_are_stripped():
    """Leading and trailing whitespace is normalised."""
    result = verifier.kv_field("  Hemoglobín  :  135 g/l  ")
    assert result == ("Hemoglobín", "135 g/l")


def test_kv_field_value_holding_a_date_with_seconds():
    """A value that holds a date ``3.5.2027 14:11:55`` is captured."""
    result = verifier.kv_field("Dátum uvoľnenia: 3.5.2027 14:11:55")
    assert result == ("Dátum uvoľnenia", "3.5.2027 14:11:55")


def test_kv_field_simple_value():
    """A simple numeric value is captured."""
    assert verifier.kv_field("Hemoglobín: 135") == ("Hemoglobín", "135")


def test_kv_field_none_input():
    """Passing ``None`` returns ``None``."""
    assert verifier.kv_field(None) is None


def test_kv_field_empty_string():
    """An empty string returns ``None``."""
    assert verifier.kv_field("") is None


def test_kv_field_only_spaces():
    """A string with only whitespace returns ``None``."""
    assert verifier.kv_field("   ") is None


def test_kv_field_value_with_special_chars():
    """A value containing special characters (e.g. ``<``) is captured fully."""
    result = verifier.kv_field("Hemoglobín: <135 g/l>")
    assert result == ("Hemoglobín", "<135 g/l>")


def test_kv_field_key_with_underscore():
    """A key containing underscores is accepted (but not starting with one)."""
    result = verifier.kv_field("Faktor_K: 0,99 ug/l")
    assert result == ("Faktor_K", "0,99 ug/l")


def test_kv_field_key_with_space_in_value():
    """A value with spaces is captured fully."""
    result = verifier.kv_field("Názov: Faktor K Qn IA")
    assert result == ("Názov", "Faktor K Qn IA")


def test_kv_field_key_with_non_ascii():
    """A key with non-ASCII characters (Slovak) is accepted."""
    result = verifier.kv_field("Výsledok: 0,99 ug/l")
    assert result == ("Výsledok", "0,99 ug/l")


def test_kv_field_key_with_brackets():
    """A key containing brackets is accepted as printed."""
    result = verifier.kv_field("Hemoglobín [HGB]: 135 g/l")
    # The regex ``[^:|]{1,40}?`` allows brackets; the key is "Hemoglobín [HGB]"
    assert result == ("Hemoglobín [HGB]", "135 g/l")


# ── kv_block tests (at least 10 rows) ─────────────────────────────────────


def _page(lines):
    """Join lines with newlines."""
    return "\n".join(lines)


def test_kv_block_finds_two_whole_lines():
    """Two whole key/value lines of a block are found."""
    page = _page(["Názov: Faktor K", "Výsledok: 0,99 ug/l"])
    evidence = "Názov: Faktor K\nVýsledok: 0,99 ug/l"
    result = verifier.kv_block(evidence, page)
    assert result is not None
    assert len(result) == 2


def test_kv_block_blank_line_between_quoted_lines_gives_none():
    """A blank line between the quoted lines ends the block."""
    page = _page(
        [
            "Názov: Faktor K",
            "Skratka: FKQ",
            "",  # blank line breaks the block, so no filler here
            "Výsledok: 0,99 ug/l",
        ]
    )
    evidence = "Názov: Faktor K\nVýsledok: 0,99 ug/l"
    result = verifier.kv_block(evidence, page)
    assert result is None  # blank line breaks the block


def test_kv_block_joined_by_newline():
    """A block joined by a newline is found."""
    page = _page(["Názov: Faktor K", "Výsledok: 0,99 ug/l"])
    evidence = "Názov: Faktor K\nVýsledok: 0,99 ug/l"
    assert verifier.kv_block(evidence, page) is not None


def test_kv_block_joined_by_space():
    """A block joined by a space (instead of newline) is found."""
    page = _page(["Názov: Faktor K", "Výsledok: 0,99 ug/l"])
    evidence = "Názov: Faktor K Výsledok: 0,99 ug/l"
    assert verifier.kv_block(evidence, page) is not None


def test_kv_block_longer_than_max_lines_is_refused():
    """A block of more than ``KV_BLOCK_MAX_LINES`` lines is refused."""
    filler = [f"Pole {chr(65 + i)}: x" for i in range(verifier.KV_BLOCK_MAX_LINES)]
    page = _page(["Názov: Faktor K", *filler, "Výsledok: 0,99 ug/l"])
    evidence = "Názov: Faktor K\nVýsledok: 0,99 ug/l"
    result = verifier.kv_block(evidence, page)
    assert result is None


def test_kv_block_blank_line_breaks_the_block():
    """A blank line breaks the block."""
    page = _page(
        [
            "Názov: Faktor K",
            "",
            "Výsledok: 0,99 ug/l",
        ]
    )
    evidence = "Názov: Faktor K\nVýsledok: 0,99 ug/l"
    assert verifier.kv_block(evidence, page) is None


def test_kv_block_non_key_value_line_breaks_the_block():
    """A non-key/value line breaks the block."""
    page = _page(
        [
            "Názov: Faktor K",
            "Toto není key/value řádka",  # no colon → not a kv line
            "Výsledok: 0,99 ug/l",
        ]
    )
    evidence = "Názov: Faktor K\nVýsledok: 0,99 ug/l"
    result = verifier.kv_block(evidence, page)
    assert result is None


@pytest.mark.parametrize("second_key", ["Názov", "názov"])
def test_kv_block_same_key_twice_ends_the_block(second_key):
    """A key seen before (also in another case) starts a second record: a quote
    reaching past it is None, the same quote without it is found."""
    evidence = "Názov: Faktor K\nJednotka: ug/l"
    with_dupe = _page(
        ["Názov: Faktor K", "Výsledok: 0,99", f"{second_key}: Faktor Q", "Jednotka: ug/l"]
    )
    without = _page(["Názov: Faktor K", "Výsledok: 0,99", "Kód: FKQ", "Jednotka: ug/l"])
    assert verifier.kv_block(evidence, with_dupe) is None
    assert verifier.kv_block(evidence, without) is not None


def test_kv_block_single_line_gives_none():
    """A single key/value line gives ``None`` (needs at least two)."""
    page = _page(["Výsledok: 0,99 ug/l"])
    evidence = "Výsledok: 0,99 ug/l"
    assert verifier.kv_block(evidence, page) is None


def test_kv_block_none_evidence():
    """Passing ``None`` as evidence returns ``None``."""
    assert verifier.kv_block(None, "some page") is None


def test_kv_block_none_page():
    """Passing ``None`` as page returns ``None``."""
    assert verifier.kv_block("Názov: Faktor K\nVýsledok: 0,99 ug/l", None) is None


def test_kv_block_empty_evidence():
    """An empty string as evidence returns ``None``."""
    assert verifier.kv_block("", "some page") is None


def test_kv_block_finds_lines_left_out():
    """Lines in between may be left out (no blank, no non-kv line)."""
    page = _page(
        [
            "Názov: Faktor K",
            "Skratka: FKQ",
            "Výsledok: 0,99 ug/l",
        ]
    )
    evidence = "Názov: Faktor K\nVýsledok: 0,99 ug/l"
    result = verifier.kv_block(evidence, page)
    assert result is not None


def test_kv_block_with_date_value():
    """A block where a value holds a date is found."""
    page = _page(
        [
            "Dátum uvoľnenia: 3.5.2027 14:11:55",
            "Výsledok: 0,99 ug/l",
        ]
    )
    evidence = "Dátum uvoľnenia: 3.5.2027 14:11:55\nVýsledok: 0,99 ug/l"
    result = verifier.kv_block(evidence, page)
    assert result is not None

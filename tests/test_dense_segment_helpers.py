"""Parametrised table tests for the density-split helpers of ``llm_extract_call``.

Synthetic data only: invented labels, values and dates (2027+); no real names.
"""

from __future__ import annotations

import pytest

from oncofiles.curated import llm_extract_call as xcall

# ── result_like ───────────────────────────────────────────────────────────

_RESULT_LIKE_CASES = (
    # (input, expected, label)
    ("HGB 135 g/l", True, "label plus value"),
    ("S-Faktor Q 4,20 1,0-5,0", True, "label with range"),
    ("CRP 8 mg/l", True, "simple result"),
    ("Leukocyty 7,2 x 10^9/l", True, "scientific notation"),
    ("Odber: 5.3.2027 07:40", False, "date-only line"),
    ("Datum: 12.11.2031", False, "date-only line without value"),
    ("A B C D E", False, "letters only"),
    ("Nemocnica sv. Michala", False, "Slovak letters only"),
    ("135 420 8", False, "digits only (no letters)"),
    ("07:40", False, "time-only line"),
    ("Čas odberu: 08:15", False, "time label only"),
    ("bez zmeny", False, "Slovak phrase no digits"),
    ("Hemoglobin normalny", False, "letters only Slovak"),
)


@pytest.mark.parametrize("segment,expected,label", _RESULT_LIKE_CASES)
def test_result_like(segment: str, expected: bool, label: str) -> None:
    """A segment that has both a letter and a digit (after dates/times removed) is result-like."""
    assert xcall.result_like(segment) == expected, f"result_like({segment!r}): {label}"


# ── segment_spans ─────────────────────────────────────────────────────────
# The cut point is i+1 where ch == ";", so the semicolon char itself is
# included in the preceding segment.  The comma rule matches ", " (comma +
# space) before a letter; decimal commas without trailing space are not cut.

_SPAN_CASES = (
    # (input, commas, expected_spans, label)
    ("HGB 135 g/l; CRP 8 mg/l", True, [(0, 12), (12, 23)], "semicolon cut"),
    ("A 1; B 2; C 3", True, [(0, 4), (4, 9), (9, 13)], "multiple semicolons"),
    ("Slezina bez zmeny", True, [(0, 17)], "no separator → single span"),
    ("HGB 135, CRP 8", True, [(0, 9), (9, 14)], "comma before label"),
    ("Hodnota 12,5", True, [(0, 12)], "decimal comma no cut"),
    ("Hodnota 12,5 a CRP", True, [(0, 18)], "decimal comma + label cut"),
    ("Hodnota 12,5 CRP", True, [(0, 16)], "no space after decimal comma"),
    ("HGB 135 g/l; CRP 8 mg/l", False, [(0, 12), (12, 23)], "commas=False no comma cut"),
    ("A 1; B 2", False, [(0, 4), (4, 8)], "commas=False still cuts semicolons"),
    ("HGB (135 g/l); CRP 8", True, [(0, 14), (14, 20)], "semicolon outside brackets"),
    ("HGB [135 g/l]; CRP 8", True, [(0, 14), (14, 20)], "square brackets outside"),
    ("(nevyvážene)", True, [(0, 12)], "unbalanced brackets → depth zero"),
    ("HGB 135 (", True, [(0, 9)], "unbalanced open bracket"),
    ("CRP 8 )", True, [(0, 7)], "unbalanced close bracket"),
    ("A 1; (B 2)", True, [(0, 4), (4, 10)], "semicolon outside, bracket inside"),
    ("HGB 135 g/l; CRP 8 mg/l; WBC 4", True, [(0, 12), (12, 24), (24, 30)], "three segments"),
    ("", True, [(0, 0)], "empty string → single empty span"),
)


@pytest.mark.parametrize("line,commas,expected_spans,label", _SPAN_CASES)
def test_segment_spans(
    line: str, commas: bool, expected_spans: list[tuple[int, int]], label: str
) -> None:
    """Spans tile the whole line; concatenation equals input."""
    spans = xcall.segment_spans(line, commas=commas)
    # Verify tiling: concatenation of substrings equals the input line
    reconstructed = "".join(line[a:b] for a, b in spans)
    assert reconstructed == line, f"{label}: tiling failed for {line!r}"
    # Verify expected spans match (order and count)
    assert spans == expected_spans, f"{label}: {spans!r} != {expected_spans!r}"


# ── count_result_segments ─────────────────────────────────────────────────

_MULTI_LINE_TEXTS = (
    # (text, commas, expected_count, label)
    (
        "HGB 135 g/l\nCRP 8 mg/l\nLeukocyty 7,2 x 10^9/l",
        True,
        3,
        "three result lines",
    ),
    (
        "Odber: 5.3.2027 07:40\nHGB 135 g/l\nCRP 8 mg/l",
        True,
        2,
        "date line + two results",
    ),
    (
        "A 1; B 2\nC 3; D 4\nE 5",
        True,
        5,
        "semicolon lines + one result line",
    ),
)


@pytest.mark.parametrize("text,commas,expected_count,label", _MULTI_LINE_TEXTS)
def test_count_result_segments(text: str, commas: bool, expected_count: int, label: str) -> None:
    """Hand counts on small multi-line texts."""
    assert xcall.count_result_segments(text, commas=commas) == expected_count, (
        f"{label}: {expected_count} != {xcall.count_result_segments(text, commas=commas)}"
    )


# ── _label_prefix ────────────────────────────────────────────────────────
# ``first_end`` is the end of the first segment; the function slices
# ``line[: min(first_end, _PREFIX_MAX_CHARS + 1)]`` and searches for a
# colon inside that slice.

_PREFIX_CASES = (
    # (line, first_end, expected_prefix, label)
    ("Biochémia: HGB 135", 16, "Biochémia", "label before colon"),
    ("labor. 9.9.2027: CRP 8", 16, "labor. 9.9.2027", "dated label prefix"),
    ("Hodnota: 135 g/l", 8, "Hodnota", "simple label"),
    ("A B C D E: 42", 10, "A B C D E", "multi-word label"),
    ("HGB 135 g/l", 14, None, "no colon → None"),
    ("HGB 135 g/l: CRP 8", 4, None, "prefix itself is result-like → None"),
    (
        "A B C D E F G H I J K L M N O P Q R S T U V W X Y Z 1234567890 "
        "A B C D E F G H I J K L M N O P Q R S T U V W X Y Z: 42",
        160,
        None,
        "prefix over _PREFIX_MAX_CHARS → None",
    ),
    ("Hodnota: ", 8, "Hodnota", "colon at end of segment"),
)


@pytest.mark.parametrize("line,first_end,expected_prefix,label", _PREFIX_CASES)
def test_label_prefix(line: str, first_end: int, expected_prefix: str | None, label: str) -> None:
    """Prefix is text before the first colon of the first segment."""
    result = xcall._label_prefix(line, first_end)
    assert result == expected_prefix, f"{label}: {result!r} != {expected_prefix!r}"

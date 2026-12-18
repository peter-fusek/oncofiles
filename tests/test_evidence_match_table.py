"""Boundary table for ``verifier.evidence_match`` (exact / table_row / kv_block /
None), ``table_ws`` and ``table_rows`` (#812, #1248).

Tests the three match types returned by ``evidence_match(evidence, page_text,
kv=False|True)`` and the helpers ``table_ws`` / ``table_rows`` directly,
without going through ``verify``.  Complements
``tests/test_812_table_evidence.py`` (which exercises the full ``verify``
pipeline) by focusing on the matching logic itself.

Everything here is invented (2027+).
"""

from __future__ import annotations

import pytest

from oncofiles.curated import verifier

# ── synthetic pages used across tests ───────────────────────────────────────

_SIMPLE_PAGE = "\n".join([
    "Odber: 12.3.2027",
    "",
    "| Parameter | Výsledok | Jednotka |",
    "|---|---|---|",
    "| Glukóza | 5.2 | mmol/l |",
])  # fmt: skip

_TABLE_PAGE = "\n".join([
    "| Parameter | Výsledok | Jednotka | Ref. rozsah |",
    "|---|---|---|---|",
    "| Glukóza | 5.2 | mmol/l | 3.9 - 6.1 |",
    "| Cholesterol | 5.8 | mmol/l | < 5.2 |",
    "| HGB | 135 | g/l | 120 - 160 |",
])  # fmt: skip

_WRAPPED_PAGE = "\n".join(
    [
        "| Parameter | Výsledok | Jednotka |",
        "|---|---|---|",
        "| Hemoglobín (venózna",
        "krv) | 135 | g/l |",
    ]
)  # fmt: skip

_KV_PAGE = "\n".join([
    "Diagnóza: rakovina prsného tkaniva",
    "Stádium: T2 N1 M0",
    "",
    "Liečba: chemoterapia",
    "Plán: cyklus 6x",
])  # fmt: skip

_KV_BLOCK_PAGE = "\n".join([
    "Diagnóza: rakovina prsného tkaniva",
    "Stádium: T2 N1 M0",
])  # fmt: skip

_MULTI_ROW_PAGE = "\n".join([
    "| Parameter | Výsledok | Jednotka |",
    "|---|---|---|",
    "| Glukóza | 5.2 | mmol/l |",
    "| Cholesterol | 5.8 | mmol/l |",
])  # fmt: skip

_NUMBER_BOUNDARY_PAGE = "\n".join([
    "| Parameter | Výsledok | Jednotka |",
    "|---|---|---|",
    "| HGB | 1350 | g/l |",
])  # fmt: skip

_NUMBER_BOUNDARY_PAGE2 = "\n".join([
    "| Parameter | Výsledok | Jednotka |",
    "|---|---|---|",
    "| HGB | 135,5 | g/l |",
])  # fmt: skip

_NO_TABLE_PAGE = "Odber: 12.3.2027\nGlukóza je 5.2 mmol/l"

_BR_PAGE = "\n".join([
    "| Parameter | Výsledok | Jednotka |",
    "|---|---|---|",
    "| Hemoglobín<br>(venózna krv) | 135 | g/l |",
])  # fmt: skip

# ── parameterized boundary table: (evidence, page_text, kv, expected) ───────

_MATCH_CASES = [
    # 1. table_row: plain text evidence (no pipes) matches a page row after
    #    table_ws normalises the page (pipes → spaces on both sides)
    ("Glukóza 5.2 mmol/l", _SIMPLE_PAGE, False, "table_row"),
    # 2. table_row: extra whitespace normalised away (no pipes in evidence)
    ("Glukóza   5.2   mmol/l", _SIMPLE_PAGE, False, "table_row"),
    # 3. exact match: evidence WITH pipes normalises to the same string as the
    #    page row after ws() (pipes → spaces on both sides)
    ("| Glukóza | 5.2 | mmol/l |", _TABLE_PAGE, False, "exact"),
    # 4. table_row: no pipes in evidence but page has them (ws normalises
    #    both sides identically, but pipes remain in the page text)
    ("Cholesterol 5.8 mmol/l", _TABLE_PAGE, False, "table_row"),
    # 6. None: empty evidence
    ("", _TABLE_PAGE, False, None),
    # 7. None: evidence not on page at all
    ("Neznámy parameter 999", _TABLE_PAGE, False, None),
    # 8. table_row: <br> inside a cell treated as whitespace
    ("Hemoglobín (venózna krv) 135 g/l", _BR_PAGE, False, "table_row"),
    # 9. exact match: evidence WITH pipes normalises to a string with pipes,
    #    which matches the page line (pipes remain in both after ws())
    ("| Hemoglobín (venózna krv) | 135 | g/l |", _WRAPPED_PAGE, False, "exact"),
    # 10. None: cross-row quote (joins two rows)
    ("Glukóza 5.2 mmol/l Cholesterol 5.8", _MULTI_ROW_PAGE, False, None),
    # 11. None: cross-row quote with pipes
    ("| Glukóza | 5.2 | mmol/l | Cholesterol 5.8", _MULTI_ROW_PAGE, False, None),
    # 12. table_row: line wrapping without "|" stays in one row
    ("Hemoglobín (venózna krv) 135 g/l", _WRAPPED_PAGE, False, "table_row"),
    # 13. None: number boundary — HGB 135 not in "HGB 1350"
    ("HGB 135", _NUMBER_BOUNDARY_PAGE, False, None),
    # 14. None: number boundary — HGB 135 not in "HGB 135,5"
    ("HGB 135", _NUMBER_BOUNDARY_PAGE2, False, None),
    # 15. table_row: HGB 135 g/l is a partial row (missing ref range)
    ("HGB 135 g/l", _TABLE_PAGE, False, "table_row"),
    # 16. kv_block: key/value lines in one block (kv=True)
    ("Diagnóza: rakovina prsného tkaniva\nStádium: T2 N1 M0", _KV_BLOCK_PAGE, True, "kv_block"),
    # 17. exact: kv=False never returns kv_block; plain text (no pipes)
    #    matches the page exactly (ws normalises both sides identically)
    ("Diagnóza: rakovina prsného tkaniva\nStádium: T2 N1 M0", _KV_BLOCK_PAGE, False, "exact"),
    # 18. None: key/value spanning two blocks separated by blank line
    ("Diagnóza: rakovina prsného tkaniva\nLiečba: chemoterapia", _KV_PAGE, True, None),
    # 19. None: repeated key means two records → None for kv_block
    (
        "Diagnóza: rakovina prsného tkaniva\nDiagnóza: metastázy",
        "\n".join(
            [
                "Diagnóza: rakovina prsného tkaniva",
                "",
                "Diagnóza: metastázy",
            ]
        ),
        True,
        None,
    ),
    # 20. exact: non-table page, plain text match
    ("Glukóza je 5.2 mmol/l", _NO_TABLE_PAGE, False, "exact"),
    # 21. None: non-table page, evidence not found
    ("Cholesterol 5.8", _NO_TABLE_PAGE, False, None),
    # 22. table_row: rule line (|---|) treated as whitespace, skipped
    ("Glukóza 5.2 mmol/l", _TABLE_PAGE, False, "table_row"),
    # 23. exact: whitespace-only evidence → None
    ("   ", _TABLE_PAGE, False, None),
    # 24. table_row: partial row quote (subset of cells)
    ("Glukóza 5.2", _TABLE_PAGE, False, "table_row"),
    # 25. None: cross-row with pipes (header + data row)
    ("Výsledok | Glukóza | 5.2", _TABLE_PAGE, False, None),
]


@pytest.mark.parametrize(
    ("evidence", "page_text", "kv", "expected"),
    _MATCH_CASES,
    ids=[f"case{i}" for i in range(len(_MATCH_CASES))],
)
def test_evidence_match_boundary_table(evidence, page_text, kv, expected):
    """20+ boundary cases for evidence_match: exact / table_row / kv_block / None."""
    result = verifier.evidence_match(evidence, page_text, kv=kv)
    short_page = page_text.split("\n")[1][:40] if page_text else None
    assert result == expected, (evidence[:60], short_page, kv, result)


# ── table_ws boundary cases ────────────────────────────────────────────────

_TABLE_WS_CASES = [
    # 1. pipes become spaces
    ("| Glukóza | 5.2 | mmol/l |", "Glukóza 5.2 mmol/l"),
    # 2. <br> becomes space
    ("Hemoglobín<br>(venózna krv) 135", "Hemoglobín (venózna krv) 135"),
    # 3. rule lines removed entirely
    ("|---|", ""),
    # 4. mixed: pipes + <br> + rule line
    ("| Hemoglobín (venózna\nkrv) | 135 |", "Hemoglobín (venózna krv) 135"),
    # 5. None input → empty string
    (None, ""),
    # 6. extra whitespace normalised
    ("|   Glukóza   |   5.2   |", "Glukóza 5.2"),
    # 7. no pipes, plain text unchanged (whitespace-normalised)
    ("Glukóza 5.2 mmol/l", "Glukóza 5.2 mmol/l"),
    # 8. <br/> self-closing tag
    ("A<br/>B", "A B"),
]


@pytest.mark.parametrize(
    ("input_text", "expected"),
    _TABLE_WS_CASES,
)
def test_table_ws_boundary_cases(input_text, expected):
    """table_ws normalises pipes, <br>, rule lines as whitespace."""
    assert verifier.table_ws(input_text) == expected


# ── table_rows boundary cases ───────────────────────────────────────────────

_TABLE_ROWS_CASES = [
    # 1. simple table: header + data rows
    (
        _TABLE_PAGE,
        [
            "Parameter Výsledok Jednotka Ref. rozsah",
            "Glukóza 5.2 mmol/l 3.9 - 6.1",
            "Cholesterol 5.8 mmol/l < 5.2",
            "HGB 135 g/l 120 - 160",
        ],
    ),
    # 2. wrapped cells: continuation lines without "|" belong to the row
    (_WRAPPED_PAGE, ["Parameter Výsledok Jednotka", "Hemoglobín (venózna krv) 135 g/l"]),
    # 3. no table → empty list
    (_NO_TABLE_PAGE, []),
    # 4. None input → empty list
    (None, []),
]


@pytest.mark.parametrize(
    ("page_text", "expected"),
    _TABLE_ROWS_CASES,
)
def test_table_rows_boundary_cases(page_text, expected):
    """table_rows returns one table_ws string per markdown row."""
    assert verifier.table_rows(page_text) == expected


# ── property-style checks ───────────────────────────────────────────────────


def test_table_ws_is_idempotent():
    """Applying table_ws twice yields the same result as once."""
    samples = [
        "| Glukóza | 5.2 | mmol/l |",
        "Hemoglobín<br>(venózna krv) 135 g/l",
        "|---|:--:|\n| a | b | c |",
        "plain text with  extra   spaces",
        None,
        "",
    ]
    for s in samples:
        assert verifier.table_ws(verifier.table_ws(s)) == verifier.table_ws(s), (s,)


def _ws(text: str) -> str:
    return " ".join(text.split())


def test_exact_never_weaker_than_table_row():
    """When the whitespace-normalised evidence is printed verbatim inside one
    line of the page, on word boundaries, the result is ``exact``, never
    ``table_row``."""
    samples = [
        ("Glukóza je 5.2 mmol/l", _NO_TABLE_PAGE),
        ("Glukóza   je  5.2 mmol/l", _NO_TABLE_PAGE),
        ("| Glukóza | 5.2 | mmol/l |", _TABLE_PAGE),
        ("| HGB | 135 | g/l | 120 - 160 |", _TABLE_PAGE),
        ("Odber: 12.3.2027", _SIMPLE_PAGE),
    ]
    for evidence, page_text in samples:
        quote = _ws(evidence)
        assert any(f" {quote} " in f" {_ws(line)} " for line in page_text.split("\n")), (
            "sample must be printed verbatim",
            evidence,
        )
        assert verifier.evidence_match(evidence, page_text, kv=False) == "exact", evidence


def test_kv_false_never_returns_kv_block():
    """With kv=False, evidence_match never returns 'kv_block'."""
    samples = [
        ("Diagnóza: rakovina prsného tkaniva\nStádium: T2 N1 M0", _KV_BLOCK_PAGE),
        ("Diagnóza: rakovina prsného tkaniva\nLiečba: chemoterapia", _KV_PAGE),
        ("Glukóza 5.2 mmol/l", _TABLE_PAGE),
    ]
    for evidence, page_text in samples:
        result = verifier.evidence_match(evidence, page_text, kv=False)
        assert result != "kv_block", (evidence[:40], page_text.split("\n")[0][:30])


def test_cross_row_quote_gives_none_on_both_paths():
    """A quote spanning two table rows gives None on both exact and table paths."""
    cross_evidence = "Glukóza 5.2 mmol/l Cholesterol 5.8"
    exact_result = verifier.evidence_match(cross_evidence, _MULTI_ROW_PAGE, kv=False)
    assert exact_result is None, (cross_evidence, exact_result)


def test_number_boundary_holds():
    """HGB 135 is not found in HGB 1350 or HGB 135,5."""
    for page in (_NUMBER_BOUNDARY_PAGE, _NUMBER_BOUNDARY_PAGE2):
        result = verifier.evidence_match("HGB 135", page, kv=False)
        assert result is None, (page.split("\n")[2], result)


def test_repeated_key_gives_none_for_kv_block():
    """A repeated key means two records, so kv_block returns None."""
    page = "\n".join([
        "Diagnóza: rakovina prsného tkaniva",
        "",
        "Diagnóza: metastázy",
    ])  # fmt: skip
    evidence = "Diagnóza: rakovina prsného tkaniva\nDiagnóza: metastázy"
    result = verifier.evidence_match(evidence, page, kv=True)
    assert result is None, (evidence[:40], result)


def test_blank_line_spans_give_none():
    """A key/value quote spanning two blocks separated by a blank line gives None."""
    evidence = "Diagnóza: rakovina prsného tkaniva\nLiečba: chemoterapia"
    result = verifier.evidence_match(evidence, _KV_PAGE, kv=True)
    assert result is None, (evidence[:40], result)


def test_empty_or_none_evidence_returns_none():
    """Empty or None evidence always returns None."""
    for ev in ("", None):
        result = verifier.evidence_match(ev, _TABLE_PAGE)
        assert result is None, (ev,)


def test_empty_or_none_page_returns_none():
    """None page_text always returns None regardless of evidence."""
    result = verifier.evidence_match("Glukóza 5.2", None)
    assert result is None

"""Parametrised table tests for ``split_page_text`` and ``_is_heading`` (#773).

Synthetic data only: invented labels, values and dates (2027+); no real names.
"""

from __future__ import annotations

import pytest

from oncofiles.curated.llm_extract_call import _is_heading, split_page_text

# ── _is_heading table ─────────────────────────────────────────────────────

_HEADING_CASES = (
    # (input, expected, description)
    ("# Úvod", True, "markdown heading"),
    ("## Laboratórne výsledky", True, "markdown sub-heading"),
    ("### Poznámka lekára", True, "markdown third-level heading"),
    ("Dátum odberu:", True, "colon-ending line"),
    ("Výsledky:", True, "short colon line"),
    ("Pacient:", True, "label with colon"),
    ("LAB", True, "short all-caps (3 letters)"),
    ("VÝSLEDKY", True, "all-caps phrase (10 letters)"),
    ("KRV", True, "three-letter all-caps acronym"),
    ("SLEZINA BEZ ZMENY", True, "all-caps sentence (≥3 letters)"),
    ("Mierne zvýšený C-reaktívny proteín", False, "result line with mixed case"),
    ("", False, "empty string"),
    ("   ", False, "whitespace-only line"),
    ("Patient has normal blood pressure", False, "normal sentence"),
    ("AB", False, "all-caps but fewer than 3 letters"),
    ("A B C", True, "all-caps words: letters count = 3, all upper → True"),
    ("# " + "A" * 61, False, "markdown heading too long (>60 chars)"),
    ("A" * 61, False, "all-caps line too long (>60 chars)"),
    ("Niekto povedal: 'Ahoj!'", False, "sentence with lowercase"),
)


@pytest.mark.parametrize("line,expected,description", _HEADING_CASES)
def test_is_heading_table(line: str, expected: bool, description: str) -> None:
    """Verify ``_is_heading`` against a table of synthetic inputs."""
    assert _is_heading(line) is expected, f"failed for {description!r}: {line!r}"


# ── split_page_text: short pages return None ──────────────────────────────

_SHORT_PAGES = (
    ("", None, "empty string"),
    ("   ", None, "whitespace-only"),
    ("Jedna línia", None, "single non-empty line"),
    ("   \n   ", None, "only whitespace lines"),
)


@pytest.mark.parametrize("text,expected,description", _SHORT_PAGES)
def test_split_page_text_short(
    text: str, expected: tuple[str, str] | None, description: str
) -> None:
    """Pages with fewer than 2 filled lines return None."""
    assert split_page_text(text) is expected, f"failed for {description!r}"


# ── rejoin invariant ──────────────────────────────────────────────────────

_REJOIN_CASES = (
    # Two-line pages that should split
    ("Prvá línia\nDruhá línia", "two filled lines"),
    ("Záhlavie:\nVýsledky:", "two colon lines"),
    ("# Hlavička\nObsah stránky", "heading + body"),
    ("Odber: 5.3.2027\nS-Faktor Q 4,20 1,0-5,0", "lab page two lines"),
    ("Line A\n\nLine C", "with blank middle line"),
    ("A\nB\nC\nD", "four lines"),
    (
        "1. riadok\n2. riadok\n3. riadok\n4. riadok\n5. riadok",
        "five lines",
    ),
    ("# Úvod\nČasť 1\nČasť 2\nZáver", "heading + body"),
    ("Hlavička:\n\nObsah\n\nZáver", "multiple blanks"),
    ("A1 B2\nC3 D4\nE5 F6", "three data lines"),
)


@pytest.mark.parametrize("text,description", _REJOIN_CASES)
def test_split_rejoin_invariant(text: str, description: str) -> None:
    """Rejoining the two chunks with ``\\n`` always gives back exactly the input."""
    result = split_page_text(text)
    assert result is not None, f"expected a split for {description!r}"
    chunk1, chunk2 = result
    assert "\n".join((chunk1, chunk2)) == text, (
        f"rejoin invariant failed for {description!r}: "
        f"input={text!r}, rejoin={repr(chr(10).join((chunk1, chunk2)))!r}"
    )


# ── cut never inside a line ───────────────────────────────────────────────

_CUT_BOUNDARY_CASES = (
    ("Prvá línia\nDruhá línia\nTretia línia", "three lines"),
    ("A\nB\nC\nD\nE\nF", "six lines"),
    ("1\n2\n3\n4\n5\n6\n7\n8", "eight lines"),
    ("# Hlavička\nČasť 1\nČasť 2\nZáver", "heading + body"),
    ("Hlavička:\n\nObsah\n\nZáver", "multiple blanks"),
    (
        "Line 1\nLine 2\nLine 3\nLine 4\nLine 5\nLine 6\nLine 7",
        "seven lines",
    ),
)


@pytest.mark.parametrize("text,description", _CUT_BOUNDARY_CASES)
def test_cut_on_line_boundary(text: str, description: str) -> None:
    """The cut never falls inside a line: chunk boundaries align with ``\\n``.

    The function returns ``"\\n".join(lines[:best])`` and
    ``"\\n".join(lines[best:])``, so the cut is always at a line boundary.
    We verify that ``chunk2`` starts with a complete original line (no partial
    prefix).
    """
    result = split_page_text(text)
    assert result is not None, f"expected a split for {description!r}"
    chunk1, _chunk2 = result
    lines = text.split("\n")
    k = len(chunk1.split("\n"))
    assert chunk1 == "\n".join(lines[:k]), f"cut falls inside a line for {description!r}"


# ── blank-line preference near middle ─────────────────────────────────────
# Lines of equal length; the blank line sits inside the 30-70 % window but
# NOT at the exact middle, so the plain closest-to-middle boundary differs
# from the preferred cut right after the blank line.

_ROW = "Výsledok riadok 2027"


def _page_with_blank_at(index: int, count: int = 10) -> str:
    lines = [f"{_ROW} {i}" for i in range(count)]
    lines.insert(index, "")
    return "\n".join(lines)


_BLANK_PREFERENCE_CASES = (
    (4, "blank before the middle"),
    (6, "blank after the middle"),
)


@pytest.mark.parametrize("blank_index,description", _BLANK_PREFERENCE_CASES)
def test_blank_line_near_middle_preferred(blank_index: int, description: str) -> None:
    """The cut falls right after a blank line in the 30-70 % window, even
    when another line boundary is closer to the middle."""
    text = _page_with_blank_at(blank_index)
    lines = text.split("\n")
    result = split_page_text(text)
    assert result is not None, f"expected a split for {description!r}"
    chunk1, chunk2 = result
    assert chunk1 == "\n".join(lines[: blank_index + 1]), description
    assert chunk2 == "\n".join(lines[blank_index + 1 :]), description


# ── heading starts second chunk near middle ───────────────────────────────

_HEADING_START_CASES = (("A\nB\n# Zaver\nD", "heading in second half"),)


@pytest.mark.parametrize("text,description", _HEADING_START_CASES)
def test_heading_starts_second_chunk(text: str, description: str) -> None:
    """A heading line near the middle starts the second chunk."""
    result = split_page_text(text)
    assert result is not None, f"expected a split for {description!r}"
    _chunk1, chunk2 = result
    first_line_of_chunk2 = chunk2.split("\n")[0].strip()
    assert _is_heading(first_line_of_chunk2), (
        f"heading does not start second chunk for {description!r}: "
        f"chunk2 starts with {first_line_of_chunk2!r}"
    )


# ── both chunks non-empty ─────────────────────────────────────────────────

_NON_EMPTY_CASES = (
    ("A\nB", "two lines"),
    ("1\n2\n3\n4", "four lines"),
    ("# Hlavička\nObsah\nZáver", "three lines with heading"),
    ("A\nB\nC\nD\nE\nF", "six lines"),
)


@pytest.mark.parametrize("text,description", _NON_EMPTY_CASES)
def test_both_chunks_non_empty(text: str, description: str) -> None:
    """Both chunks after a split are non-empty."""
    result = split_page_text(text)
    assert result is not None, f"expected a split for {description!r}"
    chunk1, chunk2 = result
    assert len(chunk1) > 0 and len(chunk2) > 0, (
        f"one chunk is empty for {description!r}: chunk1={chunk1!r}, chunk2={chunk2!r}"
    )


# ── Slovak synthetic lab page (40 lines, dated 2027) ──────────────────────

_SLOVAK_PAGE = (
    "Nemocnica Svätá Katarína, Bratislava\n"
    "Oddelenie laboratórnej medicíny\n"
    "\n"
    "Dátum odberu: 12.3.2027\n"
    "Pacient: Testová Jana\n"
    "\n"
    "Biochémia:\n"
    "Glukóza (nalačno): 5,2 mmol/l  3,9-6,1\n"
    "Močovina: 4,8 mmol/l  2,5-7,5\n"
    "Kreatinín: 89 µmol/l  62-106\n"
    "Kyselina močová: 320 µmol/l  150-420\n"
    "AST (AcK): 28 U/l  10-40\n"
    "ALT (AcK): 32 U/l  7-56\n"
    "GGT: 45 U/l  8-61\n"
    "ALP: 95 U/l  40-130\n"
    "\n"
    "Krvný obraz:\n"
    "Hemoglobín: 148 g/l  130-175\n"
    "Erytrocyty: 4,9 x 10^12/l  4,5-5,5\n"
    "Leukocyty: 6,8 x 10^9/l  4,0-10,0\n"
    "Trombocyty: 245 x 10^9/l  150-400\n"
    "MCV: 89 fl  80-100\n"
    "MCH: 30,2 pg  27-34\n"
    "MCHC: 339 g/l  320-360\n"
    "Erytrocytová sedimentácia: 8 mm/h  <15\n"
    "\n"
    "Zápalové markery:\n"
    "C-reaktívny proteín: 3,2 mg/l  <5,0\n"
    "Ferritín: 120 µg/l  30-300\n"
    "\n"
    "Elektrolyty:\n"
    "Nátrium: 140 mmol/l  136-145\n"
    "Draslík: 4,2 mmol/l  3,5-5,0\n"
    "Chloridy: 102 mmol/l  98-107\n"
    "Vápnik: 2,35 mmol/l  2,15-2,55\n"
    "Horčík: 0,82 mmol/l  0,70-1,00\n"
    "\n"
    "Záver: Všetky hodnoty v normálnych rozmedziach.\n"
    "Lekár: MUDr. Vymyslená Eva\n"
)


def test_slovak_lab_page_40_lines() -> None:
    """A 40-line Slovak synthetic lab page dated 2027 splits correctly."""
    result = split_page_text(_SLOVAK_PAGE)
    assert result is not None, "expected a split for the 40-line Slovak page"
    chunk1, chunk2 = result

    # Both chunks are non-empty
    assert len(chunk1) > 0 and len(chunk2) > 0, (
        f"one chunk is empty: chunk1={chunk1!r}, chunk2={chunk2!r}"
    )

    # Rejoin invariant holds
    assert "\n".join((chunk1, chunk2)) == _SLOVAK_PAGE, (
        "rejoin invariant failed for the Slovak page"
    )

    # The cut does not fall inside a line: chunk1 is exactly the first k lines.
    lines = _SLOVAK_PAGE.split("\n")
    k = len(chunk1.split("\n"))
    assert chunk1 == "\n".join(lines[:k]), "cut falls inside a line on the Slovak page"

    # The Slovak page has 40 lines; verify the count
    line_count = len(_SLOVAK_PAGE.split("\n"))
    assert line_count == 40, f"expected 40 lines, got {line_count}"

    # Verify the page contains Slovak text and a 2027 date
    assert "2027" in _SLOVAK_PAGE, "page must contain a 2027 date"
    assert any(c.isalpha() and ord(c) > 127 for c in _SLOVAK_PAGE), (
        "page must contain Slovak characters"
    )


# ── edge: cut preference with heading in preferred window ─────────────────

_HEADING_WINDOW_CASES = (
    # A page where a heading falls in the 30-70% window → chunk2 starts with it
    (
        "Úvodné poznámky\nĎalší text\n# Laboratórne výsledky\nVýsledok 1\nVýsledok 2",
        "heading in preferred window",
    ),
)


@pytest.mark.parametrize("text,description", _HEADING_WINDOW_CASES)
def test_heading_in_preferred_window(text: str, description: str) -> None:
    """A heading in the 30-70% window starts the second chunk."""
    result = split_page_text(text)
    assert result is not None, f"expected a split for {description!r}"
    _chunk1, chunk2 = result
    first_line = chunk2.split("\n")[0].strip()
    assert _is_heading(first_line), (
        f"heading should start chunk2 for {description!r}: got {first_line!r}"
    )

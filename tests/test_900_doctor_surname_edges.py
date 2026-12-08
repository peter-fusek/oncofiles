"""#900: edge cases for doctor_surname() and has_title().

Synthetic data only: invented names (Jana Vymyslená, Eva Smyšlená-Nová),
invented institutions and dates.  Does NOT import from the existing test file;
it only tests src/oncofiles/curated/naming.py directly.

Cases that look wrong are pinned to current behaviour and listed under
"Possible bugs" in the PR body — src/ is never changed.
"""

from __future__ import annotations

import pytest

from oncofiles.curated.naming import doctor_surname, has_title

# ── 1. Several titles before and after the name (mixed case, dots/spaces) ──


@pytest.mark.parametrize(
    ("printed", "surname"),
    [
        # Multiple spaced titles before + after (dots separate words, each title
        # is checked individually; no iterative stripping → no camel split)
        ("MUDr. Mgr. Ing. Jana Kováčová, PhD., CSc.", "Kováčová"),
        ("prim. doc. prof. MUDr. Jana Nováková, Ph.D.", "Nováková"),
        # Fully glued titles: iterative stripping removes multiple prefixes,
        # then _split_camel IS called on the remainder → correct surname.
        ("MUDrMgrIngJanaKováčová", "Kováčová"),
        ("MUDr. MgrIngJanaNováková, CSc.", "Nováková"),
        ("Mgr. MUDr. Jana Svobodová, Ph.D., MPH", "Svobodová"),
        # Dot-separated: each word checked individually, no iterative stripping
        # on "JanaČerná" → no camel split (Possible bug: mixed-case name stuck)
        ("prim.doc.MUDr.JanaČerná,MBA", "JanaČerná"),
    ],
)
def test_doctor_surname_multi_titles(printed, surname):
    assert doctor_surname(printed) == surname


# ── 2. Glued mixed-case titles vs ALL-CAPS surname starting with title letters ──


@pytest.mark.parametrize(
    ("printed", "surname"),
    [
        # Dot-separated: each word checked individually, no iterative stripping
        # on "JanaKováčová" → no camel split (Possible bug: mixed-case name stuck)
        ("MUDr.Mgr.JanaKováčová", "JanaKováčová"),
        # Fully glued: iterative stripping → _split_camel called → correct.
        ("MUDrMgrJanaSvobodová", "Svobodová"),
        # ALL-CAPS surname that starts with title letters: must NOT be cut
        ("DRAHOS", "DRAHOS"),  # starts with "Dr" but all-caps → not a title
        ("DRAHOŠ", "DRAHOŠ"),  # Slovak diacritic variant
        ("PROCHÁZKA", "PROCHÁZKA"),  # starts with "Prof" letters, all-caps
        ("MUDROVÁ", "MUDROVÁ"),  # all-caps, starts with "MUDr"
        ("MgrKOVÁČOVÁ", "KOVÁČOVÁ"),  # glued "Mgr" stripped, all-caps stays
        ("MUDrKOVÁČ", "KOVÁČ"),  # glued "MUDr" stripped, all-caps stays
    ],
)
def test_doctor_surname_glued_vs_allcaps(printed, surname):
    assert doctor_surname(printed) == surname


# ── 3. 'Surname, Given' form ──


@pytest.mark.parametrize(
    ("printed", "surname"),
    [
        ("Kováčová, Jana", "Kováčová"),
        ("Nováková, Eva", "Nováková"),
        ("Svobodová, Jana MUDr.", "Svobodová"),  # title after surname comma form
        ("Černá, Jana (MUDr.)", "Černá"),  # parenthetical title
        ("PROCHÁZKA, Jana", "PROCHÁZKA"),  # all-caps surname in comma form
        ("Kováčová, Jana MUDr. Mgr., PhD.", "Kováčová"),
    ],
)
def test_doctor_surname_comma_form(printed, surname):
    assert doctor_surname(printed) == surname


# ── 4. Hyphenated surname staying one token ──


@pytest.mark.parametrize(
    ("printed", "surname"),
    [
        ("MUDr. Jana Nová-Kováčová", "Nová-Kováčová"),
        ("Jana Nová-Kováčová, PhD.", "Nová-Kováčová"),
        # Dot-separated: no iterative stripping on "JanaSmyšlená-Nová" →
        # no camel split (Possible bug: mixed-case name stuck)
        ("MUDr.Mgr.JanaSmyšlená-Nová", "JanaSmyšlená-Nová"),
        ("Svobodová-Černá, Jana", "Svobodová-Černá"),
        ("MUDr. Mgr. Jana Svobodová-PROCHÁZKOVÁ", "Svobodová-PROCHÁZKOVÁ"),  # all-caps part stays
    ],
)
def test_doctor_surname_hyphenated(printed, surname):
    assert doctor_surname(printed) == surname


# ── 5. Names with Slovak diacritics (no titles) ──


@pytest.mark.parametrize(
    ("printed", "surname"),
    [
        ("Jana Kováčová", "Kováčová"),
        ("Eva Smyšlená-Nová", "Smyšlená-Nová"),
        ("Jana Černá-Procházková", "Černá-Procházková"),
        ("Jana Žitňanská", "Žitňanská"),
        ("Eva Ľuptáková", "Ľuptáková"),
        ("Jana Ňagová", "Ňagová"),  # rare letter
    ],
)
def test_doctor_surname_diacritics(printed, surname):
    assert doctor_surname(printed) == surname


# ── 6. None, empty and whitespace-only input ──


@pytest.mark.parametrize(
    "printed",
    [None, "", "   ", "\t", "\n\r  ", "  MUDr.  "],
)
def test_doctor_surname_empty_inputs(printed):
    assert doctor_surname(printed) == ""


# ── 7. A string that is only titles (no real name) ──


@pytest.mark.parametrize(
    ("printed", "surname"),
    [
        ("MUDr.", ""),
        ("MUDr. Mgr.", ""),
        ("PhD, CSc.", ""),
        ("prim. doc. prof.", ""),
        ("MUDrMgrIng", ""),  # glued titles only, no name after
    ],
)
def test_doctor_surname_only_titles(printed, surname):
    assert doctor_surname(printed) == surname


# ── 8. has_title() true/false on tokens with/without leftover titles ──


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        # Tokens that still carry a title → True
        ("MUDrMgrJanaKováčová", True),  # glued prefix not stripped
        ("KováčováPhD", True),  # glued suffix (lowercase before PhD)
        ("Mgr", True),  # bare title token
        ("IngJana", True),  # glued prefix
        ("KováčováCSc", True),  # glued suffix (lowercase before CSc)
        ("PhD", True),  # bare PhD
        ("CSc", True),  # bare CSc
        ("MUDr", True),  # bare MUDr
        ("ProfJana", True),  # glued Prof prefix
        ("KováčováMPH", True),  # glued MPH suffix (lowercase before)
        ("KováčováMBA", True),  # glued MBA suffix (lowercase before)
        ("DrJana", True),  # bare Dr glued
        ("KováčováDrSc", True),  # glued DrSc suffix (lowercase before)
        ("BcJana", True),  # Bc prefix
        ("KováčováMSc", True),  # MSc suffix (lowercase before)
        ("KOVÁČOVÁPHD", False),  # Possible bug: all-caps glued suffix not detected
        ("MUDROVÁ", False),  # ALL-CAPS surname starting with title letters → no title
        ("DRAHOS", False),  # all-caps surname starting with "Dr"
        ("PROCHÁZKA", False),  # all-caps surname starting with "Prof"
        ("Kováčová", False),  # plain surname, no title
        ("Nováková", False),  # plain surname
        ("Svobodová-Černá", False),  # hyphenated surname, no title
        ("Žitňanská", False),  # Slovak diacritics, no title
        ("", False),  # empty string
        (None, False),  # None input
    ],
)
def test_has_title_true_false(token, expected):
    assert has_title(token) is expected

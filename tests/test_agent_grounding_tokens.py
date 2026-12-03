"""Chat grounding token edge cases: tokens() and shape() (#1087).

Synthetic values and dates only (years 2031+). One test per rule, each
asserting the exact token list returned by ``grounding.tokens()`` or
the shape code returned by ``grounding.shape()``.
"""

from __future__ import annotations

from oncofiles.chat import grounding as g

# ── Rule 1: decimal comma equals point, trailing zeros dropped ─────────────


def test_decimal_comma_equals_point():
    assert g.tokens("Hodnota 7,9 je normálna.") == ["7.9"]
    assert g.tokens("Hodnota 7.9 je normálna.") == ["7.9"]


def test_trailing_zeros_dropped():
    assert g.tokens("Hodnota 4,80 je normálna.") == ["4.8"]
    assert g.tokens("Hodnota 4.80 je normálna.") == ["4.8"]


# ── Rule 2: single-digit integers are skipped (ordinals and counts) ───────


def test_single_digit_integers_skipped():
    assert g.tokens("6. cyklus bol úspešný.") == []
    assert g.tokens("Máme 3 dokumenty k dispozícii.") == []


# ── Rule 3: dates normalise to ISO ────────────────────────────────────────


def test_various_date_formats_all_give_iso():
    year = 2031
    expected = f"{year}-03-04"
    assert g.tokens(f"Dátum je 4. 3. {year}.") == [expected]
    assert g.tokens(f"Dátum je 4.3.{year}.") == [expected]
    assert g.tokens(f"Dátum je 4/3/{year}.") == [expected]
    assert g.tokens(f"Dátum je {year}-03-04.") == [expected]
    assert g.tokens(f"Dátum je 4. marca {year}.") == [expected]
    assert g.tokens(f"Dátum je March 4, {year}.") == [expected]


def test_month_only_date_gives_year_month():
    assert g.tokens("marec 2031") == ["2031-03"]


# ── Rule 4: exponent notation is never a value ────────────────────────────


def test_exponent_notation_never_a_value():
    assert g.tokens("Hodnota ×10⁹/L.") == []
    assert g.tokens("Hodnota x 10^9.") == []
    assert g.tokens("Hodnota 10^9/L.") == []
    assert g.tokens("Hodnota x10E9.") == []


# ── Rule 5: marker names with digits are not numbers ─────────────────────


def test_marker_names_no_number():
    assert g.tokens("CA 19-9 je vysoké.") == []
    assert g.tokens("CA 125 je normálne.") == []
    assert g.tokens("CA 15-3 je zvýšené.") == []


# ── Rule 6: shape codes ──────────────────────────────────────────────────


def test_shape_date():
    assert g.shape("2031-03-04") == "date"


def test_shape_month():
    assert g.shape("2031-03") == "month"


def test_shape_year():
    assert g.shape("2031") == "year"


def test_shape_integer():
    assert g.shape("42") == "integer"


def test_shape_decimal():
    assert g.shape("3.14") == "decimal"


def test_shape_other():
    assert g.shape("CA 19-9") == "other"

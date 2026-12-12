"""NOÚ OKB rows with a power-of-ten unit keep unit, range and flag.

The table row pattern required a unit that does not start with a digit, so
"10^9/l" / "10^12/l" never matched: WBC / PLT / RBC got no unit and their
printed range fell into the row's rest (no range, no flag). A unit may now
start with a digit only in a power-of-ten form; a plain number never becomes a
unit. Synthetic lines only (2027).
"""

from __future__ import annotations

import pytest

from oncofiles.curated import facts_rules
from oncofiles.curated.facts_rules import parse_okb
from tests.test_clinical_facts import vocab  # noqa: F401  (fixture)

OKB = """Odobrané: 14.08.2027 07:45    Prijaté: 14.08.2027 08:10
Test                                Hodnota    Jednotky    Ref. medze        Hodnotenie    SOP
Leukocyty                           12.40      10^9/l      4.10 - 9.90       *             /
Trombocyty                          118        10^9/l      150 - 400         *             /
Erytrocyty                          5.61       10^12/l     3.90 - 5.30                     /
Hemoglobín                          131        g/l         120 - 160                       /
Hematokrit                          0.402      0.35 - 0.47                                 /
CA 19-9 v sére                      21.7       U/ml        0.0 - 30.9                      /
Leukocyty abs                       5.09       G/l
"""


@pytest.mark.parametrize(
    "code, unit, lo, hi, flag",
    [
        ("WBC", "10^9/l", 4.1, 9.9, "H"),
        ("PLT", "10^9/l", 150.0, 400.0, "L"),
        ("RBC", "10^12/l", 3.9, 5.3, "H"),
    ],
)
def test_power_of_ten_rows_keep_unit_range_and_flag(vocab, code, unit, lo, hi, flag):  # noqa: F811
    by = {f["code"]: f for f in parse_okb([OKB], vocab)}
    f = by[code]
    assert (f["unit"], f["ref_low"], f["ref_high"], f["flag"]) == (unit, lo, hi, flag)
    assert f["value_canonical"] == f["value_num"]  # the canonical unit, no conversion


def test_the_other_power_of_ten_spellings_are_read_as_units(vocab):  # noqa: F811
    """The unit and range are kept as printed, and the unit key reads the
    spelling as the canonical unit (#1362), so the canonical value is set."""
    swap = {"10^9/l      4.10": "10*9/l      4.10", "10^12/l     3.90": "10E 12/l    3.90"}
    rows = OKB
    for printed, other in swap.items():
        rows = rows.replace(printed, other)
    by = {f["code"]: f for f in parse_okb([rows], vocab)}
    assert (by["WBC"]["unit"], by["WBC"]["ref_low"], by["WBC"]["ref_high"]) == ("10*9/l", 4.1, 9.9)
    assert (by["RBC"]["unit"], by["RBC"]["ref_low"], by["RBC"]["ref_high"]) == (
        "10E 12/l",
        3.9,
        5.3,
    )
    assert by["WBC"]["value_canonical"] == by["WBC"]["value_num"] == 12.4
    assert by["RBC"]["value_canonical"] == by["RBC"]["value_num"] == 5.61


def test_other_rows_are_unchanged(vocab):  # noqa: F811
    by = {f["code"]: f for f in parse_okb([OKB], vocab)}
    assert (by["HGB"]["unit"], by["HGB"]["ref_low"], by["HGB"]["ref_high"]) == ("g/l", 120.0, 160.0)
    hct = by["HCT"]  # a unitless ratio: the range right after the value (#907)
    assert (hct["unit"], hct["ref_low"], hct["ref_high"]) == (None, 0.35, 0.47)
    ca = by["CA19_9"]
    assert (ca["unit"], ca["ref_low"], ca["ref_high"]) == ("U/ml", 0.0, 30.9)


@pytest.mark.parametrize(
    "unit",
    [
        "10^9/l",
        "10^12/l",
        "10*9/l",
        "10**9/l",
        "10E9/l",
        "10E 9/l",
        "10e12/L",
        "10⁹/l",
        "10¹²/l",
    ],  # fmt: skip
)
def test_power_of_ten_forms_are_units(unit):
    m = facts_rules._OKB_ROW.match(f"Leukocyty  5.09  {unit}  3.80 - 10.70")
    assert m and m.group("unit") == unit
    assert (m.group("lo"), m.group("hi")) == ("3.80", "10.70")


@pytest.mark.parametrize(
    "row",
    [
        "Hematokrit  0.402  10 - 20",  # a plain number is the range, not a unit
        "Hematokrit  0.402  10.70 - 20",
        "Hematokrit  0.402  109/l",  # no operator: not a power of ten
        "Hematokrit  0.402  10^9",  # no per-volume part
    ],
)
def test_a_plain_number_is_never_a_unit(row):
    m = facts_rules._OKB_ROW.match(row)
    assert m is not None and m.group("unit") is None

"""Power-of-ten unit spellings convert to the canonical 10^N/L (#1362).

``facts_rules._unit_key`` is the one unit key of the rule parsers, the LLM lab
verifier and the facts model. It reads every power-of-ten spelling (a
leading "x" / "×", the exponent after "^", "*", "**" or "E", or as superscript
digits; "/l" or "/L") as the canonical "10^N/l", so such a WBC / PLT / RBC
value gets its canonical value instead of ``unit_unconvertible``. The spellings
are built from templates below. Every other unit keeps its key. Synthetic values and
dates only (2027).
"""

from __future__ import annotations

import pytest

from oncofiles.curated import verifier
from oncofiles.curated.fact_review_journal import unit_key as journal_unit_key
from oncofiles.curated.facts_rules import _unit_key, parse_markdown_table
from oncofiles.database._verification import _unit_key as db_unit_key
from tests.test_clinical_facts import vocab  # noqa: F401  (fixture)

TEN = "10"
SUPERSCRIPT = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")
TEMPLATES = [
    "{t}^{e}/l", "{t}^{e}/L", "x{t}^{e}/l", "x{t}^{e}/L", "×{t}^{e}/l", "x {t}^{e}/l",
    "{t}*{e}/l", "{t}**{e}/L", "{t}E{e}/l", "{t}E {e}/l", "{t}e{e}/L", "{t}{s}/l",
    "{t}{s}/L", "{t}^{s}/l", "{t} ^ {e} / l",
]  # fmt: skip


def spellings(exponent: int) -> list[str]:
    e = str(exponent)
    return [t.format(t=TEN, e=e, s=e.translate(SUPERSCRIPT)) for t in TEMPLATES]


NINE = spellings(9)
TWELVE = spellings(12)


@pytest.mark.parametrize("unit", NINE)
def test_nine_spellings_have_the_canonical_key(unit):
    assert _unit_key(unit) == "10^9/l"


@pytest.mark.parametrize("unit", TWELVE)
def test_twelve_spellings_have_the_canonical_key(unit):
    assert _unit_key(unit) == "10^12/l"


@pytest.mark.parametrize(
    ("unit", "key"),
    [
        ("109/l", "109/l"),  # no operator: never a power of ten
        ("10/l", "10/l"),
        ("10^9", "10^9"),  # no per-volume part
        ("x10", "x10"),
        ("g/l", "g/l"),
        ("G/l", "g/l"),
        ("µmol/L", "umol/l"),
        ("mmol/l", "mmol/l"),
        ("U/ml", "u/ml"),
        ("%", "%"),
        ("10e", "10e"),
        ("100^9/l", "100^9/l"),  # another base
        ("10^123/l", "10^123/l"),  # three-digit exponent: left alone
        ("", ""),
        (None, ""),
    ],
)
def test_other_units_are_unchanged(unit, key):
    assert _unit_key(unit) == key


def test_the_facts_model_uses_the_same_key():
    for unit in [*NINE, *TWELVE, "g/l", "109/l"]:
        assert db_unit_key(unit) == journal_unit_key(unit) == _unit_key(unit)


# ── rule path ───────────────────────────────────────────────────────────

ROWS = [
    ("Leukocyty", "WBC", "7.25", NINE),
    ("Trombocyty", "PLT", "245", NINE),
    ("Erytrocyty", "RBC", "4.61", TWELVE),
]
CASES = [(label, code, value, unit) for label, code, value, units in ROWS for unit in units]


def _table(label: str, value: str, unit: str) -> str:
    return "\n".join([
        "Dátum odberu: 14.08.2027",
        "| Test | Hodnota | Jednotky | Ref. medze |",
        "|---|---|---|---|",
        f"| {label} | {value} | {unit} | 1.00 - 900.00 |",
    ])  # fmt: skip


def _rule_facts(vb, label, value, unit):
    return [f for f in parse_markdown_table([_table(label, value, unit)], vb) if f["code"]]


@pytest.mark.parametrize(("label", "code", "value", "unit"), CASES)
def test_rule_path_converts_every_spelling(vocab, label, code, value, unit):  # noqa: F811
    facts = _rule_facts(vocab, label, value, unit)
    assert len(facts) == 1, facts
    f = facts[0]
    assert f["code"] == code and f["unit"] == unit.strip()
    assert f["value_canonical"] == f["value_num"] == float(value)


def test_rule_path_other_units_unchanged(vocab):  # noqa: F811
    """A unit that is no power of ten and no conversion keeps no canonical value."""
    plain = _rule_facts(vocab, "Leukocyty", "7.25", "109/l")
    assert plain and plain[0]["value_canonical"] is None
    alias = _rule_facts(vocab, "Leukocyty", "7.25", "G/l")
    assert alias and alias[0]["value_canonical"] == 7.25  # the existing g/l alias


# ── verifier path ───────────────────────────────────────────────────────

DATE = "14. 8. 2027"
DATE_LINE = f"Dátum odberu: {DATE}"


def _verify(vb, label, value, unit):
    line = f"{label} {value} {unit}"
    page = f"{DATE_LINE}\n{line}"
    cand = {"label_as_printed": label, "value": value, "comparator": None,
            "unit_as_printed": unit, "ref_range_as_printed": None, "flag_as_printed": None,
            "date_as_printed": DATE, "date_role": "sample", "date_evidence": DATE_LINE,
            "evidence": line, "page_number": 1}  # fmt: skip
    return verifier.verify(cand, page_text=page, vocab=vb, report_date="2027-08-14",
                           document_category="labs")  # fmt: skip


@pytest.mark.parametrize(("label", "code", "value", "unit"), CASES)
def test_verifier_converts_every_spelling(vocab, label, code, value, unit):  # noqa: F811
    fact = _verify(vocab, label, value, unit)
    reasons = fact["metadata"].get("unverified_reasons", [])
    assert "unit_unconvertible" not in reasons
    assert fact["code"] == code
    assert fact["value_canonical"] == fact["value_num"] == float(value)
    assert fact["verification"] == "machine", reasons
    assert fact["metadata"]["verifier"] == verifier.VERIFIER_VERSION >= 10  # 11: #1426


def test_verifier_other_units_still_unconvertible(vocab):  # noqa: F811
    fact = _verify(vocab, "Leukocyty", "7.25", "109/l")
    assert "unit_unconvertible" in fact["metadata"]["unverified_reasons"]
    assert fact["value_canonical"] is None

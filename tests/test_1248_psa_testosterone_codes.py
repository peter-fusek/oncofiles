"""PSA / free PSA / ratio / testosterone codes + national item labels
(#1248, #814, migration 126, lab ``VERIFIER_VERSION`` 9, ``INDEX_VERSION`` 33).

The national lab item naming is ``<analyte>_<specimen>[ Qn|Ql[ <method>]]``;
``verifier.label_keys`` also tries ``<analyte>`` alone. Generic: no test names
in the code. A printed LOINC that no code carries never blocks the label's own
mapping, and ``loinc_mismatch`` fires only when the printed LOINC belongs to a
DIFFERENT code. Everything here is invented (2027+).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from oncofiles.curated import indexer, llm_extract, verifier
from oncofiles.curated.facts_rules import Vocabulary, extract_lab_facts

MIGRATION = Path(__file__).parent.parent / "migrations" / "126_fact_codes_psa_testosterone.sql"
DATE = "14. 5. 2027 09:12:00"
DATE_LINE = f"Dátum a čas uvoľnenia výsledku: {DATE}"


async def _rows(db) -> list[dict]:
    return await db.fact_code_vocabulary()


async def _vocab(db) -> Vocabulary:
    return Vocabulary.from_rows(await _rows(db))


def _page(label: str, loinc: str, value: str, unit: str) -> str:
    return "\n".join([
        f"Názov: {label}",
        f"LOINC: {loinc}",
        f"Jednotka: {unit}",
        f"Výsledok: {value} {unit}",
        DATE_LINE,
    ])  # fmt: skip


def _cand(page: str, label: str, value: str, unit: str) -> dict:
    block = "\n".join(page.split("\n")[:4])
    return {"label_as_printed": label, "value": value, "comparator": None,
            "unit_as_printed": unit, "ref_range_as_printed": None, "flag_as_printed": None,
            "date_as_printed": DATE, "date_role": "report", "date_evidence": DATE_LINE,
            "evidence": block, "page_number": 1}  # fmt: skip


def _verify(vocab, label, loinc, value, unit):
    page = _page(label, loinc, value, unit)
    return verifier.verify(_cand(page, label, value, unit), page_text=page, vocab=vocab,
                           report_date="2027-05-14", document_category="labs")  # fmt: skip


def _reasons(fact):
    return fact["metadata"].get("unverified_reasons", [])


# ── the migration seeds ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("code", "category", "loinc", "unit", "low", "high"),
    [
        ("PSA", "tumor_marker", "2857-1", "µg/L", 0, 10000),
        ("PSA_FREE", "tumor_marker", "10886-0", "µg/L", 0, 1000),
        ("PSA_FREE_RATIO", "tumor_marker", "12841-3", "%", 0, 100),
        ("TESTO", "lab", "2986-8", "nmol/L", 0, 200),
    ],
)  # fmt: skip
async def test_codes_are_seeded(db, code, category, loinc, unit, low, high):
    row = next(r for r in await _rows(db) if r["code"] == code)
    assert (row["category"], row["loinc"], row["unit_canonical"]) == (category, loinc, unit)
    assert (row["plausible_low"], row["plausible_high"]) == (low, high)
    assert row["name_sk"] and row["name_en"]


async def test_migration_is_idempotent(db):
    before = await _rows(db)
    await db.db.executescript(MIGRATION.read_text())
    await db.db.commit()
    assert await _rows(db) == before


@pytest.mark.parametrize(
    ("label", "code"),
    [
        ("PSA", "PSA"), ("tPSA", "PSA"), ("PSA celkový", "PSA"), ("PSA_S/P Qn IA", "PSA"),
        ("fPSA", "PSA_FREE"), ("PSA voľný", "PSA_FREE"),
        ("fPSA/tPSA", "PSA_FREE_RATIO"),
        ("Testosterón", "TESTO"), ("Testosteron", "TESTO"), ("Testost_S/P Qn", "TESTO"),
    ],
)  # fmt: skip
async def test_printed_labels_map(db, label, code):
    row, fuzzy = verifier.lookup(await _vocab(db), label)
    assert row is not None and row["code"] == code and not fuzzy


async def test_no_seeded_alias_belongs_to_another_code(db):
    vocab = await _vocab(db)
    for code in ("PSA", "PSA_FREE", "PSA_FREE_RATIO", "TESTO"):
        for alias in vocab.by_code[code]["aliases"]:
            assert vocab.match(alias)["code"] == code, alias


# ── the national item label pattern (generic) ───────────────────────────


@pytest.mark.parametrize(
    ("label", "analyte"),
    [
        ("Xyz_S/P Qn IA", "Xyz"), ("Xyz_S Qn", "Xyz"), ("Xyz_P", "Xyz"),
        ("Xyz_B Ql", "Xyz"), ("Xyz_U Qn ECLIA", "Xyz"), ("Xyz_Sec Ql", "Xyz"),
        ("Ab 12-3_S/P Qn IA", "Ab 12-3"),
    ],
)  # fmt: skip
def test_national_item_label_also_tries_the_analyte(label, analyte):
    assert verifier.label_keys(label) == [label, analyte]


@pytest.mark.parametrize(
    "label",
    [
        "HGB_old",
        "foo_bar",
        "A_B_S",
        "_S",
        "Xyz_X Qn",
        "Xyz_S Qn ia",
        "Xyz_S Qx",
        "Xyz_S Qn IA extra",
        "Xyz _S Qn",
        "Xyz_S/Q Qn",
    ],
)
def test_other_underscore_labels_are_looked_up_as_before(label):
    assert verifier.label_keys(label) == [label]


def test_existing_label_keys_are_unchanged():
    assert verifier.label_keys("Hemoglobín [HGB]") == ["Hemoglobín [HGB]", "HGB", "Hemoglobín"]
    assert verifier.label_keys("U-SED - Erytrocyty") == ["U-SED - Erytrocyty", "USED - Erytrocyty"]
    assert verifier.label_keys("P- PT- INR") == ["P- PT- INR", "PT-INR"]


def test_national_label_maps_through_the_analyte_alias():
    vocab = Vocabulary.from_rows(
        [{"code": "XYZ", "category": "lab", "unit_canonical": "ug/l",
          "aliases": ["Xyz"], "unit_conversions": {}}]
    )  # fmt: skip
    row, fuzzy = verifier.lookup(vocab, "Xyz_S/P Qn IA")
    assert row["code"] == "XYZ" and not fuzzy
    assert verifier.lookup(vocab, "Xyz_old")[0] is None


# ── the printed LOINC ───────────────────────────────────────────────────


async def test_a_printed_loinc_no_code_carries_never_blocks_the_alias(db):
    """The PSA immunoassay LOINC 83112-3 is not the code's 2857-1: the label maps."""
    fact = _verify(await _vocab(db), "PSA_S/P Qn IA", "83112-3", "1,23", "ug/l")
    assert fact["verification"] == "machine", _reasons(fact)
    assert fact["code"] == "PSA" and fact["value_num"] == 1.23
    assert "code_source" not in fact["metadata"]


async def test_testosterone_from_a_national_label_verifies(db):
    fact = _verify(await _vocab(db), "Testost_S/P Qn", "2986-8", "14,2", "nmol/l")
    assert fact["verification"] == "machine", _reasons(fact)
    assert fact["code"] == "TESTO"


async def test_loinc_mismatch_only_for_a_loinc_of_a_different_code(db):
    vocab = await _vocab(db)
    fact = _verify(vocab, "PSA_S/P Qn IA", "2986-8", "1,23", "ug/l")  # testosterone's LOINC
    assert "loinc_mismatch" in _reasons(fact)
    same = _verify(vocab, "PSA_S/P Qn IA", "2857-1", "1,23", "ug/l")
    assert "loinc_mismatch" not in _reasons(same)


async def test_an_unknown_label_takes_the_printed_loinc(db):
    fact = _verify(await _vocab(db), "Neznámy názov Qn", "10886-0", "0,31", "ug/l")
    assert fact["code"] == "PSA_FREE"
    assert fact["metadata"]["code_source"] == "loinc"


async def test_testosterone_converts_from_ng_dl(db):
    fact = _verify(await _vocab(db), "Testosterón", "2986-8", "400", "ng/dl")
    assert fact["code"] == "TESTO" and "unit_unconvertible" not in _reasons(fact)
    assert fact["value_canonical"] == pytest.approx(13.868)


async def test_rule_parser_codes_psa_and_testosterone_lines(db):
    page = "\n".join([
        "Odobrané: 14.05.2027 07:15",
        "| Test | Hodnota | Jednotky | Ref. medze |",
        "|---|---|---|---|",
        "| PSA celkový | 1.23 | ug/l | 0 - 4 |",
        "| Testosterón | 14.2 | nmol/l | 8 - 29 |",
    ])  # fmt: skip
    facts, _name = extract_lab_facts([page], await _vocab(db))
    got = {f["code"]: f["value_num"] for f in facts}
    assert got.get("PSA") == 1.23 and got.get("TESTO") == 14.2, facts


# ── versions + worked examples ──────────────────────────────────────────


def test_versions_are_bumped():
    assert verifier.VERIFIER_VERSION >= 9  # 10: power-of-ten units (#1362)
    assert indexer.INDEX_VERSION >= 33  # 34: the Video category (#1332)


async def test_worked_examples_still_verify_as_machine_with_the_seeded_vocabulary(db):
    """Adding codes never turns a worked example's verified label into a
    mismatch (a printed LOINC of a seeded code, a new alias)."""
    vocab = await _vocab(db)
    for _title, page, facts in llm_extract.EXAMPLES:
        for item in facts:
            fact = verifier.verify(item, page_text=page, vocab=vocab)
            assert "loinc_mismatch" not in _reasons(fact), item["label_as_printed"]

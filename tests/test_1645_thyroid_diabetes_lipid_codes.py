"""Thyroid, diabetes and lipid codes (#1645 U-031, migration 153, ``INDEX_VERSION`` 40).

The thyroid tests (TSH, the free hormones, the two antibodies), HbA1c
(IFCC in mmol/mol, DCCT in percent), LDL and HDL become lab codes, so the lab rule parsers and the lab LLM verifier
code these printed labels. HbA1c in percent and in mmol/mol are two codes with
no conversion between them (the relation is affine, not a factor). Everything
here is invented (2027+).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from oncofiles.curated import indexer, llm_extract, verifier
from oncofiles.curated.facts_rules import Vocabulary, extract_lab_facts

MIGRATION = (
    Path(__file__).parent.parent / "migrations" / "153_fact_codes_thyroid_diabetes_lipids.sql"
)
NEW_CODES = (
    "TSH",
    "FT4",
    "FT3",
    "ANTI_TPO",
    "ANTI_TG",
    "HBA1C",
    "HBA1C_PCT",
    "LDL",
    "HDL",
)
DATE = "18. 6. 2027 08:40:00"
DATE_LINE = f"Dátum a čas uvoľnenia výsledku: {DATE}"


async def _rows(db) -> list[dict]:
    return await db.fact_code_vocabulary()


async def _vocab(db) -> Vocabulary:
    return Vocabulary.from_rows(await _rows(db))


def _verify(vocab, label, value, unit):
    page = "\n".join([f"Názov: {label}", f"Výsledok: {value} {unit}".rstrip(), DATE_LINE])
    cand = {"label_as_printed": label, "value": value, "comparator": None,
            "unit_as_printed": unit or None, "ref_range_as_printed": None,
            "flag_as_printed": None, "date_as_printed": DATE, "date_role": "report",
            "date_evidence": DATE_LINE, "evidence": "\n".join(page.split("\n")[:2]),
            "page_number": 1}  # fmt: skip
    return verifier.verify(cand, page_text=page, vocab=vocab,
                           report_date="2027-06-18", document_category="labs")  # fmt: skip


def _reasons(fact):
    return fact["metadata"].get("unverified_reasons", [])


# ── the migration seeds ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("code", "loinc", "unit", "low", "high"),
    [
        ("TSH", "3016-3", "mIU/L", 0, 500),
        ("FT4", "3024-7", "pmol/L", 0, 200),
        ("FT3", "3051-0", "pmol/L", 0, 100),
        ("ANTI_TPO", "8099-4", "kIU/L", 0, 100000),
        ("ANTI_TG", "8098-6", "kIU/L", 0, 100000),
        ("HBA1C", "59261-8", "mmol/mol", 10, 250),
        ("HBA1C_PCT", "4548-4", "%", 2, 25),
        ("LDL", None, "mmol/L", 0, 40),
        ("HDL", None, "mmol/L", 0, 10),
    ],
)  # fmt: skip
async def test_codes_are_seeded(db, code, loinc, unit, low, high):
    row = next(r for r in await _rows(db) if r["code"] == code)
    assert (row["category"], row["loinc"], row["unit_canonical"]) == ("lab", loinc, unit)
    assert (row["plausible_low"], row["plausible_high"]) == (low, high)
    assert row["name_sk"] and row["name_en"]


async def test_existing_codes_gain_aliases_and_ranges(db):
    rows = {r["code"]: r for r in await _rows(db)}
    assert rows["GLU"]["aliases"][:5] == ["GLU", "Glukóza", "Glucose", "S-Glukóza", "GLUK"]
    assert {"Glykémia", "Glukóza nalačno"} <= set(rows["GLU"]["aliases"])
    assert "Cholesterol celk." in rows["CHOL"]["aliases"]
    assert (rows["CHOL"]["plausible_low"], rows["CHOL"]["plausible_high"]) == (0, 50)
    assert (rows["TRIG"]["plausible_low"], rows["TRIG"]["plausible_high"]) == (0, 200)
    for code in ("GLU", "CHOL", "TRIG"):
        assert len(rows[code]["aliases"]) == len(set(rows[code]["aliases"])), code


async def test_migration_is_idempotent(db):
    before = await _rows(db)
    await db.db.executescript(MIGRATION.read_text())
    await db.db.commit()
    assert await _rows(db) == before


async def test_hba1c_codes_never_convert_into_each_other(db):
    rows = {r["code"]: r for r in await _rows(db)}
    assert rows["HBA1C"]["unit_conversions"] == {}
    assert rows["HBA1C_PCT"]["unit_conversions"] == {}


@pytest.mark.parametrize(
    ("label", "code"),
    [
        ("TSH", "TSH"), ("S-TSH", "TSH"), ("Tyreotropín", "TSH"), ("Tyreotropin", "TSH"),
        ("FT4", "FT4"),
        ("fT4", "FT4"),
        ("Voľný tyroxín", "FT4"),
        ("Volný tyroxin", "FT4"),
        ("FT3", "FT3"),
        ("Voľný trijódtyronín", "FT3"),
        ("Anti-TPO", "ANTI_TPO"), ("anti-TPO", "ANTI_TPO"),
        ("Protilátky proti tyreoperoxidáze", "ANTI_TPO"),
        ("Anti-TG", "ANTI_TG"), ("Protilátky proti tyreoglobulínu", "ANTI_TG"),
        ("HbA1c", "HBA1C"),
        ("HbA1c (IFCC)", "HBA1C"),
        ("Glykovaný hemoglobín", "HBA1C"),
        ("HbA1c (DCCT)", "HBA1C_PCT"),
        ("HbA1c %", "HBA1C_PCT"),
        ("LDL cholesterol", "LDL"), ("LDL-C", "LDL"), ("Cholesterol LDL", "LDL"),
        ("HDL cholesterol", "HDL"), ("HDL-C", "HDL"),
        ("Glykémia", "GLU"), ("Cholesterol celk.", "CHOL"),
    ],
)  # fmt: skip
async def test_printed_labels_map(db, label, code):
    row, fuzzy = verifier.lookup(await _vocab(db), label)
    assert row is not None and row["code"] == code and not fuzzy


async def test_no_seeded_alias_belongs_to_another_code(db):
    vocab = await _vocab(db)
    for code in (*NEW_CODES, "GLU", "CHOL"):
        for alias in vocab.by_code[code]["aliases"]:
            assert vocab.match(alias)["code"] == code, alias


async def test_bare_tg_stays_unmapped(db):
    """TG is printed for triglycerides and for thyroglobulin: no code owns it."""
    assert (await _vocab(db)).match("TG") is None


# ── the lab LLM verifier ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("label", "value", "unit", "code", "canonical"),
    [
        ("TSH", "2,15", "mIU/l", "TSH", 2.15),
        ("TSH", "2,15", "µIU/ml", "TSH", 2.15),
        ("Voľný tyroxín", "14,8", "pmol/l", "FT4", 14.8),
        ("Voľný T4", "0,95", "ng/dl", "FT4", 12.2265),
        ("FT3", "4,6", "pmol/l", "FT3", 4.6),
        ("Anti-TPO", "12", "IU/ml", "ANTI_TPO", 12.0),
        ("Anti-TG", "18", "kIU/l", "ANTI_TG", 18.0),
        ("HbA1c", "43", "mmol/mol", "HBA1C", 43.0),
        ("HbA1c", "6,1", "%", "HBA1C_PCT", 6.1),
        ("LDL cholesterol", "3,12", "mmol/l", "LDL", 3.12),
        ("HDL cholesterol", "54", "mg/dl", "HDL", 1.39644),
    ],
)  # fmt: skip
async def test_verifier_codes_and_converts(db, label, value, unit, code, canonical):
    fact = _verify(await _vocab(db), label, value, unit)
    assert fact["verification"] == "machine", _reasons(fact)
    assert fact["code"] == code
    assert fact["value_canonical"] == pytest.approx(canonical)


async def test_hba1c_without_a_unit_is_never_a_percent_under_ifcc(db):
    fact = _verify(await _vocab(db), "HbA1c", "6,1", "")
    assert fact["code"] == "HBA1C"
    assert fact["verification"] == "unverified" and "implausible" in _reasons(fact)


async def test_anti_tpo_in_arbitrary_units_is_not_converted(db):
    fact = _verify(await _vocab(db), "Anti-TPO", "12", "U/ml")
    assert fact["code"] == "ANTI_TPO"
    assert "unit_unconvertible" in _reasons(fact)


# ── the lab rule parser ─────────────────────────────────────────────────


async def test_rule_parser_codes_thyroid_diabetes_and_lipid_rows(db):
    page = "\n".join([
        "Odobrané: 18.06.2027 07:20",
        "| Test | Hodnota | Jednotky | Ref. medze |",
        "|---|---|---|---|",
        "| TSH | 2.15 | mIU/l | 0.27 - 4.2 |",
        "| Voľný tyroxín | 14.8 | pmol/l | 12 - 22 |",
        "| Anti-TPO | 12 | kIU/l | 0 - 34 |",
        "| HbA1c | 43 | mmol/mol | 20 - 42 |",
        "| LDL cholesterol | 3.12 | mmol/l | 0 - 3 |",
        "| HDL cholesterol | 1.41 | mmol/l | 1 - 2.1 |",
    ])  # fmt: skip
    facts, _name = extract_lab_facts([page], await _vocab(db))
    got = {f["code"]: f["value_num"] for f in facts}
    assert got == {"TSH": 2.15, "FT4": 14.8, "ANTI_TPO": 12.0, "HBA1C": 43.0,
                   "LDL": 3.12, "HDL": 1.41}, facts  # fmt: skip


async def test_rule_parser_files_hba1c_percent_under_its_own_code(db):
    page = "\n".join([
        "Odobrané: 18.06.2027 07:20",
        "| Test | Hodnota | Jednotky | Ref. medze |",
        "|---|---|---|---|",
        "| HbA1c | 6.1 | % | 4 - 6 |",
    ])  # fmt: skip
    facts, _name = extract_lab_facts([page], await _vocab(db))
    assert [(f["code"], f["value_num"]) for f in facts] == [("HBA1C_PCT", 6.1)], facts


# ── versions + worked examples ──────────────────────────────────────────


def test_index_version_is_bumped():
    assert indexer.INDEX_VERSION >= 40


async def test_worked_examples_still_verify_with_the_seeded_vocabulary(db):
    vocab = await _vocab(db)
    for _title, page, facts in llm_extract.EXAMPLES:
        for item in facts:
            fact = verifier.verify(item, page_text=page, vocab=vocab)
            assert "loinc_mismatch" not in _reasons(fact), item["label_as_printed"]

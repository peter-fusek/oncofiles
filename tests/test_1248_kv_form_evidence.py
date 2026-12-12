"""Key/value form evidence + a printed LOINC (#1248, lab ``VERIFIER_VERSION`` 8,
``llm-extract-v12``).

A form prints each field on its own line, so no single line holds the label
and the value. The lab verifier finds a quote made of whole ``Key: value``
lines of ONE block (at most ``KV_BLOCK_MAX_LINES``, no blank or other line,
no key twice) as ``evidence_match: kv_block``; inside it the value must open
a field. A ``LOINC: <code>`` printed in the evidence maps an unknown label to
the ``fact_codes`` row with that LOINC. Generic: no form, field or source
names in the code. Everything here is invented (2027+, invented codes).
"""

from __future__ import annotations

from oncofiles.curated import llm_extract, verifier, verifier_clinical
from oncofiles.curated.facts_rules import Vocabulary

VOCAB = Vocabulary.from_rows(
    [
        {"code": "FAKTOR_K", "category": "lab", "unit_canonical": "ug/l",
         "aliases": ["Faktor K Qn IA"], "unit_conversions": {}, "loinc": "99999-9"},
        {"code": "FAKTOR_Q", "category": "lab", "unit_canonical": "ug/l",
         "aliases": ["Faktor Q"], "unit_conversions": {}, "loinc": "88888-8"},
    ]
)  # fmt: skip

PAGE = "\n".join([
    "Názov: Faktor K Qn IA",
    "Skratka: FKQ",
    "LOINC: 99999-9",
    "Jednotka: ug/l",
    "Výsledok: 0,99 ug/l",
    "Dátum a čas uvoľnenia výsledku: 17. 3. 2027 14:11:55",
    "Hodnota | Hranica",
    "0 ug/l | MINIMUM",
    "4 ug/l | MAXIMUM",
])  # fmt: skip

BLOCK = "Názov: Faktor K Qn IA\nSkratka: FKQ\nLOINC: 99999-9\nJednotka: ug/l\nVýsledok: 0,99 ug/l"
DATE = "17. 3. 2027 14:11:55"
DATE_LINE = "Dátum a čas uvoľnenia výsledku: 17. 3. 2027 14:11:55"


def _cand(evidence, *, label="Faktor K Qn IA", value="0,99", unit="ug/l", ref="0 - 4",
          comparator=None):  # fmt: skip
    return {"label_as_printed": label, "value": value, "comparator": comparator,
            "unit_as_printed": unit, "ref_range_as_printed": ref, "flag_as_printed": None,
            "date_as_printed": DATE, "date_role": "report", "date_evidence": DATE_LINE,
            "evidence": evidence, "page_number": 1}  # fmt: skip


def _verify(evidence, page=PAGE, vocab=VOCAB, **kw):
    return verifier.verify(_cand(evidence, **kw), page_text=page, vocab=vocab,
                           report_date="2027-03-17", document_category="labs")  # fmt: skip


def _reasons(fact):
    return fact["metadata"].get("unverified_reasons", [])


# ── the block verifies ──────────────────────────────────────────────────


def test_a_kv_block_verifies_as_machine():
    fact = _verify(BLOCK)
    assert fact["verification"] == "machine", _reasons(fact)
    assert fact["metadata"]["evidence_match"] == "kv_block"
    assert fact["metadata"]["verifier"] == verifier.VERIFIER_VERSION >= 9
    assert fact["code"] == "FAKTOR_K" and fact["value_num"] == 0.99
    assert fact["occurred_at"] == "2027-03-17T14:11"
    assert (fact["ref_low"], fact["ref_high"]) == (0.0, 4.0)
    assert "code_source" not in fact["metadata"]  # the label mapped


def test_the_block_joined_with_spaces_and_with_lines_left_out_verifies():
    assert _verify(BLOCK.replace("\n", " "))["verification"] == "machine"
    fact = _verify("Názov: Faktor K Qn IA\nVýsledok: 0,99 ug/l")
    assert fact["verification"] == "machine", _reasons(fact)
    assert fact["metadata"]["evidence_match"] == "kv_block"


def test_a_single_field_line_stays_on_the_exact_path():
    fact = _verify("Výsledok: 0,99 ug/l", label="Výsledok")
    assert fact["metadata"].get("evidence_match") is None
    assert "evidence_not_found" not in _reasons(fact)


# ── what never verifies ─────────────────────────────────────────────────


def test_a_block_across_an_empty_line_does_not_verify():
    page = PAGE.replace("Jednotka: ug/l\n", "Jednotka: ug/l\n\n")
    for evidence in (BLOCK, "Názov: Faktor K Qn IA\nVýsledok: 0,99 ug/l"):
        fact = _verify(evidence, page=page)
        assert "evidence_not_found" in _reasons(fact), evidence
        assert fact["verification"] == "unverified"


def test_a_block_longer_than_the_limit_does_not_verify():
    filler = [f"Pole {chr(65 + i)}: x" for i in range(verifier.KV_BLOCK_MAX_LINES)]
    page = "\n".join(["Názov: Faktor K Qn IA", *filler, "Výsledok: 0,99 ug/l", DATE_LINE])
    fact = _verify("Názov: Faktor K Qn IA\nVýsledok: 0,99 ug/l", page=page, ref=None)
    assert "evidence_not_found" in _reasons(fact)
    # two lines fewer fits
    short = page.replace(f"{filler[-1]}\n", "").replace(f"{filler[-2]}\n", "")
    assert _verify("Názov: Faktor K Qn IA\nVýsledok: 0,99 ug/l", page=short, ref=None)[
        "verification"] == "machine"  # fmt: skip


def test_a_block_never_joins_two_records():
    page = "\n".join(["Názov: Faktor K Qn IA", "Výsledok: 0,99 ug/l",
                      "Názov: Faktor Q", "Výsledok: 3,10 ug/l", DATE_LINE])  # fmt: skip
    fact = _verify("Názov: Faktor K Qn IA\nVýsledok: 3,10 ug/l", page=page, value="3,10")
    assert "evidence_not_found" in _reasons(fact)


def test_a_value_outside_the_block_fails():
    fact = _verify("Názov: Faktor K Qn IA\nSkratka: FKQ", value="0,99")
    assert "value_not_in_evidence" in _reasons(fact)


def test_a_number_of_another_field_is_never_the_value():
    # "99999" is in the LOINC field, but it does not open a field value
    fact = _verify(BLOCK, value="99999", unit=None, ref=None)
    assert "value_not_in_evidence" in _reasons(fact)
    fact = _verify(BLOCK, value="9", unit=None, ref=None)
    assert "value_not_in_evidence" in _reasons(fact)


def test_a_comparator_must_open_the_field():
    page = PAGE.replace("Výsledok: 0,99 ug/l", "Výsledok: <0,99 ug/l")
    block = BLOCK.replace("Výsledok: 0,99 ug/l", "Výsledok: <0,99 ug/l")
    assert _verify(block, page=page, comparator="<")["verification"] == "machine"
    assert "comparator_not_in_evidence" in _reasons(_verify(BLOCK, comparator="<"))


def test_a_reference_range_not_printed_on_the_page_fails():
    assert "ref_not_on_page" in _reasons(_verify(BLOCK, ref="0 - 5"))
    assert "ref_not_on_page" in verifier.REASONS


# ── the printed LOINC ───────────────────────────────────────────────────


def test_a_printed_loinc_maps_an_unknown_label():
    vocab = Vocabulary.from_rows(
        [{"code": "FAKTOR_K", "category": "lab", "unit_canonical": "ug/l", "aliases": [],
          "unit_conversions": {}, "loinc": "99999-9"}]
    )  # fmt: skip
    fact = _verify(BLOCK, vocab=vocab)
    assert fact["verification"] == "machine", _reasons(fact)
    assert fact["code"] == "FAKTOR_K" and fact["metadata"]["code_source"] == "loinc"


def test_no_loinc_row_or_an_ambiguous_one_stays_unmapped():
    none = Vocabulary.from_rows([])
    assert "label_unmapped" in _reasons(_verify(BLOCK, vocab=none))
    twice = Vocabulary.from_rows(
        [{"code": c, "category": "lab", "unit_canonical": "ug/l", "aliases": [],
          "unit_conversions": {}, "loinc": "99999-9"} for c in ("A1", "B2")]
    )  # fmt: skip
    assert twice.match_loinc("99999-9") is None
    assert "label_unmapped" in _reasons(_verify(BLOCK, vocab=twice))


def test_a_loinc_that_contradicts_the_label_is_flagged():
    fact = _verify(BLOCK.replace("99999-9", "88888-8"),
                   page=PAGE.replace("99999-9", "88888-8"))  # fmt: skip
    assert "loinc_mismatch" in _reasons(fact)
    assert fact["code"] == "FAKTOR_K"  # the label's code, never silently switched
    assert "loinc_mismatch" in verifier.VOCAB_REASONS


def test_printed_loinc_reads_one_code_only():
    assert verifier.printed_loinc("LOINC: 99999-9") == "99999-9"
    assert verifier.printed_loinc("LOINC 12-3 Jednotka: ug/l") == "12-3"
    assert verifier.printed_loinc("LOINC: 99999-9 LOINC: 88888-8") is None
    assert verifier.printed_loinc("Skratka: 99999-9") is None
    assert Vocabulary.from_rows([{"code": "X", "category": "lab", "aliases": [],
                                  "loinc": "not-a-code"}]).by_loinc == {}  # fmt: skip


async def test_the_vocabulary_query_carries_the_loinc(db):
    rows = await db.fact_code_vocabulary()
    assert all("loinc" in r for r in rows)
    vocab = Vocabulary.from_rows(rows)
    assert vocab.match_loinc("718-7")["code"] == "HGB"  # a public LOINC of the seed data


# ── the spaced date with seconds ────────────────────────────────────────


def test_a_spaced_date_with_seconds_parses_in_the_lab_verifier_only():
    assert verifier.parse_printed_date(DATE, seconds=True) == "2027-03-17T14:11"
    assert verifier.parse_printed_date("17. 3. 2027", seconds=True) == "2027-03-17"
    assert verifier.parse_printed_date(DATE) is None  # the clinical default is unchanged
    fact = _verify(BLOCK)
    assert not {"date_unparsed", "date_not_printed", "date_evidence_mismatch"} & set(
        _reasons(fact))  # fmt: skip


# ── the clinical verifier and the prompt ────────────────────────────────


def test_the_clinical_default_of_evidence_match_is_unchanged():
    selection = "Názov: Faktor K Qn IA\nVýsledok: 0,99 ug/l"
    assert verifier.evidence_match(selection, PAGE) is None
    assert verifier.evidence_match(BLOCK, PAGE) == "exact"  # as before #1248
    assert verifier.evidence_match(selection, PAGE, kv=True) == "kv_block"
    assert verifier_clinical.CLINICAL_VERIFIER_VERSION  # untouched module still imports


def test_the_prompt_teaches_the_form():
    assert llm_extract.EXTRACTOR_VERSION == "llm-extract-v12"
    assert "one field per line" in llm_extract.SYSTEM_PROMPT
    forms = [facts for _t, page, facts in llm_extract.EXAMPLES if "LOINC:" in page]
    assert len(forms) == 1
    (item,) = forms[0]
    assert "\n" in item["evidence"] and item["date_evidence"] == DATE_LINE
    assert item["ref_range_as_printed"] == "0 - 4"

"""Evidence quoted across markdown table cells (#812, lab ``VERIFIER_VERSION``
6, ``CLINICAL_VERIFIER_VERSION`` 12).

The OCR text of a table row carries "|" separators and cell padding; the model
quotes the row with other padding or without the pipes. Both verifiers now
find such a quote with table syntax as whitespace on both sides, inside ONE
table row only, and on word / number boundaries. Every other rule is
unchanged. Everything here is invented (2031+).
"""

from __future__ import annotations

import pytest

from oncofiles.curated import verifier, verifier_clinical
from oncofiles.curated.facts_rules import Vocabulary

VOCAB = Vocabulary.from_rows(
    [
        {"code": "HGB", "category": "lab", "unit_canonical": "g/l",
         "aliases": ["Hemoglobín"], "unit_conversions": {}},
        {"code": "PLT", "category": "lab", "unit_canonical": "10^9/l",
         "aliases": ["Trombocyty"], "unit_conversions": {}},
    ]
)  # fmt: skip

LAB_PAGE = "\n".join([
    "Odber: 3.4.2031",
    "",
    "|  Parameter   | Výsledok |  Jednotka | Ref. rozsah |",
    "|--------------|---------:|-----------|:-----------:|",
    "| Hemoglobín   |   135    | g/l       | 120 - 160   |",
    "| Trombocyty   |   250    | 10^9/l    | 150 - 400   |",
])  # fmt: skip


def _lab(evidence, *, label="Hemoglobín", value="135", unit="g/l", ref="120 - 160",
         page=LAB_PAGE):  # fmt: skip
    cand = {"label_as_printed": label, "value": value, "comparator": None,
            "unit_as_printed": unit, "ref_range_as_printed": ref, "flag_as_printed": None,
            "date_as_printed": "3.4.2031", "date_evidence": "Odber: 3.4.2031",
            "date_role": "sample", "evidence": evidence, "page_number": 1}  # fmt: skip
    return verifier.verify(cand, page_text=page, vocab=VOCAB, report_date="2031-04-03",
                           document_category="labs")  # fmt: skip


def _reasons(fact):
    return fact["metadata"].get("unverified_reasons", [])


# ── lab rows: with pipes, without pipes, other padding ──────────────────


@pytest.mark.parametrize(
    "evidence",
    [
        "Hemoglobín 135 g/l 120 - 160",  # cells joined with single spaces
        "| Hemoglobín | 135 | g/l | 120 - 160 |",  # pipes, other padding
        "|Hemoglobín|135|g/l|120 - 160|",  # no padding at all
        "Hemoglobín | 135 | g/l",  # part of the row
    ],
)
def test_lab_row_quoted_with_or_without_pipes_is_machine(evidence):
    fact = _lab(evidence)
    assert fact["verification"] == "machine", _reasons(fact)
    assert fact["value_num"] == 135
    # identical padding stays on the exact path, any other on the table path
    assert fact["metadata"].get("evidence_match") in (None, "table_row")
    assert fact["evidence"] == verifier.ws(evidence)  # stored as quoted
    assert fact["metadata"]["verifier"] == verifier.VERIFIER_VERSION >= 7


def test_cells_joined_with_single_spaces_take_the_table_path():
    assert _lab("Hemoglobín 135 g/l")["metadata"]["evidence_match"] == "table_row"
    assert _med("Testoplatina 70 mg i.v.")["derived"]["evidence_match"] == "table_row"


def test_exact_quote_keeps_the_exact_path_and_no_marker():
    fact = _lab("Odber: 3.4.2031", label="Odber", value="3", unit=None, ref=None)
    assert "evidence_not_found" not in _reasons(fact)
    assert "evidence_match" not in fact["metadata"]


def test_plt_row_verifies_on_its_own_row():
    fact = _lab("Trombocyty 250 10^9/l", label="Trombocyty", value="250", unit="10^9/l",
                ref="150 - 400")  # fmt: skip
    assert fact["verification"] == "machine", _reasons(fact)


# ── negatives: nothing that is not printed in this row ever verifies ────


@pytest.mark.parametrize(
    ("evidence", "kw"),
    [
        # a value of ANOTHER row next to this row's label (never printed so)
        ("Hemoglobín 250 g/l", {"value": "250"}),
        # the quote joins two rows: label of one, value of the other
        (
            "g/l 120 - 160 Trombocyty 250",
            {"label": "Trombocyty", "value": "250", "unit": None, "ref": None},
        ),
        (
            "135 | g/l | 120 - 160 | | Trombocyty",
            {"label": "Trombocyty", "value": "135", "unit": None, "ref": None},
        ),
        # the header row joined with a data row
        ("Ref. rozsah | | Hemoglobín | 135", {"unit": None, "ref": None}),
        # another column's value claimed in the same row (unit column skipped)
        ("Hemoglobín 120 - 160", {"value": "120", "unit": None, "ref": None}),
    ],
)
def test_values_of_another_row_or_column_never_verify(evidence, kw):
    fact = _lab(evidence, **kw)
    assert fact["verification"] == "unverified"
    assert "evidence_not_found" in _reasons(fact)


def test_a_claimed_value_from_another_row_fails_the_value_rule():
    # the evidence is this row, verbatim; the claimed value is the next row's
    fact = _lab("Hemoglobín 135 g/l 120 - 160", value="250")
    assert "value_not_in_evidence" in _reasons(fact)
    assert fact["verification"] == "unverified"


@pytest.mark.parametrize(
    "page_row",
    ["| Hemoglobín | 1350 | g/l |", "| Hemoglobín | 135,5 | g/l |", "| Hemoglobín | 2135 | g/l |"],
)
def test_a_quote_never_cuts_a_number(page_row):
    page = "\n".join(["Odber: 3.4.2031", page_row])
    for evidence in ("Hemoglobín 135", "| Hemoglobín | 135", "135 g/l"):
        fact = _lab(evidence, unit=None, ref=None, page=page)
        assert "evidence_not_found" in _reasons(fact), (page_row, evidence)


def test_other_rules_still_apply_on_a_table_row():
    # birth date and date not printed: unchanged rules
    births = verifier.verify(
        {"label_as_printed": "Hemoglobín", "value": "135", "comparator": None,
         "unit_as_printed": "g/l", "ref_range_as_printed": None, "flag_as_printed": None,
         "date_as_printed": "3.4.2031", "date_evidence": "Odber: 3.4.2031",
         "date_role": "sample", "evidence": "Hemoglobín 135 g/l", "page_number": 1},
        page_text=LAB_PAGE, vocab=VOCAB, report_date="2031-04-03", birth_dates=["2031-04-03"],
        document_category="labs",
    )  # fmt: skip
    assert "birth_date" in _reasons(births)
    fact = verifier.verify(
        {"label_as_printed": "Hemoglobín", "value": "135", "comparator": None,
         "unit_as_printed": "g/l", "ref_range_as_printed": None, "flag_as_printed": None,
         "date_as_printed": "9.4.2031", "date_evidence": "9.4.2031",
         "date_role": "sample", "evidence": "Hemoglobín 135 g/l", "page_number": 1},
        page_text=LAB_PAGE, vocab=VOCAB, report_date="2031-04-03", document_category="labs",
    )  # fmt: skip
    assert "date_not_printed" in _reasons(fact)


# ── multi-line cell ──────────────────────────────────────────────────────

WRAPPED_PAGE = "\n".join([
    "| Parameter | Výsledok | Jednotka |",
    "|---|---|---|",
    "| Hemoglobín (venózna",
    "krv) | 135 | g/l |",
    "| Trombocyty<br>spolu | 250 | 10^9/l |",
])  # fmt: skip


@pytest.mark.parametrize(
    ("evidence", "label", "value", "unit"),
    [
        ("Hemoglobín (venózna krv) 135 g/l", "Hemoglobín", "135", "g/l"),
        ("| Hemoglobín (venózna krv) | 135 | g/l |", "Hemoglobín", "135", "g/l"),
        ("Trombocyty spolu 250 10^9/l", "Trombocyty", "250", "10^9/l"),
        ("| Trombocyty<br>spolu | 250 |", "Trombocyty", "250", None),
    ],
)
def test_a_cell_wrapped_over_lines_or_br_is_one_row(evidence, label, value, unit):
    fact = _lab(evidence, label=label, value=value, unit=unit, ref=None, page=WRAPPED_PAGE)
    assert "evidence_not_found" not in _reasons(fact), _reasons(fact)
    assert "value_not_in_evidence" not in _reasons(fact)


def test_a_wrapped_row_still_never_joins_the_next_row():
    fact = _lab("krv) 135 g/l Trombocyty", label="Trombocyty", value="135", unit=None, ref=None,
                page=WRAPPED_PAGE)  # fmt: skip
    assert "evidence_not_found" in _reasons(fact)


def test_table_rows_and_table_ws():
    assert verifier.table_ws("|a|  b |\n|---|:--:|\n| c |") == "a b c"
    assert verifier.table_rows(WRAPPED_PAGE) == [
        "Parameter Výsledok Jednotka",
        "Hemoglobín (venózna krv) 135 g/l",
        "Trombocyty spolu 250 10^9/l",
    ]
    assert verifier.evidence_match("", LAB_PAGE) is None
    assert verifier.evidence_match("Odber: 3.4.2031", LAB_PAGE) == "exact"


# ── clinical rows: dose and lesion size ──────────────────────────────────

CLIN_PAGE = "\n".join([
    "Liečba 12.5.2031",
    "| Liek         | Dávka  | Jednotka | Cesta |",
    "|--------------|--------|----------|-------|",
    "| Testoplatina |  70    | mg       | i.v.  |",
    "| Inventamab   |  400   | mg       | i.v.  |",
    "",
    "| Ložisko | Veľkosť | Jednotka |",
    "|---------|---------|----------|",
    "| L1      | 18      | mm       |",
    "| L2      | 27      | mm       |",
])  # fmt: skip


def _med(evidence, **kw):
    cand = {"kind": "medications", "drug_as_printed": "Testoplatina", "dose_as_printed": "70",
            "unit_as_printed": "mg", "route_as_printed": "i.v.", "start_date_as_printed": None,
            "end_date_as_printed": None, "status": "administered", "cycle_as_printed": None,
            "evidence": evidence, "page_number": 1}  # fmt: skip
    cand.update(kw)
    return verifier_clinical.verify_item(cand, page_text=CLIN_PAGE, vocab=VOCAB)


def _lesion(evidence, **kw):
    cand = {"kind": "lesions", "lesion_as_printed": "L1", "size_as_printed": "18",
            "unit_as_printed": "mm", "date_as_printed": None, "description_as_printed": None,
            "evidence": evidence, "page_number": 1}  # fmt: skip
    cand.update(kw)
    return verifier_clinical.verify_item(
        cand,
        page_text=CLIN_PAGE,
        vocab=VOCAB,
        report_date="2031-05-12",
        document_category="imaging",
    )


@pytest.mark.parametrize(
    "evidence",
    ["Testoplatina 70 mg i.v.", "| Testoplatina | 70 | mg | i.v. |", "|Testoplatina|70|mg|"],
)
def test_clinical_dose_row_with_or_without_pipes(evidence):
    item = _med(evidence, route_as_printed=None if "i.v." not in evidence else "i.v.")
    assert item["verification"] == "machine", item["reasons"]
    assert item["derived"]["dose_value"] == 70
    assert item["evidence"] == verifier.ws(evidence)
    assert verifier_clinical.CLINICAL_VERIFIER_VERSION == 14


@pytest.mark.parametrize("evidence", ["L1 18 mm", "| L1 | 18 | mm |"])
def test_clinical_lesion_row_with_or_without_pipes(evidence):
    item = _lesion(evidence)
    assert "evidence_not_found" not in item["reasons"], item["reasons"]
    assert "size_not_in_evidence" not in item["reasons"]
    assert "unit_not_in_evidence" not in item["reasons"]
    assert item["derived"]["size_mm"] == 18


@pytest.mark.parametrize(
    ("evidence", "kw", "reason"),
    [
        # dose of the next row with this row's drug
        ("Testoplatina 400 mg i.v.", {"dose_as_printed": "400"}, "evidence_not_found"),
        # quote joining two rows
        (
            "i.v. Inventamab 400",
            {"drug_as_printed": "Inventamab", "dose_as_printed": "70", "route_as_printed": None},
            "evidence_not_found",
        ),
        # verbatim row, dose claimed from another row
        ("Testoplatina 70 mg i.v.", {"dose_as_printed": "400"}, "dose_not_in_evidence"),
    ],
)
def test_clinical_dose_of_another_row_never_verifies(evidence, kw, reason):
    item = _med(evidence, **kw)
    assert item["verification"] == "unverified"
    assert reason in item["reasons"]


@pytest.mark.parametrize(
    ("evidence", "kw", "reason"),
    [
        ("L1 27 mm", {"size_as_printed": "27"}, "evidence_not_found"),
        (
            "18 mm | | L2 | 27",
            {"lesion_as_printed": "L2", "size_as_printed": "18"},
            "evidence_not_found",
        ),
        ("L1 18 mm", {"size_as_printed": "27"}, "size_not_in_evidence"),
    ],
)
def test_clinical_lesion_size_of_another_row_never_verifies(evidence, kw, reason):
    item = _lesion(evidence, **kw)
    assert item["verification"] == "unverified"
    assert reason in item["reasons"]

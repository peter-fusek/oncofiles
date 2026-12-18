"""Multi-day / multi-column lab tables (#1426, ``llm-extract-v13``, lab
``VERIFIER_VERSION`` 11).

A table prints one column per sampling day: the header line holds the dates,
each row one value per date. The model must take the value from the column of
the date it gives; the verifier checks it generically (cells and dates only).

Synthetic values and 2027+ dates only. Table lines are built from short pieces
so no fixture line carries a run of measurement numbers.
"""

from __future__ import annotations

from oncofiles.curated import lab_store, llm_extract, verifier
from oncofiles.curated.facts_rules import Vocabulary

VOCAB = Vocabulary.from_rows(
    [
        {"code": "FT", "category": "lab", "unit_canonical": "mmol/l",
         "aliases": ["Faktor T"], "unit_conversions": {}},
        {"code": "FU", "category": "lab", "unit_canonical": "g/l",
         "aliases": ["Faktor U"], "unit_conversions": {}},
    ]
)  # fmt: skip

DAYS = ["3.5.2027", "4.5.2027", "5.5.2027"]
T_VALUES = ["4,1", "4,6", "5,2"]
U_VALUES = ["71", "68", "74"]
D_A, D_B, D_C = DAYS
T_A, T_B, T_C = T_VALUES


def two(seq: list[str]) -> list[str]:
    return seq[:-1]


def pipe(*cells: str) -> str:
    return "| " + " | ".join(cells) + " |"


def spaced(*cells: str) -> str:
    return "    ".join(cells)


def pipe_page(days=DAYS, t=T_VALUES, u=U_VALUES) -> tuple[str, str]:
    row = pipe("Faktor T", *t, "mmol/l")
    lines = [
        "Biochémia",
        pipe("Vyšetrenie", *days, "Jednotka"),
        "|" + "---|" * (len(days) + 2),
        row,
        pipe("Faktor U", *u, "g/l"),
    ]
    return "\n".join(lines), row


def spaced_page(days=DAYS, t=T_VALUES) -> tuple[str, str]:
    row = spaced("Faktor T", *t, "mmol/l")
    lines = ["Odobrané v dňoch:", spaced("Vyšetrenie", *days, "Jednotka"), "", row]
    return "\n".join(lines), row


def cand(value: str, day: str, evidence: str, **kw) -> dict:
    return {
        "label_as_printed": "Faktor T", "value": value, "comparator": None,
        "unit_as_printed": "mmol/l", "ref_range_as_printed": None, "flag_as_printed": None,
        "date_as_printed": day, "date_role": "sample", "date_evidence": day,
        "evidence": evidence, **kw,
    }  # fmt: skip


def check(c: dict, page: str) -> dict:
    return verifier.verify(c, page_text=page, vocab=VOCAB)


def reasons(fact: dict) -> list[str]:
    return fact["metadata"].get("unverified_reasons", [])


# ── the right column verifies, another column does not ──────────────────


def test_markdown_table_each_column_verifies_with_its_own_date():
    page, row = pipe_page()
    for value, day in zip(T_VALUES, DAYS, strict=True):
        fact = check(cand(value, day, row), page)
        assert fact["verification"] == "machine", (value, day, fact["metadata"])
        assert fact["metadata"]["column_checked"] is True
        assert fact["occurred_at"].startswith("2027-05-0")


def test_markdown_table_value_of_another_column_is_column_mismatch():
    page, row = pipe_page()
    fact = check(cand(T_C, D_A, row), page)
    assert fact["verification"] == "unverified"
    assert reasons(fact) == ["column_mismatch"]
    fact = check(cand(T_A, D_B, row), page)
    assert reasons(fact) == ["column_mismatch"]


def test_whitespace_table_right_and_wrong_column():
    page, row = spaced_page()
    assert check(cand(T_B, D_B, row), page)["verification"] == "machine"
    assert reasons(check(cand(T_B, D_C, row), page)) == ["column_mismatch"]


def test_two_date_header_works_too():
    page, row = pipe_page(days=two(DAYS), t=two(T_VALUES), u=two(U_VALUES))
    assert check(cand(T_B, D_B, row), page)["verification"] == "machine"
    assert reasons(check(cand(T_B, D_A, row), page)) == ["column_mismatch"]


def test_a_date_that_is_no_column_date_is_column_mismatch():
    """The model dated a multi-day row by another printed date (the sampling
    line, the document date printed in the header): not a column's date."""
    page, row = pipe_page()
    page = "Odber: 9.5.2027 07:00\n" + page
    fact = check(cand(T_A, "9.5.2027 07:00", row,
                      date_evidence="Odber: 9.5.2027 07:00"), page)  # fmt: skip
    assert reasons(fact) == ["column_mismatch"]


def test_header_date_with_a_time_counts_by_day():
    days = ["3.5.2027 07:10", "4.5.2027 07:20"]
    page, row = pipe_page(days=days, t=two(T_VALUES), u=two(U_VALUES))
    fact = check(cand(T_B, days[1], row), page)
    assert fact["verification"] == "machine", fact["metadata"]


def test_flag_inside_the_value_cell_still_matches():
    page, row = pipe_page(t=[T_A, T_B + " H", T_C])
    fact = check(cand(T_B, D_B, row, flag_as_printed="H"), page)
    assert fact["verification"] == "machine", fact["metadata"]


# ── ambiguous structures: no new reason ─────────────────────────────────


def test_cell_counts_that_differ_add_nothing():
    """The header names no unit column: the cells cannot be aligned."""
    row = pipe("Faktor T", *T_VALUES, "mmol/l")
    page = "\n".join([pipe("Vyšetrenie", *DAYS), "|---|---|---|---|", row])
    fact = check(cand(T_C, D_A, row), page)
    assert "column_mismatch" not in reasons(fact)
    assert "column_checked" not in fact["metadata"]


def test_no_header_adds_nothing():
    row = pipe("Faktor T", *T_VALUES, "mmol/l")
    page = "\n".join(["Odber: 3.5.2027", pipe("Vyšetrenie", "A", "B", "C", "Jednotka"), row])
    fact = check(cand(T_C, D_A, row, date_evidence="Odber: 3.5.2027"), page)
    assert fact["verification"] == "machine", fact["metadata"]


def test_a_header_date_printed_twice_adds_nothing():
    page, row = pipe_page(days=[D_A, D_A, D_B])
    fact = check(cand(T_C, D_A, row), page)
    assert "column_mismatch" not in reasons(fact)


def test_the_header_of_another_table_is_not_used():
    """A plain line between two markdown tables ends the first table."""
    head, _ = pipe_page()
    row = pipe("Faktor T", *T_VALUES, "mmol/l")
    page = "\n".join([head, "Ďalšie vyšetrenia", row])
    fact = check(cand(T_C, D_A, row), page)
    assert "column_mismatch" not in reasons(fact)


def test_evidence_on_several_lines_adds_nothing():
    page, row = pipe_page()
    page = page + "\n" + page  # the same table printed twice on the page
    fact = check(cand(T_C, D_A, row), page)
    assert "column_mismatch" not in reasons(fact)


def test_ordinary_lines_are_untouched():
    """A one-result line with a range under a sampling line is no table row."""
    line = spaced("S-Faktor T", T_A, "mmol/l", "3,9 - 5,6")
    page = "Odber: 3.5.2027 07:40\n" + line
    c = cand(T_A, "3.5.2027 07:40", line, label_as_printed="S-Faktor T",
             ref_range_as_printed="3,9 - 5,6", date_evidence="Odber: 3.5.2027 07:40")  # fmt: skip
    vocab = Vocabulary.from_rows([{"code": "FT", "category": "lab", "unit_canonical": "mmol/l",
                                   "aliases": ["S-Faktor T"], "unit_conversions": {}}])  # fmt: skip
    fact = verifier.verify(c, page_text=page, vocab=vocab)
    assert fact["verification"] == "machine", fact["metadata"]
    assert "column_checked" not in fact["metadata"]


def test_column_check_direct_answers():
    page, row = pipe_page()
    assert verifier.column_check(row, T_A, "2027-05-03", page) is True
    assert verifier.column_check(row, T_A, "2027-05-04", page) is False
    assert verifier.column_check(row, T_A, "2027-06-01", page) is False
    header = pipe("Vyšetrenie", *DAYS, "Jednotka")
    assert verifier.column_check(header, D_A, "2027-05-03", page) is None
    assert verifier.column_check(row, None, "2027-05-03", page) is None
    assert verifier.column_check("Faktor X", "1", "2027-05-03", page) is None


# ── prompt, example, versions ───────────────────────────────────────────


def test_prompt_rule_and_worked_example():
    prompt = llm_extract.SYSTEM_PROMPT
    assert "one column per sampling day" in prompt
    assert "never the document date" in prompt
    tables = [(page, facts) for _t, page, facts in llm_extract.EXAMPLES
              if "Vyšetrenie |" in page]  # fmt: skip
    assert len(tables) == 1
    page, facts = tables[0]
    assert len(facts) >= 2 and len({f["date_as_printed"] for f in facts}) == len(facts)
    vocab = Vocabulary.from_rows([{"code": "EXT", "category": "lab", "unit_canonical": "mmol/l",
                                   "aliases": [facts[0]["label_as_printed"]],
                                   "unit_conversions": {}}])  # fmt: skip
    for item in facts:
        assert item["date_evidence"] == item["date_as_printed"]
        fact = verifier.verify(item, page_text=page, vocab=vocab)
        assert fact["verification"] == "machine", fact["metadata"]
        assert fact["metadata"]["column_checked"] is True
        swapped = {**item, "value": next(o["value"] for o in facts if o is not item)}
        assert "column_mismatch" in reasons(verifier.verify(swapped, page_text=page, vocab=vocab))


def test_versions_bumped_and_reason_listed():
    assert llm_extract.EXTRACTOR_VERSION == "llm-extract-v15"
    assert lab_store.WRITER_VERSION == "llm-lab-v15"
    assert verifier.VERIFIER_VERSION == 11
    assert "column_mismatch" in verifier.REASONS
    assert "column_mismatch" in llm_extract.diag_reason_codes()
    assert "column_mismatch" not in verifier.VOCAB_REASONS


def test_dates_that_are_not_adjacent_columns_add_nothing():
    """A sampling / received line laid out as cells is no day-column header."""
    row = spaced("Faktor T", T_A, "mmol/l", T_B)
    page = "\n".join([spaced("Odber", D_A, "Prijaté", D_B), row])
    fact = check(cand(T_A, D_B, row), page)
    assert "column_mismatch" not in reasons(fact)

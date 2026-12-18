"""A biomarker's method from its own printed line (#1447, clinical verifier 18,
``llm-clinical-v24``).

A result table stands under its method heading; the model used to stitch the
heading and the row with " ... " to get the method inside the evidence, and a
stitched quote is on no page. Now the item quotes the whole row and names the
heading line in ``method_evidence``; the verifier accepts the method when that
line is on the page and holds it. Everything here is invented (2031+).
"""

from __future__ import annotations

from oncofiles.curated import llm_extract_clinical as lx
from oncofiles.curated import verifier_clinical as vc
from oncofiles.curated.facts_rules import Vocabulary

VOCAB = Vocabulary.from_rows(
    [
        {"code": "KRAS", "category": "genetic_variant", "unit_canonical": None,
         "aliases": ["KRAS"], "unit_conversions": {}},
        {"code": "BRAF", "category": "genetic_variant", "unit_canonical": None,
         "aliases": ["BRAF"], "unit_conversions": {}},
    ]
)  # fmt: skip

PAGE = "\n".join([
    "Molekulovo-genetické vyšetrenie nádorového tkaniva",
    "Metóda: NGS panel somatických variantov",
    "| Gén | Variant | Proteín | VAF | Hodnotenie |",
    "|---|---|---|---|---|",
    "| KRAS | c.35G>T | p.G12V | 22 % | patogénny variant |",
    "| BRAF | - | - | - | variant nezistený |",
])  # fmt: skip
ROW = "| KRAS | c.35G>T | p.G12V | 22 % | patogénny variant |"
METHOD_LINE = "Metóda: NGS panel somatických variantov"


def _verify(**over):
    cand = {
        "kind": "biomarkers", "page_number": 1, "marker_as_printed": "KRAS",
        "variant_as_printed": "c.35G>T", "result_as_printed": "patogénny variant",
        "method_as_printed": "NGS", "method_evidence": METHOD_LINE, "date_as_printed": None,
        "evidence": ROW, **over,
    }  # fmt: skip
    return vc.verify_item(cand, page_text=PAGE, vocab=VOCAB, report_date="2031-05-15",
                          document_category="genetics")  # fmt: skip


def test_method_from_its_heading_line_verifies_the_row():
    item = _verify()
    assert item["verification"] == "machine", item["reasons"]
    assert item["derived"]["method_evidence_from"] == "method_line"


def test_without_the_method_line_the_method_still_fails():
    item = _verify(method_evidence=None)
    assert "method_not_in_evidence" in item["reasons"]
    assert "method_evidence_from" not in item["derived"]


def test_a_method_line_not_on_the_page_is_named():
    item = _verify(method_evidence="Metóda: PCR a NGS")
    assert {"method_not_in_evidence", "method_evidence_not_found"} <= set(item["reasons"])


def test_a_method_line_that_does_not_hold_the_method_does_not_count():
    item = _verify(method_evidence="Molekulovo-genetické vyšetrenie nádorového tkaniva")
    assert item["reasons"] == ["method_not_in_evidence"]


def test_a_method_inside_the_evidence_needs_no_line():
    page = "Molekulová genetika: KRAS c.35G>T mutácia (NGS)."
    cand = {
        "kind": "biomarkers", "page_number": 1, "marker_as_printed": "KRAS",
        "variant_as_printed": "c.35G>T", "result_as_printed": "mutácia",
        "method_as_printed": "NGS", "method_evidence": None, "evidence": page,
    }  # fmt: skip
    item = vc.verify_item(cand, page_text=page, vocab=VOCAB, report_date="2031-05-15",
                          document_category="genetics")  # fmt: skip
    assert item["verification"] == "machine", item["reasons"]
    assert "method_evidence_from" not in item["derived"]


def test_stitched_evidence_still_fails():
    item = _verify(evidence=f"{METHOD_LINE} ... {ROW}", method_evidence=None)
    assert "evidence_not_found" in item["reasons"]


def test_only_printed_document_requests_ask_for_the_method_line():
    for profile in (lx.ONCOLOGY, lx.GENERAL):
        assert "method_evidence" in lx.fields_of("biomarkers", profile)
        assert "method_evidence" in lx.SYSTEM_PROMPTS[profile]
        assert 'never join two with " ... "' in lx.SYSTEM_PROMPTS[profile]
    assert "method_evidence" not in lx.fields_of("biomarkers", lx.TRANSCRIPT)
    assert "method_evidence" not in lx.TRANSCRIPT_SYSTEM_PROMPT
    assert "method_evidence_not_found" in vc.REASONS


def test_the_table_example_quotes_whole_rows_and_one_variant_form():
    answer = dict(lx.EXAMPLES)[lx._EX13]
    rows = lx._EX13.splitlines()
    for it in answer["biomarkers"]:
        assert it["evidence"] in rows and it["evidence"].startswith("|")
        assert it["method_evidence"] == rows[1]
        assert " | " not in (it["variant_as_printed"] or "")

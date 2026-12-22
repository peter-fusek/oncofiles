"""Dates with a Roman-numeral month (#1168) and the compare's summary baseline.

A Roman month (I–XII, any case, optional spaces after the dots) reads exactly
like its numeric month in every dotted day.month.year reader. Two-digit years
only where the existing anchoring rules allow them. Synthetic data only
(invented values and labels, dates 2031+)."""

from __future__ import annotations

import pytest

from oncofiles.curated import classify, reocr, roman_month
from oncofiles.curated import reocr_compare as rc
from oncofiles.curated import reread_verify as rv
from oncofiles.curated import verifier as v
from oncofiles.curated import verifier_clinical as vc
from oncofiles.curated.facts_rules import Vocabulary, parse_bory, parse_inline_results
from oncofiles.curated.reocr import Reread
from tests.helpers import CappedReads

# ── the shared helper ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("printed", "numeric"),
    [
        ("21.XI.2031", "21.11.2031"),
        ("3. IV. 2032", "3.4.2032"),
        ("12.vii.33", "12.7.33"),
        ("1.viii.2034", "1.8.2034"),
        ("9.IX.2035", "9.9.2035"),
        ("30. xii. 2036", "30.12.2036"),
        ("3.V.–9.V.2031", "3.5.–9.5.2031"),
    ],
)
def test_a_roman_month_reads_as_its_number(printed, numeric):
    assert roman_month.normalise(printed) == numeric


@pytest.mark.parametrize(
    "text",
    [
        "Štádium IV. podľa klasifikácie",  # a stage, no day before it
        "bod 2. I. kategória",  # an enumeration, no year after it
        "4.XIII.2031",  # no month XIII
        "kontrola 5.3.2031",  # no Roman numeral at all
        "Testovacia ambulancia II.",
    ],
)
def test_text_without_a_roman_date_is_unchanged(text):
    assert roman_month.normalise(text) == text


def test_a_month_on_its_own_only_with_month_only():
    assert roman_month.normalise("od XI.2031") == "od XI.2031"
    assert roman_month.normalise("od XI.2031", month_only=True) == "od 11.2031"
    # a full date first, never read as a month on its own
    assert roman_month.normalise("21.XI.2031", month_only=True) == "21.11.2031"
    assert roman_month.normalise("XI.31", month_only=True) == "XI.31"  # 4-digit years only


# ── re-OCR loss guard and the compare: reocr._tokens / _date_key ────────


def test_reocr_tokens_read_a_roman_date_as_the_same_day():
    nums, dates = reocr._tokens("Kontrola 21.XI.2031, Hb 131")
    assert dates == {"21.11.2031"} and nums == {"131"}
    assert reocr._date_key("21. XI. 2031") == reocr._date_key("21.11.2031")
    assert reocr._date_key("12.vii.33") == "12.7.33"  # a 2-digit year stays as printed
    loss = reocr.token_loss("Kontrola 21.XI.2031", "Kontrola 21.11.2031")
    assert loss["missing_dates"] == 0 and loss["missing_numbers"] == 0


# ── classification: classify.date_in_text / month_in_text ───────────────


def test_classify_date_in_text_accepts_a_roman_month():
    assert classify.date_in_text("2031-11-21", "Prepúšťacia správa 21. XI. 2031")
    assert classify.date_in_text("2032-04-03", "dňa 3.iv.2032")
    assert not classify.date_in_text("2031-11-22", "dňa 21.XI.2031")


def test_classify_two_digit_years_keep_the_existing_rule():
    # like "12.07.33" (accepted) and "12.7.33" (not accepted) today
    assert classify.date_in_text("2033-07-12", "12.07.33")
    assert not classify.date_in_text("2033-07-12", "12.7.33")
    assert not classify.date_in_text("2033-07-12", "12.vii.33")


def test_classify_month_in_text_accepts_a_roman_month_on_its_own_only():
    assert classify.month_in_text("2031-11", "Očkovanie XI.2031")
    assert classify.month_in_text("2031-11", "Očkovanie xi. 2031")
    assert not classify.month_in_text("2031-11", "Očkovanie 21.XI.2031")  # a full date
    assert not classify.month_in_text("2031-11", "narodená XI.2031")  # birth context


# ── lab verifier and re-read checks ──────────────────────────────────────


def test_reread_date_printed_finds_a_roman_date():
    assert rv.date_printed("2031-11-21", "Odber 21.XI.2031")
    assert rv.date_printed("2031-11-21", "Odber 21. xi. 31")
    assert not rv.date_printed("2031-11-22", "Odber 21.XI.2031")


def test_lab_verifier_date_parsers_read_a_roman_month():
    assert v.parse_printed_date("21.XI.2031 07:40") == "2031-11-21T07:40"
    assert v.parse_printed_range("3.V.–9.V.2031")[:2] == ("2031-05-03", "2031-05-09")
    assert v.date_exactly_printed("2031-11-21", "Odber: 21. XI. 2031")
    key = v.parse_printed_range("3.5.–9.5.2031")[2]
    assert v.range_printed(key, "Lab 3.V.–9.V.2031: …")


def test_lab_verifier_two_digit_year_only_when_anchored():
    assert v.anchor_two_digit_year("12.vii.33", "Kontrola 12.VII.2033", None) == (
        "2033-07-12", "page",
    )  # fmt: skip
    assert v.anchor_two_digit_year("12.vii.33", "Kontrola 12.vii.33", None) is None


LAB_VOCAB = Vocabulary.from_rows(
    [{"code": "CRP", "category": "lab", "unit_canonical": "mg/L", "aliases": ["CRP"],
      "unit_conversions": {}},
     {"code": "GLU", "category": "lab", "unit_canonical": "mmol/L", "aliases": ["GLU"],
      "unit_conversions": {}}]
)  # fmt: skip
LAB_PAGE = "Ambulantná správa\nKontrola 14.XI.2031.\nLab. z 12.XI.2031: CRP 17,3 mg/l"


def test_lab_verifier_a_roman_sampling_date_is_machine():
    cand = {"label_as_printed": "CRP", "value": "17,3", "comparator": None,
            "unit_as_printed": "mg/l", "ref_range_as_printed": None, "flag_as_printed": None,
            "date_as_printed": "12.11.2031", "date_role": "sample",
            "date_evidence": "Lab. z 12.XI.2031", "evidence": "CRP 17,3 mg/l",
            "page_number": 1}  # fmt: skip
    f = v.verify(cand, page_text=LAB_PAGE, vocab=LAB_VOCAB, report_date="2031-11-14",
                 document_category="report")  # fmt: skip
    assert f["verification"] == "machine", f["metadata"]
    assert f["occurred_at"] == "2031-11-12"
    as_printed = v.verify({**cand, "date_as_printed": "12.XI.2031"}, page_text=LAB_PAGE,
                          vocab=LAB_VOCAB, report_date="2031-11-14",
                          document_category="report")  # fmt: skip
    assert as_printed["verification"] == "machine", as_printed["metadata"]


# ── clinical verifier ────────────────────────────────────────────────────


def test_clinical_parse_any_date_reads_a_roman_month():
    assert vc.parse_any_date("3. IV. 2032") == ("2032-04-03", "day")
    assert vc.parse_any_date("XI.2031") == ("2031-11", "month")


CLIN_PAGE = "Kontrola 21.XI.2031\nDg.: Testóm pečene, zistený 21.XI.2031\nTestoplatina 70 mg i.v."


def _diag(**kw):
    base = {"kind": "diagnoses", "text_as_printed": "Testóm pečene", "code_as_printed": None,
            "date_as_printed": "21.XI.2031", "role": "primary", "site_as_printed": None,
            "stage_as_printed": None, "evidence": "Dg.: Testóm pečene, zistený 21.XI.2031",
            "page_number": 1}  # fmt: skip
    return {**base, **kw}


def _clin(cand, **kw):
    return vc.verify_item(cand, page_text=CLIN_PAGE, vocab=Vocabulary.from_rows([]),
                          report_date="2031-11-21", birth_dates={"2031-01-02"}, **kw)  # fmt: skip


def test_clinical_verifier_a_roman_date_is_printed_and_dated():
    item = _clin(_diag())
    assert item["verification"] == "machine", item["reasons"]
    numeric = _clin(_diag(date_as_printed="21.11.2031"))
    assert numeric["verification"] == "machine", numeric["reasons"]
    assert "date_not_printed" in _clin(_diag(date_as_printed="22.XI.2031"))["reasons"]


def test_clinical_verifier_a_roman_date_is_no_number():
    med = {"kind": "medications", "drug_as_printed": "Testoplatina", "dose_as_printed": "21",
           "unit_as_printed": "mg", "route_as_printed": None, "start_date_as_printed": None,
           "end_date_as_printed": None, "status": "administered", "cycle_as_printed": None,
           "evidence": "Testoplatina mg 21.XI.2031", "page_number": 1}  # fmt: skip
    page = "Testoplatina mg 21.XI.2031"
    item = vc.verify_item(med, page_text=page, vocab=Vocabulary.from_rows([]),
                          report_date="2031-11-21", birth_dates={"2031-01-02"})  # fmt: skip
    # "21" is the day of a date, not a dose
    assert item["reasons"] == ["dose_not_in_evidence"]


# ── lab rule parsers (facts_rules) ───────────────────────────────────────


def test_rule_parsers_read_a_roman_sampling_date():
    bory = ["Odber: 21.XI.2031 07:40\nCRP ... 17,3 [mg/l] {0 - 5}"]
    facts = parse_bory(bory, LAB_VOCAB)
    assert facts and facts[0]["occurred_at"].startswith("2031-11-21")
    inline = ["Kontrola.\nLab 12. XI. 2031: CRP 17,3; GLU 5,4"]
    facts = parse_inline_results(inline, LAB_VOCAB, report_date="2031-11-14")
    assert {f["code"] for f in facts} == {"CRP", "GLU"}
    assert all(f["occurred_at"] == "2031-11-12" for f in facts)
    # the evidence stays the line as printed
    assert all("12. XI. 2031" in f["evidence"] for f in facts)


# ── re-OCR compare: a summary baseline is flagged ───────────────────────


SUMMARY = (
    "---\ndoc_date: 2031-11-21\ndoc_type: Report\n---\n\n"
    "Kontrola 21.XI.2031, Hb 131.\n\nNo raw OCR is kept; the content above was read "
    "from the page images.\n"
)
LOCAL = "---\ndoc_date: 2031-11-21\nocr_engine: qwen-local\n---\n\n<!-- page 1 -->\nHb 131\n"


def test_baseline_kind_flags_a_summary():
    assert reocr.baseline_kind(LOCAL) == ("transcription", [])
    kind, reasons = reocr.baseline_kind(SUMMARY)
    assert kind == "summary" and reasons == ["not_local_engine", "no_raw_ocr_kept"]
    with_engine = SUMMARY.replace("doc_type: Report", "ocr_engine: qwen-local")
    assert reocr.baseline_kind(with_engine) == ("summary", ["no_raw_ocr_kept"])


class _Drive(CappedReads):
    def __init__(self, files):
        self.files = files

    def download(self, file_id):
        return self.files[file_id]


async def test_compare_reports_the_baseline_kind(db):
    vocab = Vocabulary.from_rows(await db.fact_code_vocabulary())

    def read(name, content, mime="", **kw):
        return Reread(["Kontrola 21.11.2031, Hb 131."], "vision2", "qwen-local", dpi=[150, 220])

    row = {"id": 7, "filename": "20311121_Synth_7.pdf", "gdrive_id": "src",
           "mime_type": "application/pdf", "category": "report",
           "structured_metadata": {"curated": {"sidecar_id": "side"}}}  # fmt: skip
    res = rc.compare_one(_Drive({"side": SUMMARY.encode(), "src": b"%PDF"}), row, vocab,
                         reader=read)  # fmt: skip
    assert res["baseline"] == "summary"
    assert res["baseline_reasons"] == ["not_local_engine", "no_raw_ocr_kept"]
    assert res["totals"]["dates_same"] == 1  # the Roman date is the same day
    res = rc.compare_one(_Drive({"side": LOCAL.encode(), "src": b"%PDF"}), row, vocab,
                         reader=read)  # fmt: skip
    assert res["baseline"] == "transcription" and res["baseline_reasons"] == []

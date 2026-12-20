"""#1516: a look-alike letter of another script inside a word, solved by the
local model (maintainer 2026-12-20: LLM-first, nothing hard-coded).

* ``LOCAL_LLM_OCR_SCRIPT_RULE``: one sentence in the OCR prompt (after the
  digits rule), ingest and re-OCR; default off = the prompt byte-identical;
* ``LOCAL_LLM_OCR_SCRIPT_RETRY``: a page whose reading holds a word mixing
  scripts is read ONCE more by the same model; the reading with fewer such
  words (and nearly as long) stands; code never changes a letter;
* the extra call counts against the daily page budget; telemetry is counts
  and seconds only; the compare bench takes ``ocr_prompt`` "script",
  "script-retry" or both.

Synthetic data only (invented values, dates 2027+)."""

from __future__ import annotations

import inspect

import pytest

from oncofiles import config
from oncofiles.curated import extract, llm, reocr, reocr_compare, runner
from oncofiles.tools import curated as curated_tools
from tests.test_931_ingest_born_digital_retry import LONG, _ink_pdf

CYR_TE = "\u0442"  # a Cyrillic letter that looks like a Latin "t"
MIXED = LONG.replace("Leukocyty", f"Leukocy{CYR_TE}y")


@pytest.fixture
def model(monkeypatch):
    monkeypatch.setattr(llm, "model_id", lambda: "qwen-local")


def _chat(answers: list[str], calls: list):
    """``llm.chat`` stand-in: answers in order (the last one repeats)."""

    def chat(system, content, **kw):
        calls.append({"system": system, **kw})
        info = kw.get("info")
        if info is not None:
            info.update(finish_reason="stop", completion_tokens=300, reasoning_tokens=0)
        return answers[min(len(calls), len(answers)) - 1]

    return chat


# ── the counter (one implementation) ──


def test_mixed_script_words_counts_words_not_letters():
    assert extract.mixed_script_words(LONG) == 0
    assert extract.mixed_script_words(MIXED) == 1
    assert extract.mixed_script_words(f"{MIXED}\n{MIXED}") == 2
    # a word wholly in one other script is not mixed
    assert extract.mixed_script_words("\u043c\u0430\u043c\u0430 Leukocyty") == 0
    assert reocr_compare.mixed_script_words is extract.mixed_script_words


# ── the prompt rule ──


def test_prompt_rule_is_off_by_default_and_byte_identical(monkeypatch):
    monkeypatch.setattr(config, "OCR_SCRIPT_RULE", False)
    assert extract.ocr_system_prompt() == extract.OCR_SYSTEM_PROMPT
    assert "alphabet" not in reocr.reocr_system_prompt()
    assert "+script" not in extract.ocr_version()


def test_prompt_rule_adds_one_sentence_after_the_digits_rule(monkeypatch):
    monkeypatch.setattr(config, "OCR_SCRIPT_RULE", True)
    prompt = extract.ocr_system_prompt()
    assert prompt.count(extract._SCRIPT_RULE) == 1
    assert prompt.index(extract._DIGITS_RULE_END) < prompt.index(extract._SCRIPT_RULE)
    assert prompt.replace(extract._SCRIPT_RULE, "") == extract.OCR_SYSTEM_PROMPT
    assert extract._SCRIPT_RULE in reocr.reocr_system_prompt()
    assert extract.ocr_version().endswith("+script")


def test_ocr_version_suffixes_follow_the_switches(monkeypatch):
    monkeypatch.setattr(config, "OCR_SCRIPT_RULE", False)
    monkeypatch.setattr(config, "OCR_SCRIPT_RETRY", False)
    base = extract.ocr_version()
    assert extract.ocr_version(script=True) == base + "+script"
    assert extract.ocr_version(script_retry=True) == base + "+script-retry"
    assert extract.ocr_version(script=True, script_retry=True) == base + "+script+script-retry"


# ── the re-read helper ──


def test_no_mixed_word_means_no_second_call():
    text, sr = extract.retry_mixed_script(LONG, lambda: pytest.fail("no re-read"))
    assert text == LONG and not sr.tried


def test_fewer_mixed_words_stand():
    text, sr = extract.retry_mixed_script(MIXED, lambda: LONG)
    assert text == LONG and sr.tried and (sr.before, sr.after) == (1, 0)


@pytest.mark.parametrize(
    "again",
    [
        lambda: MIXED,  # a tie keeps the first reading
        lambda: f"{MIXED}\n{MIXED}",  # more mixed words
        lambda: "Leukocyty",  # fewer mixed words, but far shorter
    ],
)
def test_the_first_reading_stays_otherwise(again):
    text, sr = extract.retry_mixed_script(MIXED, again)
    assert text == MIXED and sr.tried and sr.after == sr.before == 1


def test_a_failed_re_read_keeps_the_first_reading(caplog):
    def boom():
        raise llm.LocalLLMError("synthetic timeout")

    text, sr = extract.retry_mixed_script(MIXED, boom, where="page=1")
    assert text == MIXED and sr.tried
    assert "synthetic timeout" not in caplog.text  # class name only


def test_code_never_rewrites_a_letter():
    src = inspect.getsource(extract.retry_mixed_script)
    assert ".replace(" not in src and "translate(" not in src


# ── ingest ──


def test_ingest_off_reads_once(monkeypatch, model):
    monkeypatch.setattr(config, "OCR_SCRIPT_RETRY", False)
    calls: list = []
    monkeypatch.setattr(llm, "chat", _chat([MIXED, LONG], calls))
    ex = extract.extract("scan.pdf", _ink_pdf())
    assert len(calls) == 1 and CYR_TE in ex.text and ex.script_retry_pages == []


def test_ingest_on_re_reads_a_mixed_page_with_the_same_request(monkeypatch, model):
    monkeypatch.setattr(config, "OCR_SCRIPT_RETRY", True)
    calls: list = []
    monkeypatch.setattr(llm, "chat", _chat([MIXED, LONG], calls))
    ex = extract.extract("scan.pdf", _ink_pdf())
    first, again = calls
    assert first["system"] == again["system"] and first["caller"] == again["caller"]
    assert CYR_TE not in ex.text and ex.script_retry_pages == [1]
    assert (ex.script_mixed_before, ex.script_mixed_after) == (1, 0)
    front = ex.front_matter()  # telemetry never reaches the sidecar
    assert not [k for k in front if k.startswith("script")]
    assert ex.ocr_version.endswith("+script-retry")


def test_the_re_read_counts_against_the_page_budget_and_the_run_report(monkeypatch, model):
    monkeypatch.setattr(config, "OCR_SCRIPT_RETRY", True)
    monkeypatch.setattr(llm, "chat", _chat([MIXED, LONG], []))
    curated_tools._extract_cache.clear()
    counted: list[int] = []
    content = _ink_pdf()
    ex = curated_tools.cached_extract("s.pdf", content, "application/pdf",
                                      on_model_pages=counted.append)  # fmt: skip
    assert counted == [ex.pages + 1]
    report = runner.RunReport(run_id="t", dry_run=True)
    report.count_orientation(ex)
    assert report.ocr["script_retry_pages"] == 1
    assert report.ocr["script_mixed_before"] == 1 and report.ocr["script_mixed_after"] == 0
    assert "script_seconds" in report.ocr
    hit = curated_tools.cached_extract("s.pdf", content, "application/pdf",
                                       on_model_pages=counted.append)  # fmt: skip
    assert hit.script_retry_pages == [] and counted == [ex.pages + 1]  # a hit read nothing


# ── re-OCR and the compare bench ──


@pytest.mark.parametrize(
    ("value", "variant"),
    [
        ("script", (True, None)),
        ("script-retry", (None, True)),
        ("script+script-retry", (True, True)),
        (None, (None, None)),
        ("stamp", (None, None)),
    ],
)
def test_compare_prompt_codes(value, variant):
    assert reocr.ocr_prompt_error(value) is None
    assert reocr.script_variant(value) == variant


def test_re_ocr_re_reads_only_pass_one_whole_pages():
    src = inspect.getsource(reocr._vision_passes)
    assert "def ask_page" in src and "if k != 0 or not script_retry" in src
    assert "retry_mixed_script" in src


def test_audit_redaction_knows_the_new_codes():
    from oncofiles import audit_redaction

    assert {"script", "script-retry", "script+script-retry"} <= set(
        audit_redaction.ENUM_VALUES["ocr_prompt"]
    )

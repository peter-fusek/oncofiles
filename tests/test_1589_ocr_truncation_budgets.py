"""Truncated OCR answers are seen; OCR / classification budgets are settings (#1589).

* ingest OCR and the video frame description read ``finish_reason``: a page /
  frame cut at its answer budget is counted (counts only);
* ``LOCAL_LLM_OCR_TRUNCATION_GUARD=true``: a cut transcription is not kept as
  page text, the document is a per-document error (review), never a run abort,
  and never cached;
* ``LOCAL_LLM_OCR_ANSWER_BUDGET`` / ``LOCAL_LLM_OCR_TIMEOUT_S`` /
  ``CURATED_CLASSIFY_ANSWER_BUDGET`` / ``CURATED_CLASSIFY_TIMEOUT_S``: unset =
  the calls carry exactly today's keywords; set = applied;
* the classification retry is dropped when its doubled timeout would exceed
  ``LOCAL_LLM_GATEWAY_TIMEOUT_S``.

Synthetic data only (invented values, dates 2027+)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from oncofiles import config
from oncofiles.curated import (
    call_budget,
    classify,
    extract,
    llm,
    ocr_cache,
    ocr_mode,
    reocr,
    reocr_child,
    review_codes,
    runner,
    video,
)
from oncofiles.curated.contract import parse_contract
from oncofiles.tools import curated as curated_tools
from tests.test_curated_reocr import _scan_pdf
from tests.test_curated_runner import GOOD, INBOX, README, FakeDrive

PAGE = "Leukocyty 7,93 G/l 4,0 - 11\nOdber 14.03.2027 07:40\nHemoglobin 128 g/l 120 - 160"
WHOLE = "Kontrola 21.04.2027\nStav stabilizovany, kontrola o tri mesiace v ambulancii."
ENVS = (
    call_budget.OCR_ANSWER_BUDGET_ENV,
    call_budget.OCR_TIMEOUT_ENV,
    call_budget.OCR_TRUNCATION_GUARD_ENV,
    call_budget.CLASSIFY_ANSWER_BUDGET_ENV,
    call_budget.CLASSIFY_TIMEOUT_ENV,
    call_budget.GATEWAY_TIMEOUT_ENV,
)
CONTRACT = parse_contract(README)
OLDER, NEWER = "2027-03-02T06:10:00Z", "2027-03-03T06:10:00Z"
LATER = datetime(2027, 11, 7, 6, 30, tzinfo=UTC)
SCAN = b""  # set below: a real (synthetic) PNG, the bytes of the "file"
CLASSIFY_ANSWER = (
    '{"doc_date": "2027-03-14", "doc_type": "Labs", "institution": "NOU", '
    '"doctor": "Unknown", "hospital": "Unknown", "confidence": 0.9, "summary": "x"}'
)
TRUNCATED = "local LLM answer truncated: reasoning used the whole budget (12000 tokens)"


@pytest.fixture(autouse=True)
def _unset(monkeypatch):
    for name in ENVS:
        monkeypatch.delenv(name, raising=False)
    curated_tools._extract_cache.clear()
    yield
    curated_tools._extract_cache.clear()


def _png(line: str = "Sprava 14.03.2027") -> bytes:
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page(width=200, height=280)
    page.insert_text((20, 40), line, fontsize=11)
    png = page.get_pixmap(dpi=60).tobytes("png")
    doc.close()
    return png


SCAN = _png()


def _page_of(content) -> int:
    lead = next(p["text"] for p in content if p.get("type") == "text")
    return int(lead.split()[1])  # "Page N of M."


def _chat(finishes: dict | None = None, answers: dict | None = None, calls=None, **counts):
    """``llm.chat`` stand-in for ingest: ``finishes`` / ``answers`` by
    (page, is_retry) or by page; the default is a whole answer."""

    def chat(system, content, **kw):
        page, retry = _page_of(content), kw.get("caller") == "ocr_retry"
        if calls is not None:
            calls.append({"page": page, **kw})

        def pick(table, default):
            table = table or {}
            return table.get((page, retry), table.get(page, default) if not retry else default)

        info = kw.get("info")
        if info is not None:
            info.update(finish_reason=pick(finishes, "stop"), prompt_tokens=900,
                        completion_tokens=counts.get("completion", 300),
                        reasoning_tokens=0 if retry else counts.get("reasoning", 0))  # fmt: skip
        return pick(answers, PAGE)

    return chat


# ── unset: today's requests ──────────────────────────────────────────────


def test_unset_env_is_no_setting_at_all():
    assert call_budget.ocr_kwargs() == {} == call_budget.classify_kwargs()
    assert call_budget.cache_config() == {}
    assert call_budget.gateway_timeout_s() is None
    assert call_budget.truncation_guard_on() is False
    assert call_budget.retry_within_gateway(10**9)
    assert reocr.pass_budget() == reocr.REOCR_BUDGET


@pytest.mark.parametrize("value", ["0", "", " ", "-5", "abc", "nan", "inf"])
def test_zero_empty_and_nonsense_mean_unset(monkeypatch, value):
    for name in ENVS:
        monkeypatch.setenv(name, value)
    assert call_budget.ocr_kwargs() == {} == call_budget.classify_kwargs()
    assert call_budget.gateway_timeout_s() is None
    assert call_budget.truncation_guard_on() is False


@pytest.mark.parametrize("value", ["TRUE", "1", "yes", " true", "on"])
def test_only_the_exact_value_true_switches_the_guard_on(monkeypatch, value):
    monkeypatch.setenv(call_budget.OCR_TRUNCATION_GUARD_ENV, value)
    assert call_budget.truncation_guard_on() is False
    monkeypatch.setenv(call_budget.OCR_TRUNCATION_GUARD_ENV, "true")
    assert call_budget.truncation_guard_on() is True


def test_unset_ingest_call_keywords_are_todays(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(llm, "chat", _chat(calls=calls))
    ex = extract._vision_extraction([_png()], 1)
    assert ex.ok and ex.truncated_pages == []
    (kw,) = calls
    assert set(kw) - {"page"} == {"info", "caller", *ocr_mode.ingest_mode()}
    assert "max_tokens" not in kw and "timeout" not in kw


def test_unset_classify_call_keywords_are_todays(monkeypatch):
    calls: list[dict] = []

    def chat(system, user, **kw):
        calls.append(kw)
        return CLASSIFY_ANSWER

    monkeypatch.setattr(llm, "chat", chat)
    classify.propose(CONTRACT, PAGE)
    assert [set(kw) for kw in calls] == [{"info", "caller"}]


def test_unset_reocr_call_keywords_are_todays(monkeypatch):
    calls: list[dict] = []

    def chat(system, content, **kw):
        calls.append(kw)
        return PAGE

    monkeypatch.setattr(llm, "model_id", lambda: "qwen-local")
    monkeypatch.setattr(llm, "chat", chat)
    rr = reocr.reread("scan.pdf", _scan_pdf(1))
    assert rr.error is None and calls
    assert all(kw["max_tokens"] == reocr.REOCR_BUDGET == 16_000 for kw in calls)
    assert all("timeout" not in kw for kw in calls)
    assert rr.budget == reocr.REOCR_BUDGET if hasattr(rr, "budget") else True


def test_unset_cache_key_is_unchanged_and_settings_change_it(monkeypatch):
    base = extract.ingest_config()
    assert not {"answer_budget", "truncation_guard"} & set(base)
    key = ocr_cache.ocr_key("scan.pdf", "application/pdf", 100)
    monkeypatch.setenv(call_budget.OCR_TIMEOUT_ENV, "240")  # never changes a finished answer
    monkeypatch.setenv(call_budget.GATEWAY_TIMEOUT_ENV, "600")
    monkeypatch.setenv(call_budget.CLASSIFY_ANSWER_BUDGET_ENV, "3000")
    assert ocr_cache.ocr_key("scan.pdf", "application/pdf", 100) == key
    monkeypatch.setenv(call_budget.OCR_ANSWER_BUDGET_ENV, "4000")
    with_budget = ocr_cache.ocr_key("scan.pdf", "application/pdf", 100)
    assert with_budget != key
    assert extract.ingest_config() == {**base, "answer_budget": 4000}
    monkeypatch.setenv(call_budget.OCR_TRUNCATION_GUARD_ENV, "true")
    assert ocr_cache.ocr_key("scan.pdf", "application/pdf", 100) not in (key, with_budget)
    assert extract.ingest_config()["truncation_guard"] is True


def test_classification_cache_version_does_not_depend_on_the_budget(monkeypatch):
    before = classify.cache_version()
    key = curated_tools.propose_cache_key(CONTRACT, PAGE)
    monkeypatch.setenv(call_budget.CLASSIFY_ANSWER_BUDGET_ENV, "3000")
    monkeypatch.setenv(call_budget.CLASSIFY_TIMEOUT_ENV, "200")
    assert classify.cache_version() == before
    assert curated_tools.propose_cache_key(CONTRACT, PAGE) == key


def test_the_reocr_child_inherits_the_ocr_settings():
    env = {
        call_budget.OCR_ANSWER_BUDGET_ENV: "4000",
        call_budget.OCR_TIMEOUT_ENV: "240",
        call_budget.OCR_TRUNCATION_GUARD_ENV: "true",
        call_budget.GATEWAY_TIMEOUT_ENV: "600",
        call_budget.CLASSIFY_ANSWER_BUDGET_ENV: "3000",  # the child never classifies
        "MCP_BEARER_TOKEN": "synthetic-secret",
    }
    child = reocr_child.child_env(env)
    for name in ENVS:
        if not name.startswith("LOCAL_LLM_"):
            continue
        assert child[name] == env[name]
        assert name.startswith(reocr_child.ENV_ALLOW_PREFIXES)
    assert "MCP_BEARER_TOKEN" not in child


# ── truncation is counted ────────────────────────────────────────────────


def test_a_cut_page_is_counted_and_kept_while_the_guard_is_off(monkeypatch):
    monkeypatch.setattr(llm, "chat", _chat(finishes={2: "length"}))
    whole = extract._vision_extraction([_png()] * 3, 3)
    assert whole.ok and whole.method == "vision"
    assert whole.truncated_pages == [2]
    assert whole.text.count(PAGE) == 3  # today's behaviour: the text stands
    report = runner.RunReport(run_id="t", dry_run=True)
    report.count_orientation(whole)
    report.count_orientation(whole)
    assert report.ocr["truncated_pages"] == 2
    assert all(isinstance(v, int | float) for v in report.ocr.values())  # counts only


def test_the_sidecar_and_the_report_of_a_whole_document_do_not_change(monkeypatch):
    monkeypatch.setattr(llm, "chat", _chat())
    ex = extract._vision_extraction([_png()] * 2, 2)
    monkeypatch.setattr(llm, "chat", _chat(finishes={1: "length"}))
    cut = extract._vision_extraction([_png()] * 2, 2)
    assert ex.front_matter() == cut.front_matter()  # never a sidecar key
    assert "truncated" not in " ".join(ex.front_matter())
    assert "truncated_pages" not in ocr_cache.META_FIELDS  # per-run telemetry only
    report = runner.RunReport(run_id="t", dry_run=True)
    report.count_orientation(ex)
    assert report.ocr == {"retried_pages": 0, "text_layer_ignored": 0}


def test_a_reused_reading_counts_no_truncation(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(llm, "chat", _chat(finishes={1: "length"}, calls=calls))
    monkeypatch.setattr(extract, "_prepare_image", lambda content, ext: (_png(), None))
    first = curated_tools.cached_extract("scan.png", SCAN, patient_id="p1")
    again = curated_tools.cached_extract("scan.png", SCAN, patient_id="p1")
    assert first.truncated_pages == [1] and again.truncated_pages == []
    assert len(calls) == 1 and again.text == first.text


def test_the_retry_answer_that_stands_decides(monkeypatch):
    # first answer: near-empty, reasoning-heavy AND cut; the retry is whole
    spec = dict(answers={(1, False): "x", (1, True): PAGE}, reasoning=950, completion=1000)
    monkeypatch.setattr(llm, "chat", _chat(finishes={(1, False): "length"}, **spec))
    ex = extract._vision_extraction([_png()], 1)
    assert ex.retried_pages == [1] and ex.truncated_pages == [] and PAGE in ex.text
    # the retry itself is cut and stands (longer): the page is truncated
    monkeypatch.setattr(llm, "chat", _chat(finishes={(1, True): "length"}, **spec))
    ex = extract._vision_extraction([_png()], 1)
    assert ex.retried_pages == [1] and ex.truncated_pages == [1]
    # a cut retry that does not stand (not longer) never counts
    spec["answers"] = {(1, False): "xy", (1, True): "z"}
    monkeypatch.setattr(llm, "chat", _chat(finishes={(1, True): "length"}, **spec))
    ex = extract._vision_extraction([_png()], 1)
    assert ex.retried_pages == [1] and ex.truncated_pages == []


# ── the guard ────────────────────────────────────────────────────────────


def test_guard_on_a_cut_document_is_an_answer_error_without_text(monkeypatch, caplog):
    monkeypatch.setenv(call_budget.OCR_TRUNCATION_GUARD_ENV, "true")
    calls: list[dict] = []
    monkeypatch.setattr(llm, "chat", _chat(finishes={2: "length"}, calls=calls))
    with caplog.at_level("INFO"):
        ex = extract._vision_extraction([_png()] * 4, 4)
    assert not ex.ok and ex.text == "" and ex.method == "none"
    assert ex.error == f"{call_budget.TRUNCATED_CODE}: page 2"
    assert ex.llm_failure == llm.ANSWER and not runner._llm_down(ex.llm_failure)
    assert ex.truncated_pages == [2]
    assert [c["page"] for c in calls] == [1, 2]  # no further page is read
    assert "Leukocyty" not in caplog.text and "7,93" not in caplog.text
    note = f"extraction failed: {ex.error}"
    assert review_codes.code_of(note) == "extraction_failed"
    assert not runner._is_technical(note)  # the same request would be cut again


def test_guard_on_a_whole_document_is_unchanged(monkeypatch):
    monkeypatch.setattr(llm, "chat", _chat())
    off = extract._vision_extraction([_png()] * 2, 2)
    monkeypatch.setenv(call_budget.OCR_TRUNCATION_GUARD_ENV, "true")
    on = extract._vision_extraction([_png()] * 2, 2)
    assert on.ok and on.text == off.text and on.front_matter() == off.front_matter()


def test_guard_on_nothing_is_cached(monkeypatch):
    monkeypatch.setenv(call_budget.OCR_TRUNCATION_GUARD_ENV, "true")
    calls: list[dict] = []
    monkeypatch.setattr(llm, "chat", _chat(finishes={1: "length"}, calls=calls))
    monkeypatch.setattr(extract, "_prepare_image", lambda content, ext: (_png(), None))
    store = ocr_cache.RunCache(patient_id="p1", persist=True)
    pages: list[int] = []
    for _ in range(2):
        ex = curated_tools.cached_extract(
            "scan.png", SCAN, patient_id="p1", store=store,
            on_model_pages=pages.append,
        )  # fmt: skip
        assert not ex.ok and ex.error.startswith(call_budget.TRUNCATED_CODE)
    assert len(calls) == 2  # read again: no cache served the cut reading
    assert store.new == {} and curated_tools._extract_cache == {}
    assert not any(store.counts.values())  # no hit, no miss: nothing usable was read


def test_a_reading_cached_before_the_guard_is_not_reused_under_it(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(llm, "chat", _chat(finishes={1: "length"}, calls=calls))
    monkeypatch.setattr(extract, "_prepare_image", lambda content, ext: (_png(), None))
    kept = curated_tools.cached_extract("scan.png", SCAN, patient_id="p1")
    assert kept.ok and len(calls) == 1  # guard off: kept and cached, as today
    monkeypatch.setenv(call_budget.OCR_TRUNCATION_GUARD_ENV, "true")
    ex = curated_tools.cached_extract("scan.png", SCAN, patient_id="p1")
    assert len(calls) == 2 and not ex.ok


def test_guard_on_the_run_goes_on_with_the_next_document(monkeypatch):
    monkeypatch.setenv(call_budget.OCR_TRUNCATION_GUARD_ENV, "true")
    d = FakeDrive()
    cut_png, whole_png = _png("Sprava 02.03.2027"), _png("Sprava 03.03.2027")
    d.add("cut.png", d.folder[INBOX], cut_png, modified=OLDER)
    d.add("whole.png", d.folder[INBOX], whole_png, modified=NEWER)
    monkeypatch.setattr(extract, "_prepare_image", lambda content, ext: (content, None))
    cut_part = llm.image_part(cut_png)
    good = "VYSLEDKY 05.08.2027\nLeukocyty 7,93 G/l"

    def chat(system, content, **kw):
        cut = content[1] == cut_part
        kw["info"].update(finish_reason="length" if cut else "stop")
        return PAGE if cut else good

    monkeypatch.setattr(llm, "chat", chat)
    report = runner.run_curated(
        d, d.root, runner.RunOptions(now=LATER, run_id="t"),
        extract_fn=curated_tools.cached_extract,
        propose_fn=lambda contract, text: {**GOOD, "doc_date": "2027-08-05"},
    )  # fmt: skip
    assert report.status == "ok", report.message
    res = {x["source"]: x for x in report.documents}
    assert res["cut.png"]["result"] == "review_needed"
    assert res["cut.png"]["reasons"][-1].startswith(
        f"extraction failed: {call_budget.TRUNCATED_CODE}"
    )
    assert res["whole.png"]["result"] == "filed"
    assert report.ocr["truncated_pages"] == 1
    assert curated_tools._extract_cache and all(
        ex.ok for ex in curated_tools._extract_cache.values()
    )


def test_guard_on_a_cut_turned_reading_adds_nothing(monkeypatch):
    from tests import test_turned_read as tr

    monkeypatch.setattr(config, "OCR_ORIENTATION", "prefilter")
    png = tr._portrait_png()

    class CutTurns(tr.TurnedVision):
        def __call__(self, system, content, **kw):
            answer = super().__call__(system, content, **kw)
            kw["info"].update(finish_reason="stop" if self.turns[-1] == 0 else "length")
            return answer

    monkeypatch.setattr(llm, "chat", CutTurns(png))
    off = extract._vision_extraction([png], 1)
    assert off.turned_read_pages == [1] and tr.MARGIN in off.text  # as today
    assert off.truncated_pages == [1]  # counted: text of a cut reading is in
    monkeypatch.setenv(call_budget.OCR_TRUNCATION_GUARD_ENV, "true")
    monkeypatch.setattr(llm, "chat", CutTurns(png))
    on = extract._vision_extraction([png], 1)
    # the upright reading is whole: the document stands, the region stays unread
    assert on.ok and on.truncated_pages == []
    assert on.turned_read_pages == [] and on.rotated_region_pages == [1]
    assert tr.MARGIN not in on.text and on.review_notes()


# ── budgets and timeouts ─────────────────────────────────────────────────


def test_ingest_applies_the_configured_budget_and_timeout(monkeypatch):
    monkeypatch.setenv(call_budget.OCR_ANSWER_BUDGET_ENV, "4000")
    monkeypatch.setenv(call_budget.OCR_TIMEOUT_ENV, "240")
    calls: list[dict] = []
    spec = dict(answers={(1, False): "x", (1, True): PAGE}, reasoning=950, completion=1000)
    monkeypatch.setattr(llm, "chat", _chat(calls=calls, **spec))
    extract._vision_extraction([_png()], 1)
    assert [c["caller"] for c in calls] == ["ocr_ingest", "ocr_retry"]
    assert all(c["max_tokens"] == 4000 and c["timeout"] == 240.0 for c in calls)


def test_the_settings_are_read_at_call_time(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(llm, "chat", _chat(calls=calls))
    extract._vision_extraction([_png()], 1)
    monkeypatch.setenv(call_budget.OCR_ANSWER_BUDGET_ENV, "5000")
    extract._vision_extraction([_png()], 1)
    assert "max_tokens" not in calls[0] and calls[1]["max_tokens"] == 5000
    assert "timeout" not in calls[1]


def test_reocr_applies_the_configured_budget_and_timeout(monkeypatch):
    monkeypatch.setenv(call_budget.OCR_ANSWER_BUDGET_ENV, "4000")
    monkeypatch.setenv(call_budget.OCR_TIMEOUT_ENV, "240")
    calls: list[dict] = []

    def chat(system, content, **kw):
        calls.append(kw)
        return PAGE

    monkeypatch.setattr(llm, "model_id", lambda: "qwen-local")
    monkeypatch.setattr(llm, "chat", chat)
    rr = reocr.reread("scan.pdf", _scan_pdf(1))
    assert rr.error is None and calls
    assert all(kw["max_tokens"] == 4000 and kw["timeout"] == 240.0 for kw in calls)
    assert reocr.pass_budget() == 4000
    assert reocr.usage_summary([])["budget"] == 4000


def _classify_calls(monkeypatch, *, fail_first=True):
    calls: list[dict] = []

    def chat(system, user, **kw):
        calls.append(kw)
        if fail_first and len(calls) == 1:
            raise llm.LocalLLMAnswerError(TRUNCATED)
        return CLASSIFY_ANSWER

    monkeypatch.setattr(llm, "chat", chat)
    return calls


def test_classify_applies_the_configured_budget_and_timeout(monkeypatch):
    monkeypatch.setenv(call_budget.CLASSIFY_ANSWER_BUDGET_ENV, "3000")
    monkeypatch.setenv(call_budget.CLASSIFY_TIMEOUT_ENV, "200")
    calls = _classify_calls(monkeypatch, fail_first=False)
    classify.propose(CONTRACT, PAGE)
    (kw,) = calls
    assert kw["max_tokens"] == 3000 and kw["timeout"] == 200.0


def test_the_unset_classification_retry_is_todays(monkeypatch):
    calls = _classify_calls(monkeypatch)
    stats: dict = {}
    classify.propose(CONTRACT, PAGE, stats=stats)
    first, retry = calls
    assert set(first) == {"info", "caller"}
    assert retry["max_tokens"] == 2 * llm.REASONING_BUDGET == 24_000
    assert retry["timeout"] == 2 * config.LOCAL_LLM_TIMEOUT_S
    assert stats["retried"] is True and "retry_dropped" not in stats


def test_the_retry_doubles_the_configured_values(monkeypatch):
    monkeypatch.setenv(call_budget.CLASSIFY_ANSWER_BUDGET_ENV, "3000")
    monkeypatch.setenv(call_budget.CLASSIFY_TIMEOUT_ENV, "200")
    monkeypatch.setenv(call_budget.GATEWAY_TIMEOUT_ENV, "400")  # 2 x 200 fits exactly
    calls = _classify_calls(monkeypatch)
    classify.propose(CONTRACT, PAGE)
    assert [(c.get("max_tokens"), c.get("timeout")) for c in calls] == [
        (3000, 200.0),
        (6000, 400.0),
    ]


@pytest.mark.parametrize(
    ("timeout", "gateway"),
    [("200", "399"), (None, "600")],  # configured timeout; today's 900 s default
)
def test_a_retry_past_the_gateway_limit_is_dropped(monkeypatch, timeout, gateway):
    if timeout:
        monkeypatch.setenv(call_budget.CLASSIFY_TIMEOUT_ENV, timeout)
    monkeypatch.setenv(call_budget.GATEWAY_TIMEOUT_ENV, gateway)
    calls = _classify_calls(monkeypatch)
    stats: dict = {}
    with pytest.raises(llm.LocalLLMAnswerError) as err:
        classify.propose(CONTRACT, PAGE, stats=stats)
    assert len(calls) == 1  # no second request
    assert err.value.failure == llm.ANSWER and not runner._llm_down(err.value.failure)
    assert stats["retried"] is False and stats["retry_dropped"] is True


# ── video frames ─────────────────────────────────────────────────────────


def _frames(tmp_path, monkeypatch, finishes):
    from tests.test_video_document_type import _encode

    path = tmp_path / "synthetic.mp4"
    _encode(path, seconds=3)
    order = iter(finishes)

    def chat(system, content, **kw):
        assert kw["max_tokens"] == video.ANSWER_BUDGET and "timeout" not in kw
        kw["info"].update(finish_reason=next(order), raw_content="x", reasoning_content="y")
        return "Stoj na jednej nohe, ruky pri tele."

    monkeypatch.setattr(llm, "chat", chat)
    with path.open("rb") as fh:
        info = video.read_container(fh, path.name)
        reading = video.describe_frames(fh, info, 3)
    return info, reading.frames


def test_a_cut_frame_description_is_flagged_in_the_sidecar(tmp_path, monkeypatch):
    info, frames = _frames(tmp_path, monkeypatch, ["stop", "length", "stop"])
    assert [f.truncated for f in frames] == [False, True, False]
    assert all(f.description and f.error is None for f in frames)  # guard off: kept
    ex = video.VideoExtraction(info=info, frames=frames)
    assert ex.front_matter()["frames_truncated"] == [2]
    info, frames = _frames(tmp_path, monkeypatch, ["stop", "stop", "stop"])
    whole = video.VideoExtraction(info=info, frames=frames)
    assert "frames_truncated" not in whole.front_matter()


def test_guard_on_a_cut_frame_description_is_not_kept(tmp_path, monkeypatch):
    monkeypatch.setenv(call_budget.OCR_TRUNCATION_GUARD_ENV, "true")
    info, frames = _frames(tmp_path, monkeypatch, ["length", "stop", "stop"])
    assert [f.error for f in frames] == ["answer_failed", None, None]
    assert frames[0].description is None and frames[0].truncated
    ex = video.VideoExtraction(info=info, frames=frames)
    front = ex.front_matter()
    assert front["frames_truncated"] == [1] and front["frames_not_described"] == [1]
    assert ex.review_notes() == []  # never a review

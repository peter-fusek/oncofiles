"""Per-page fallback of a different check reader (#1162, #1137).

When pass 2 goes to a DIFFERENT model than pass 1 (the compare's
``second_pass_model`` or the routed ``LOCAL_LLM_MODEL_OCR_CHECK``), a page where
the check reading confirms few of pass 1's number tokens
(``OCR_CHECK_MIN_NUMBERS`` / ``OCR_CHECK_MIN_CONFIRM``) has its pass 2 read once
more with the pass-1 model's production second-pass request, and that reading
is what ``reconcile`` compares against. One fallback at most, a failed call
keeps the check reading, codes and counts only. With pass 2 on the pass-1
model nothing changes, byte for byte.

Fake LM Studio = ``httpx.MockTransport`` (no socket). Synthetic data only
(invented values, ids and model names, dates 2031+).
"""

from __future__ import annotations

import json

import httpx
import pytest

from oncofiles import config
from oncofiles.curated import llm, reocr, reocr_child
from oncofiles.curated import reocr_compare as rc
from oncofiles.curated.reocr import Reread
from tests.test_reocr_compare_model_override import (  # noqa: F401
    BENCH_MODEL,
    PROD_MODEL,
    FakeLMStudio,
    _inked_pdf,
    _RealClient,
    bench,
    env,
    lmstudio,
    vocab,
)

CHECK = BENCH_MODEL  # in the fake model list: a loaded check reader
NAME = "20310704_Synth_702.pdf"
PAGE = """Odobrané: 04.07.2031 07:40
Analyt A        12.4    mmol/l    3.1 - 9.8
Analyt B        81.7    U/l       0.0 - 40.5
Analyt C        5.06    g/l       4.20 - 6.30"""
# a check reading that confirms none of the page's numbers but the date
DISAGREE = """Odobrané: 04.07.2031 07:40
Analyt A        17.9    mmol/l    8.1 - 2.8
Analyt B        31.2    U/l       6.6 - 70.3
Analyt C        9.05    g/l       7.20 - 1.30"""


class CheckLMStudio(FakeLMStudio):
    """The base fake, with the transcriptions answered by role: ``check``
    (the check model's readings), ``prod_tile`` (a pass-1-model pass-2 half,
    i.e. the production second pass or the fallback) and pass 1 (the page)."""

    def __init__(self, *, check: str = PAGE, prod_tile: str = PAGE, tile_status: int = 200):
        super().__init__()
        self.check, self.prod_tile, self.tile_status = check, prod_tile, tile_status

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            body = json.loads(request.content)
            lead = body["messages"][-1]["content"]
            lead = lead[0]["text"] if isinstance(lead, list) else ""
            content = None
            if body["model"] == CHECK:
                content = self.check
            elif lead.startswith("Page 1 of 1: the"):  # a tile_prompt half
                if self.tile_status != 200:
                    self.bodies.append(body)
                    return httpx.Response(self.tile_status, json={"error": "invented"})
                content = self.prod_tile
            elif lead == "Page 1 of 1.":
                content = PAGE
            if content is not None:
                self.bodies.append(body)
                return httpx.Response(200, json={
                    "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 900, "completion_tokens": 120},
                })  # fmt: skip
        return super().handler(request)

    def client(self, **_kw) -> httpx.Client:
        return _RealClient(transport=httpx.MockTransport(self.handler))


def _fake(monkeypatch, **kw) -> CheckLMStudio:
    fake = CheckLMStudio(**kw)
    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", "http://llm.test/v1")
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL", PROD_MODEL)
    monkeypatch.setattr(config, "LOCAL_LLM_API_KEY", "k-invented")
    monkeypatch.setattr(config, "LLM_REASONING_MARKER", False)
    monkeypatch.setattr(config, "OCR_ORIENTATION", "always")
    monkeypatch.setattr(config, "OCR_CHECK_MIN_NUMBERS", 4)
    monkeypatch.setattr(config, "OCR_CHECK_MIN_CONFIRM", 0.6)
    monkeypatch.setattr(llm, "_ROUTES", {})
    monkeypatch.setattr(llm.httpx, "Client", fake.client)
    return fake


def _read(**kw) -> Reread:
    return reocr.reread(NAME, _inked_pdf(), "application/pdf", passes=2, doc_ref=702,
                        purpose="reocr", **kw)  # fmt: skip


def _canon(bodies: list[dict]) -> list[str]:
    return [json.dumps(b, sort_keys=True) for b in bodies]


def _lead(body: dict) -> str:
    return body["messages"][-1]["content"][0]["text"]


# ── the pure rule ───────────────────────────────────────────────────────────


def test_confirm_share_uses_the_reconcile_tokens():
    n, share = reocr.confirm_share(PAGE, PAGE)
    assert n == len(reocr._NUM.findall(PAGE)) and share == 1.0
    n, share = reocr.confirm_share(PAGE, DISAGREE)
    assert n > 4 and share < 0.6
    assert reocr.confirm_share("no digits here", "") == (0, 1.0)
    # order-independent, like reconcile
    assert reocr.confirm_share("12.4 81.7", "81.7\n12.4") == (2, 1.0)


def test_check_fallback_due_follows_the_env(monkeypatch):
    monkeypatch.setattr(config, "OCR_CHECK_MIN_NUMBERS", 4)
    monkeypatch.setattr(config, "OCR_CHECK_MIN_CONFIRM", 0.6)
    assert reocr.check_fallback_due(PAGE, DISAGREE)
    assert not reocr.check_fallback_due(PAGE, PAGE)
    assert not reocr.check_fallback_due("12.4 81.7 5.06", "")  # too few numbers
    monkeypatch.setattr(config, "OCR_CHECK_MIN_CONFIRM", 0.0)
    assert not reocr.check_fallback_due(PAGE, DISAGREE)  # never below zero
    monkeypatch.setattr(config, "OCR_CHECK_MIN_NUMBERS", 100)
    monkeypatch.setattr(config, "OCR_CHECK_MIN_CONFIRM", 1.0)
    assert not reocr.check_fallback_due(PAGE, DISAGREE)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("", 0.6), ("0.75", 0.75), ("-3", 0.0), ("7", 1.0), ("nan", 0.6), ("bogus", 0.6)],
)
def test_min_confirm_env_is_clamped(monkeypatch, raw, expected):
    monkeypatch.setenv("OCR_CHECK_MIN_CONFIRM", raw)
    assert config._env_share("OCR_CHECK_MIN_CONFIRM", 0.6) == expected


@pytest.mark.parametrize(("raw", "expected"), [("", 4), ("11", 11), ("bogus", 4), ("-5", 0)])
def test_min_numbers_env(monkeypatch, raw, expected):
    monkeypatch.setenv("OCR_CHECK_MIN_NUMBERS", raw)
    assert config._env_int("OCR_CHECK_MIN_NUMBERS", 4) == expected


def test_the_child_inherits_both_settings():
    child = {"OCR_CHECK_MIN_NUMBERS": "5", "OCR_CHECK_MIN_CONFIRM": "0.5", "MCP_BEARER_TOKEN": "x"}
    assert reocr_child.child_env(child) == {"OCR_CHECK_MIN_NUMBERS": "5",
                                          "OCR_CHECK_MIN_CONFIRM": "0.5",
                                          **reocr_child.NO_DOTENV}  # fmt: skip


# ── the read ────────────────────────────────────────────────────────────────


def test_a_disagreeing_check_reader_falls_back_once_to_the_pass_one_halves(monkeypatch):
    fake = _fake(monkeypatch, check=DISAGREE)
    rr = _read(second_pass_model=CHECK)
    tiles = reocr.second_pass_tiles()
    # orientation, pass 1, the check halves, then the pass-1 model's halves
    assert len(fake.bodies) == 2 + 2 * tiles
    fallback = fake.bodies[2 + tiles :]
    for t, body in enumerate(fallback, start=1):
        assert body["model"] == PROD_MODEL
        assert [m["role"] for m in body["messages"]] == ["system", "user"]
        assert _lead(body) == reocr.tile_prompt(0, 1, (t, tiles))
    assert rr.check_fallback_pages == [1]
    recs = [r for r in rr.llm_passes if r.get("check_fallback")]
    assert len(recs) == tiles
    assert all(r["pass"] == 2 and "second_pass" not in r and "model" not in r for r in recs)
    assert rr.flagged_lines == 0  # reconciled against the fallback reading
    assert rr.error is None and rr.pages[0].strip() == PAGE.strip()


def test_the_fallback_reproduces_the_production_second_pass_request(monkeypatch):
    """The fallback halves are byte for byte the halves production sends
    without a check reader."""
    fake = _fake(monkeypatch)
    _read()
    tiles = reocr.second_pass_tiles()
    production_halves = fake.bodies[2:]
    assert len(production_halves) == tiles
    fake.bodies, fake.check = [], DISAGREE
    _read(second_pass_model=CHECK)
    assert _canon(fake.bodies[2 + tiles :]) == _canon(production_halves)


def test_an_agreeing_check_reader_needs_no_fallback(monkeypatch):
    fake = _fake(monkeypatch, check=PAGE)
    rr = _read(second_pass_model=CHECK)
    assert len(fake.bodies) == 2 + reocr.second_pass_tiles()
    assert rr.check_fallback_pages == []
    assert not any(r.get("check_fallback") for r in rr.llm_passes)


def test_a_page_with_few_numbers_never_falls_back(monkeypatch):
    fake = _fake(monkeypatch, check=DISAGREE)
    monkeypatch.setattr(config, "OCR_CHECK_MIN_NUMBERS", 1000)
    rr = _read(second_pass_model=CHECK)
    assert len(fake.bodies) == 2 + reocr.second_pass_tiles()
    assert rr.check_fallback_pages == [] and rr.flagged_lines > 0


def test_a_failed_fallback_keeps_the_check_reading_and_is_not_retried(monkeypatch):
    fake = _fake(monkeypatch, check=DISAGREE, tile_status=400)
    rr = _read(second_pass_model=CHECK)
    tiles = reocr.second_pass_tiles()
    fallback = [b for b in fake.bodies if b["model"] == PROD_MODEL and
                _lead(b).startswith("Page 1 of 1: the")]  # fmt: skip
    assert len(fallback) == 1  # the first half failed: no second half, no retry
    assert rr.error is None and rr.check_fallback_pages == []
    assert rr.flagged_lines > 0  # reconciled against the check reading
    recs = [r for r in rr.llm_passes if r.get("check_fallback")]
    assert len(recs) == 1 and recs[0].get("error")
    assert sum(b["model"] == CHECK for b in fake.bodies) == tiles


def test_the_routed_check_reader_falls_back_too(monkeypatch):
    fake = _fake(monkeypatch, check=DISAGREE)
    llm.install_routes({"ocr_check": CHECK})
    rr = _read()
    tiles = reocr.second_pass_tiles()
    assert [b["model"] for b in fake.bodies[2:]] == [CHECK] * tiles + [PROD_MODEL] * tiles
    assert rr.check_fallback_pages == [1] and rr.flagged_lines == 0


def test_with_one_model_nothing_changes_byte_for_byte(monkeypatch):
    """Production today: pass 2 on the pass-1 model. Even a heavily
    disagreeing pass 2 and the strictest settings add no call and no field."""
    fake = _fake(monkeypatch, prod_tile=DISAGREE)
    monkeypatch.setattr(config, "OCR_CHECK_MIN_CONFIRM", 0.0)
    base = _read()
    base_bodies, fake.bodies = fake.bodies, []
    monkeypatch.setattr(config, "OCR_CHECK_MIN_NUMBERS", 1)
    monkeypatch.setattr(config, "OCR_CHECK_MIN_CONFIRM", 1.0)
    rr = _read()
    assert _canon(fake.bodies) == _canon(base_bodies)
    assert len(fake.bodies) == 2 + reocr.second_pass_tiles()
    assert rr.check_fallback_pages == base.check_fallback_pages == []
    assert rr.flagged_lines == base.flagged_lines > 0
    assert rr.pages == base.pages
    assert [{k: v for k, v in r.items() if k != "seconds"} for r in rr.llm_passes] == [
        {k: v for k, v in r.items() if k != "seconds"} for r in base.llm_passes
    ]
    assert not any("check_fallback" in r for r in rr.llm_passes)


# ── the compare report ──────────────────────────────────────────────────────


def test_compare_one_reports_pages_and_fallbacks(vocab):  # noqa: F811
    from tests.test_reocr_compare import _Drive, _files, _row

    def reader(*_a, **_kw):
        return Reread([PAGE], "vision2", "e", check_fallback_pages=[1])

    res = rc.compare_one(_Drive(_files()), _row(), vocab, reader=reader)
    assert res["result"] == "compared"
    assert res["check"] == {"pages": 1, "fallback_pages": 1}


async def test_the_compare_job_totals_pages_and_fallbacks(db, bench, monkeypatch):  # noqa: F811
    import asyncio

    from oncofiles.tools import curated as tool
    from tests.helpers import PRIMARY_TEST_UUID
    from tests.test_reocr_compare import _seed

    await _seed(db)

    def reader(name, content, mime="", **kw):
        return Reread([PAGE], "vision2", PROD_MODEL, check_fallback_pages=[1])

    monkeypatch.setattr(reocr, "reread_isolated", reader)
    out = await tool.start_reocr_compare(db, PRIMARY_TEST_UUID, [501])
    assert out.get("kind") == "reocr_compare", out
    await asyncio.wait_for(tool._reocr_jobs[PRIMARY_TEST_UUID]["task"], 10)
    job = tool._reocr_jobs[PRIMARY_TEST_UUID]
    assert job["state"] == "done", job
    assert job["report"]["totals"]["check_pages"] == 1
    assert job["report"]["totals"]["check_fallback_pages"] == 1

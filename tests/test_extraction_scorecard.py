"""Extraction scorecard (#773): dry run, counts only, deltas between scorecards.

Synthetic data only: the clinical pages are the invented worked examples of
the prompt (``llm_extract_clinical.EXAMPLES``), the lab page is the invented
page of ``tests/test_llm_extract.py``; every date is 2027+. The local model
is always mocked.
"""

from __future__ import annotations

import asyncio
import json
import re
from unittest.mock import MagicMock

import pytest

from oncofiles import cloud_guard
from oncofiles.cloud_guard import CloudForbiddenError
from oncofiles.curated import llm, llm_extract
from oncofiles.curated import llm_extract_clinical as lx
from oncofiles.curated import scorecard as sc
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID, request_page
from tests.test_llm_extract import PAGE as LAB_PAGE
from tests.test_llm_extract import model_answer as lab_answer

DOB = "2027-01-02"  # invented
DAY = "2027-07-12"
DOC_A = 7731
DOC_B = DOC_A + 1
DOC_LAB = DOC_A + 2
PAGES_A = [page for page, _ in lx.EXAMPLES[:2]]
PAGES_B = [page for page, _ in lx.EXAMPLES[2:]]
ANSWERS = {page: answer for page, answer in lx.EXAMPLES}
# model calls = page cards: v14 gives an oncology page with an imaging block two
# requests (oncology + imaging); + 1 for the lab page
N_PAGES = sum(len(lx.page_profiles(lx.ONCOLOGY, p)) for p in PAGES_A + PAGES_B) + 1
TOKENS = 120  # invented completion tokens per mocked answer
PROMPT_TOKENS = 900
# Strings that would be patient content if they ever reached a report.
PRINTED = ["Oxaliplatina", "2400", "C18.7", "mFOLFOX6", "neutropéniu", "0,45", "0.45",
           "S-ALT", "S-GLU", "5,61", "Laboratórny"]  # fmt: skip
FORBIDDEN_KEYS = {"evidence", "text", "text_as_printed", "label_as_printed", "value",
                  "value_canonical", "answer", "masked", "raw", "page_diagnostics", "facts",
                  "items_raw", "rule_only_codes", "llm_only_codes"}  # fmt: skip
_TIMING_KEYS = {"started_at", "finished_at"}
_CODE = re.compile(r"[A-Za-z0-9_:.\-]{1,64}")
FACT_TABLES = ("clinical_records", "clinical_record_audit", "conditions", "treatment_courses",
               "treatment_cycles", "medication_events", "procedures", "provenance",
               "encounters", "document_pages")  # fmt: skip


def chat(system, user, info=None, **kw):
    """The mocked local model: clinical worked-example answers, the lab page answer."""
    if info is not None:
        info.update(finish_reason="stop", prompt_tokens=PROMPT_TOKENS, completion_tokens=TOKENS)
        info["reasoning_tokens"] = 0
    if system == llm_extract.SYSTEM_PROMPT:
        return lab_answer()
    assert system in lx.SYSTEM_PROMPTS.values()
    return json.dumps(ANSWERS[request_page(user, ANSWERS)], ensure_ascii=False)


async def _doc(db, doc_id, pages, category):
    meta = {"ocr_engine": "qwen-local", "curated": {"sidecar_id": f"s{doc_id}"}}
    await db.db.execute(
        "INSERT INTO documents (id, file_id, filename, original_filename, category, mime_type, "
        "size_bytes, patient_id, gdrive_id, structured_metadata, document_date) "
        "VALUES (?, ?, ?, ?, ?, 'application/pdf', 1, ?, ?, ?, ?)",
        (doc_id, f"gdrive:g{doc_id}", f"d{doc_id}.pdf", f"d{doc_id}.pdf", category,
         PRIMARY_TEST_UUID, f"g{doc_id}", json.dumps(meta), DAY),
    )  # fmt: skip
    for n, text in enumerate(pages, 1):
        await db.save_ocr_page(doc_id, n, text, "curated-sidecar")


@pytest.fixture
async def seeded(db):
    await _doc(db, DOC_A, PAGES_A, "report")
    await _doc(db, DOC_B, PAGES_B, "discharge")
    await _doc(db, DOC_LAB, [LAB_PAGE], "labs")
    await db.db.execute(
        "INSERT INTO clinical_records (patient_id, record_type, source_document_id, param, "
        "code, occurred_at, value_canonical, verification, metadata_json, page_number, "
        "source) VALUES (?, 'lab', ?, 'ALT', 'ALT', '2027-06-14', ?, 'machine', '{}', 1, 't')",
        (PRIMARY_TEST_UUID, DOC_LAB, 0.45),
    )
    await db.db.commit()
    return db


@pytest.fixture
def local_model(monkeypatch):
    from oncofiles import config

    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", "http://local.invalid/v1")
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL", "mock-model")
    monkeypatch.setattr(config, "LLM_CLINICAL_EXTRACT_DISABLED", False)
    monkeypatch.setattr(config, "LLM_EXTRACT_SHADOW_DISABLED", False)
    monkeypatch.setattr(llm, "chat", chat)
    monkeypatch.setattr(tool, "_reocr_jobs", {})
    monkeypatch.setattr(tool, "_runs", {})
    monkeypatch.setattr(tool, "_readme_births", {PRIMARY_TEST_UUID: {DOB}})


def _ctx(db):
    ctx = MagicMock()
    ctx.request_context.lifespan_context = {"db": db}
    return ctx


async def _run(db, **kw):
    kw.setdefault("lab_document_ids", [DOC_LAB])
    started = json.loads(await tool.curated_extraction_scorecard(_ctx(db), [DOC_A, DOC_B], **kw))
    assert started["kind"] == "extraction_scorecard", started
    await asyncio.wait_for(tool._reocr_jobs[PRIMARY_TEST_UUID]["task"], 10)
    return json.loads(await tool.curated_reocr_status(_ctx(db)))


async def _snapshot(db):
    out = {}
    for table in FACT_TABLES:
        async with db.db.execute(f"SELECT * FROM {table} ORDER BY 1") as cur:  # noqa: S608
            out[table] = [tuple(dict(r).values()) for r in await cur.fetchall()]
    return out


async def _scorecard_rows(db):
    async with db.db.execute(
        "SELECT * FROM curated_runs WHERE trigger = 'scorecard' ORDER BY id"
    ) as cur:
        return [dict(r) for r in await cur.fetchall()]


def _walk(obj, path=""):
    """Yield (path, key, value) for every key and leaf."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield path, k, v
            yield from _walk(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _walk(v, f"{path}[{i}]")


def _assert_counts_only(report):
    """No text-bearing key anywhere; every string leaf is a short code. The
    in-memory lab card's label review list (#814) is the one exception: it is
    re-checked by ``sc.review_labels`` and never persisted, so it is checked
    for that and then left out of the walk."""
    report = json.loads(json.dumps(report))
    for card in report.get("documents") or []:
        if isinstance(card, dict) and "unmapped_labels" in card:
            labels = card.pop("unmapped_labels")
            assert sc.review_labels(labels) == labels
            card.pop("unmapped_labels_omitted", None)
        # the masked evidence diagnostics: in memory only, re-checked by
        # ``sc.masked_items`` (lab vocabulary words stay readable there)
        for key in ("unverified_items_masked", "value_mismatch_masked"):
            if isinstance(card, dict) and key in card:
                items = card.pop(key)
                assert sc.masked_items(items) == items
                card.pop(f"{key}_omitted", None)
    for path, key, value in _walk(report):
        assert key not in FORBIDDEN_KEYS, f"{path}.{key}"
        if isinstance(value, str) and key not in _TIMING_KEYS:
            assert _CODE.fullmatch(value), f"{path}.{key}={value!r}"
    dumped = json.dumps(report, ensure_ascii=False)
    for token in PRINTED:
        # a whole token, not a prefix of a computed number: a rate such as
        # 0.457 is a count ratio, not the printed value 0.45
        hit = re.search(rf"(?<![\w.,]){re.escape(token)}(?![\w]|[.,]\d)", dumped)
        assert hit is None, token


# ── the job: report shape, no values, overrides ─────────────────────────


async def test_scorecard_report_shape_counts_only_and_writes_no_facts(seeded, local_model):
    db = seeded
    seen = []

    def spy(system, user, **kw):
        seen.append((cloud_guard.local_only_job(), {k: kw.get(k) for k in (
            "thinking", "temperature", "top_p", "top_k", "presence_penalty", "timeout",
            "reasoning_marker")}))  # fmt: skip
        with pytest.raises(CloudForbiddenError):
            cloud_guard.check_cloud_allowed("anthropic")
        return chat(system, user, **kw)

    before = await _snapshot(db)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(llm, "chat", spy)
        status = await _run(db, label="v1-baseline", thinking="off", sampling="qwen",
                            timeout_s=300, reasoning_marker="on")  # fmt: skip
    assert status["state"] == "done", status
    assert await _snapshot(db) == before  # no fact, page or provenance row
    report = status["report"]
    assert report["dry_run"] is True and report["label"] == "v1-baseline"
    assert report["scorecard"] == sc.SCORECARD_VERSION and report["partial"] is False
    assert report["extractors"]["clinical"] == lx.EXTRACTOR_VERSION
    assert report["extractors"]["lab"] == llm_extract.EXTRACTOR_VERSION
    # overrides passed through to every model call, and echoed
    assert len(seen) == N_PAGES
    assert {job for job, _ in seen} <= {"curated clinical extraction",
                                        "curated LLM extract shadow"}  # fmt: skip
    expected = {"thinking": False, "temperature": 0.7, "top_p": 0.8, "top_k": 20,
                "presence_penalty": 1.5, "timeout": 300.0, "reasoning_marker": True}  # fmt: skip
    assert all(kw == expected for _, kw in seen)
    overrides = {"thinking": "off", "sampling": "qwen", "timeout_s": 300, "reasoning_marker": "on"}
    assert report["settings"]["overrides"] == overrides
    assert (report["settings"]["thinking"], report["settings"]["sampling"]) == ("off", "qwen")
    # per document
    docs = {d["document_id"]: d for d in report["documents"]}
    assert set(docs) == {DOC_A, DOC_B, DOC_LAB}
    a = docs[DOC_A]
    assert a["extractor"] == "clinical" and a["pages"] == len(PAGES_A)
    # v14: both pages carry a CT block, so each also has its imaging request
    assert set(a["page"]) == {
        key for n in range(1, len(PAGES_A) + 1) for key in (str(n), f"{n}:imaging")
    }
    assert a["page"]["1"]["profile"] == "oncology"
    assert a["page"]["1:imaging"]["profile"] == "imaging"
    assert a["page"]["1"]["finish_reason"] == "stop"
    first_page = a["page"]["1"]
    assert first_page["completion_tokens"] == TOKENS
    assert first_page["reasoning_tokens"] == 0
    assert set(a["items"]["lesions"]) == {"machine", "unverified", "dropped"}
    lab = docs[DOC_LAB]
    assert lab["extractor"] == "lab"
    assert lab["lab"]["agree"] == 1 and lab["lab"]["llm_only"] == 1
    assert lab["lab"]["rule_only"] == 0 and lab["lab"]["value_mismatch"] == 0
    assert lab["unverified_reasons"] == {"label_unmapped": 1}
    # the label review list (#814): label and unit only, in memory only
    review = {"reason": "label_unmapped", "label": "S-XYZ", "label_masked": False, "count": 1,
              "unit": "mg/l"}  # fmt: skip
    assert lab["unmapped_labels"] == [review]
    assert lab["unmapped_labels_omitted"] == 0
    # totals
    t = report["totals"]
    assert t["stability"]["pages"] == N_PAGES and t["stability"]["pct_stop"] == 100.0
    profiles = t["profiles"]
    assert set(profiles) == {"oncology", "imaging"}  # the lab card has no profile
    assert sum(p["calls"] for p in profiles.values()) == N_PAGES - 1
    assert profiles["imaging"]["prompt_tokens_max"] == PROMPT_TOKENS
    assert t["stability"]["timeouts"] == 0 and t["stability"]["truncations"] == 0
    assert t["stability"]["pct_reasoning_over_max"] == 0.0
    assert t["speed"]["completion_tokens_p50"] == TOKENS
    assert t["speed"]["completion_tokens_p95"] == TOKENS
    assert t["speed"]["seconds_p50"] is not None
    # headroom against the context window: the largest prompt of any page
    assert t["speed"]["prompt_tokens_max"] == PROMPT_TOKENS
    assert t["speed"]["prompt_tokens_p95"] == PROMPT_TOKENS
    # per-call telemetry (#1137): no page of this set is split, one call each
    assert t["speed"]["calls"] == N_PAGES
    assert t["speed"]["max_call_prompt_tokens_p95"] == PROMPT_TOKENS
    assert t["speed"]["wasted_truncated_tokens"] == 0
    assert all(p["calls"] == 1 for p in first_page_cards(report))
    assert profiles["imaging"]["model_calls"] == profiles["imaging"]["calls"]
    assert t["trust"]["machine"] > 0 and 0 < t["trust"]["pct_machine"] <= 100
    assert t["trust"]["by_kind"]["lab"]["machine"] == lab["items"]["lab"]["machine"]
    assert t["lab"]["comparable"] == 1 and t["lab"]["pct_agree"] == 100.0
    n_docs = len(docs)
    assert t["documents"]["requested"] == n_docs and t["documents"]["processed"] == n_docs
    assert t["documents"]["missing"] == 0
    assert t["documents"]["results"] == {"compared": 1, "previewed": len([DOC_A, DOC_B])}
    assert report["delta"] is None and report["compared_to"] is None  # first scorecard
    _assert_counts_only(report)
    _assert_counts_only({k: v for k, v in status.items() if k != "report"})


async def test_scorecard_counts_timeouts_and_reasoning_tokens(seeded, local_model):
    db = seeded

    def flaky(system, user, info=None, **kw):
        if system == llm_extract.SYSTEM_PROMPT:
            raise llm.LocalLLMError("local LLM unreachable: Timeout")
        out = chat(system, user, info=info, **kw)
        if info is not None:
            info["reasoning_tokens"] = 400
        return out

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(llm, "chat", flaky)
        status = await _run(db, label="v1-flaky")
    st = status["report"]["totals"]["stability"]
    for key in ("timeouts", "page_errors", "pages_not_assessed"):
        assert st[key] == 1, key
    assert st["pages_reasoning_over_max"] == N_PAGES - 1
    stopped = N_PAGES - 1
    assert st["pct_stop"] == round(100 * stopped / N_PAGES, 1)
    lab = next(d for d in status["report"]["documents"] if d["extractor"] == "lab")
    assert lab["page"]["1"]["error_kind"] == "timeout"
    _assert_counts_only(status["report"])


# ── persistence: aggregated counts only, never a run or a preview ───────


async def test_scorecard_row_holds_aggregates_only_and_never_passes_the_preview_gate(
    seeded, local_model
):
    db = seeded
    status = await _run(db, label="v1-baseline")
    rows = await _scorecard_rows(db)
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == "ok" and row["dry_run"] == 1 and row["finished_at"]
    assert row["id"] == status["run_row_id"]
    stored = json.loads(row["report_json"])
    assert set(stored) == {"scorecard", "label", "settings", "extractors", "versions", "totals",
                           "dry_run"}  # fmt: skip
    assert stored["versions"] == status["report"]["versions"]
    assert stored["totals"] == status["report"]["totals"]
    _assert_counts_only(stored)
    # never a curated run or preview
    assert await db.get_last_curated_run(patient_id=PRIMARY_TEST_UUID) is None
    assert await db.get_last_curated_run(patient_id=PRIMARY_TEST_UUID, dry_run=True) is None
    assert await db.list_curated_runs(patient_id=PRIMARY_TEST_UUID) == []
    assert "no preview" in (await tool.preview_gate(db, PRIMARY_TEST_UUID))
    assert await db.get_last_reocr_job(patient_id=PRIMARY_TEST_UUID) is None


async def test_run_active_and_block_semantics(seeded, local_model):
    db = seeded
    gate = asyncio.Event()

    async def held(*a, **k):
        await gate.wait()
        return set()

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(tool, "_all_birth_dates", held)
        started = json.loads(
            await tool.curated_extraction_scorecard(_ctx(db), [DOC_A], label="v1-baseline")
        )
        assert started["state"] == "running"
        await asyncio.sleep(0)
        # a dry run: never blocks a deploy (/health.curated_run_active) ...
        assert tool.run_active() is False
        # ... but it holds the patient's one job slot, like the previews
        assert tool.run_block_reason(PRIMARY_TEST_UUID) == "extraction_scorecard_in_progress"
        rows = await _scorecard_rows(db)
        assert [r["status"] for r in rows] == ["running"]
        gate.set()
        await asyncio.wait_for(tool._reocr_jobs[PRIMARY_TEST_UUID]["task"], 10)
    assert tool.run_active() is False and tool.run_block_reason(PRIMARY_TEST_UUID) is None
    assert [r["status"] for r in await _scorecard_rows(db)] == ["ok"]


async def test_a_cut_scorecard_is_marked_interrupted_and_is_no_baseline(seeded, local_model):
    db = seeded
    rid = await db.insert_curated_run(
        patient_id=PRIMARY_TEST_UUID, dry_run=True, trigger="scorecard"
    )
    assert await db.mark_interrupted_curated_runs() == 1
    assert await db.get_last_scorecard(patient_id=PRIMARY_TEST_UUID) is None
    status = await _run(db, label="v1-baseline")
    assert status["report"]["compared_to"] is None and status["run_row_id"] > rid


# ── refusals ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["reocr", "reread", "llm_shadow", "clinical_preview",
                                  "clinical_extract", "extraction_scorecard"])  # fmt: skip
async def test_refused_while_another_job_is_active(seeded, local_model, kind):
    db = seeded
    tool._reocr_jobs[PRIMARY_TEST_UUID] = {"state": "running", "kind": kind}
    out = json.loads(await tool.curated_extraction_scorecard(_ctx(db), [DOC_A]))
    assert out["error"].startswith("busy")
    assert tool._reocr_jobs[PRIMARY_TEST_UUID] == {"state": "running", "kind": kind}
    assert await _scorecard_rows(db) == []


async def test_refused_while_a_curated_run_is_active(seeded, local_model):
    db = seeded
    tool._runs[PRIMARY_TEST_UUID] = {"state": "running"}
    out = json.loads(await tool.curated_extraction_scorecard(_ctx(db), [DOC_A]))
    assert out["error"].startswith("busy") and await _scorecard_rows(db) == []


async def test_argument_validation(seeded, local_model, monkeypatch):
    from oncofiles import config

    db = seeded
    ctx = _ctx(db)
    assert json.loads(await tool.curated_extraction_scorecard(ctx, []))["error"] == "missing_field"
    many = json.loads(
        await tool.curated_extraction_scorecard(
            ctx, list(range(20)), lab_document_ids=[*range(100, 106)]
        )  # fmt: skip
    )
    assert (many["error"], many["max"]) == ("too_many", 25)
    for bad in ("", "has space", "-lead", "x" * 61, "pct%"):
        out = json.loads(await tool.curated_extraction_scorecard(ctx, [DOC_A], label=bad))
        assert out == {"error": "invalid_value", "param": "label"}
    with pytest.raises(ValueError):
        await tool.curated_extraction_scorecard(ctx, [DOC_A], sampling="hot")
    with pytest.raises(ValueError):
        await tool.curated_extraction_scorecard(ctx, [DOC_A], timeout_s=5)
    nothing = json.loads(await tool.curated_extraction_scorecard(ctx, [999_999]))
    assert nothing == {"status": "nothing to do", "error": "no_matching_documents",
                       "missing_document_ids": [999_999]}  # fmt: skip
    monkeypatch.setattr(config, "LLM_EXTRACT_SHADOW_DISABLED", True)
    out = json.loads(await tool.curated_extraction_scorecard(ctx, [], lab_document_ids=[DOC_LAB]))
    assert out["switch"] == "LLM_EXTRACT_SHADOW_DISABLED"
    assert await _scorecard_rows(db) == [] and PRIMARY_TEST_UUID not in tool._reocr_jobs


# ── deltas ──────────────────────────────────────────────────────────────


async def test_delta_against_the_previous_scorecard_and_by_label_prefix(seeded, local_model):
    db = seeded
    first = await _run(db, label="v1-baseline")
    second = await _run(db, label="v1-baseline", lab_document_ids=[])
    assert second["report"]["compared_to"]["row_id"] == first["run_row_id"]
    assert second["report"]["compared_to"]["label"] == "v1-baseline"
    metrics = second["report"]["delta"]["metrics"]
    assert metrics["stability.pages"] == {"previous": N_PAGES, "current": N_PAGES - 1,
                                          "change": -1}  # fmt: skip
    assert metrics["lab.pct_agree"]["previous"] == 100.0
    assert (
        metrics["lab.pct_agree"]["current"] is None and metrics["lab.pct_agree"]["change"] is None
    )
    _assert_counts_only(second["report"])

    third = await _run(db, label="v2-qwen", compare_to_label="v1-b")
    assert third["report"]["compared_to"]["row_id"] == second["run_row_id"]
    fourth = await _run(db, label="v2-qwen-b", compare_to_label="v2")
    assert fourth["report"]["compared_to"]["row_id"] == third["run_row_id"]
    assert fourth["report"]["delta"]["regressions"] == []
    none = await _run(db, label="v3", compare_to_label="v9")
    assert none["report"]["compared_to"] is None and none["report"]["delta"] is None


def test_delta_is_metric_by_metric_and_flags_regressions():
    prev = {"stability": {"pages": 10, "pct_stop": 100.0, "timeouts": 0},
            "trust": {"pct_machine": 60.0, "unverified_reasons": {"date_not_printed": 3}},
            "lab": {"pct_agree": 80.0}}  # fmt: skip
    cur = {"stability": {"pages": 10, "pct_stop": 90.0, "timeouts": 1},
           "trust": {"pct_machine": 65.0, "unverified_reasons": {"label_unmapped": 2}},
           "lab": {"pct_agree": None}}  # fmt: skip
    out = sc.delta(prev, cur)
    m = out["metrics"]
    assert m["stability.pct_stop"] == {"previous": 100.0, "current": 90.0, "change": -10.0}
    assert m["stability.pages"]["change"] == 0
    assert m["trust.pct_machine"]["change"] == 5.0
    gone = m["trust.unverified_reasons.date_not_printed"]
    assert gone["previous"] == 3 and gone["current"] == 0
    assert gone["change"] == -3
    assert m["trust.unverified_reasons.label_unmapped"]["change"] == 2
    assert m["lab.pct_agree"]["change"] is None
    assert out["regressions"] == ["stability.pct_stop", "stability.timeouts"]
    assert sc.delta(None, cur) is None


# ── versions: stored with every scorecard, never compared across (#826) ──

VERSIONS = {"scorecard_version": sc.SCORECARD_VERSION, "extractor_version": "llm-extract-v10",
            "verifier_version": 2, "clinical_extractor_version": "llm-clinical-v8",
            "clinical_verifier_version": 3}  # fmt: skip
WORSE = {"stability": {"pct_stop": 100.0, "timeouts": 0}, "trust": {"pct_machine": 90.0},
         "lab": {"pct_agree": 100.0}}  # fmt: skip
NOW = {"stability": {"pct_stop": 50.0, "timeouts": 4}, "trust": {"pct_machine": 10.0},
       "lab": {"pct_agree": 20.0}}  # fmt: skip


async def test_scorecard_carries_and_stores_its_versions(seeded, local_model):
    from oncofiles.curated import verifier, verifier_clinical

    db = seeded
    status = await _run(db, label="v1-baseline")
    report = status["report"]
    assert report["versions"] == {
        "scorecard_version": sc.SCORECARD_VERSION,
        "extractor_version": llm_extract.EXTRACTOR_VERSION,
        "verifier_version": verifier.VERIFIER_VERSION,
        "clinical_extractor_version": lx.EXTRACTOR_VERSION,
        "clinical_verifier_version": verifier_clinical.CLINICAL_VERIFIER_VERSION,
    }
    assert set(report["versions"]) == set(sc.VERSION_FIELDS)
    assert all(v is not None for v in report["versions"].values())
    # the first scorecard: nothing to compare with
    assert report["baseline_comparable"] is None and report["definition_changed"] == {}
    stored = json.loads((await _scorecard_rows(db))[0]["report_json"])
    assert sc.versions_of(stored) == report["versions"]


async def test_no_delta_and_no_regression_flag_across_a_verifier_version(
    seeded, local_model, monkeypatch
):
    from oncofiles.curated import verifier

    db = seeded
    first = await _run(db, label="v1-baseline")
    same = await _run(db, label="v1-again")
    assert same["report"]["baseline_comparable"] is True
    assert same["report"]["definition_changed"] == {} and same["report"]["delta"]["metrics"]
    old = verifier.VERIFIER_VERSION
    monkeypatch.setattr(verifier, "VERIFIER_VERSION", old + 1)
    third = await _run(db, label="v2-verifier", compare_to_label="v1-baseline")
    report = third["report"]
    # the baseline is named, but its numbers are under another definition
    assert report["compared_to"]["row_id"] == first["run_row_id"]
    assert report["baseline_comparable"] is False
    assert report["definition_changed"] == {"verifier_version": [old, old + 1]}
    assert report["delta"] is None
    assert not [k for _, k, _ in _walk(report) if k == "regressions"]
    assert report["versions"]["verifier_version"] == old + 1
    _assert_counts_only(report)
    # the new scorecard is the baseline of the next one under the same versions
    fourth = await _run(db, label="v2-verifier-b")
    assert fourth["report"]["compared_to"]["row_id"] == third["run_row_id"]
    assert fourth["report"]["baseline_comparable"] is True
    assert fourth["report"]["delta"]["regressions"] == []


@pytest.mark.parametrize(
    ("drop", "changed"),
    [
        # a row written before #826: scorecard-v1, the old ``extractors`` block
        (("versions",), {"scorecard_version", "verifier_version"}),
        # a baseline that recorded no version at all
        (("versions", "extractors", "scorecard"), set(sc.VERSION_FIELDS)),
    ],
)
async def test_a_baseline_without_versions_is_never_compared(seeded, local_model, drop, changed):
    db = seeded
    first = await _run(db, label="v1-baseline")
    stored = json.loads((await _scorecard_rows(db))[0]["report_json"])
    current = dict(stored["versions"])
    for key in drop:
        stored.pop(key)
    if "extractors" in stored:  # what verifier 1 / scorecard-v1 wrote
        stored["scorecard"] = "scorecard-v1"
        stored["extractors"]["lab_verifier"] = 1
    await db.db.execute(
        "UPDATE curated_runs SET report_json = ? WHERE id = ?",
        (json.dumps(stored), first["run_row_id"]),
    )
    await db.db.commit()
    second = await _run(db, label="v2")
    report = second["report"]
    assert report["compared_to"]["row_id"] == first["run_row_id"]
    assert report["baseline_comparable"] is False and report["delta"] is None
    assert set(report["definition_changed"]) == changed
    for field, (old, new) in report["definition_changed"].items():
        assert new == current[field] and old != new
    if "extractors" in stored:
        assert report["definition_changed"]["verifier_version"] == [1, current["verifier_version"]]
        assert report["definition_changed"]["scorecard_version"][0] == "scorecard-v1"
    else:
        assert {old for old, _ in report["definition_changed"].values()} == {None}


def test_compare_gives_regressions_only_under_equal_versions():
    base = {"versions": dict(VERSIONS), "totals": WORSE}
    same = sc.compare(base, dict(VERSIONS), NOW)
    assert same["baseline_comparable"] is True and same["definition_changed"] == {}
    assert same["delta"]["regressions"] == [
        "stability.pct_stop", "trust.pct_machine", "lab.pct_agree", "stability.timeouts",
    ]  # fmt: skip
    # the very same numbers under another definition: no delta, no flag
    for field, other in (("verifier_version", 1), ("extractor_version", "llm-extract-v9"),
                         ("clinical_verifier_version", 2), ("scorecard_version", "scorecard-v1"),
                         ("clinical_extractor_version", None)):  # fmt: skip
        out = sc.compare({"versions": {**VERSIONS, field: other}, "totals": WORSE},
                         dict(VERSIONS), NOW)  # fmt: skip
        assert out == {"baseline_comparable": False, "delta": None,
                       "definition_changed": {field: [other, VERSIONS[field]]}}  # fmt: skip
    # a current side without a version is not comparable either
    out = sc.compare(base, {**VERSIONS, "verifier_version": None}, NOW)
    assert out["baseline_comparable"] is False and out["delta"] is None
    assert sc.compare(None, dict(VERSIONS), NOW) == {
        "baseline_comparable": None, "definition_changed": {}, "delta": None,
    }  # fmt: skip
    # a version is a code or a whole number: nothing else is stored or compared
    assert sc.versions_of({"versions": {"verifier_version": "free text", "extractor_version":
                                        True}})["verifier_version"] is None  # fmt: skip


def test_lab_totals_sum_every_bucket_of_bucket_facts():
    """The scorecard sums exactly the buckets ``bucket_facts`` decides (#826),
    so the invariants of one document hold for the totals."""

    def fact(code, day, value, **kw):
        return {"code": code, "occurred_at": day, "value_canonical": value, "page_number": 1,
                "verification": "machine", **kw}  # fmt: skip

    stored = [fact("ALT", "2027-08-02", 0.5), fact("GLU", "2027-08-02", 5.0),
              fact("UREA", "2027-08-02", 4.0), fact("CRP", "2027-08-02", 3.0)]  # fmt: skip
    llm_facts = [fact("ALT", "2027-08-02", 0.5), fact("GLU", "2027-08-02", 6.0),
                 fact("UREA", None, 4.0), fact("K", "2027-08-02", 4.5),
                 fact("NA", "2027-08-02", None), fact(None, "2027-08-02", 1.0)]  # fmt: skip
    rule_side, llm_side = llm_extract.bucket_facts(stored, llm_facts)
    buckets = {b for b, _ in rule_side} | {b for b, _ in llm_side}
    assert buckets == {"agree", "value_mismatch", "date_mismatch", "rule_only", "llm_only",
                       "llm_no_value", "llm_uncoded"}  # fmt: skip
    assert buckets | {"parser_crosscheck"} <= set(sc._LAB_COUNTS)
    entry = {"document_id": 1, "result": "compared", "pages": 1,
             **llm_extract.shadow_compare(stored, llm_facts)}  # fmt: skip
    lab = sc.totals([sc.lab_card(entry), sc.lab_card(entry)])["lab"]
    assert lab["date_mismatch"] == lab["llm_no_value"] == lab["llm_uncoded"] == 2
    paired = lab["agree"] + lab["parser_crosscheck"] + lab["value_mismatch"] + lab["date_mismatch"]
    assert lab["rule_facts"] == paired + lab["rule_only"] == 2 * len(stored)
    assert (
        lab["llm_facts"]
        == (paired + lab["llm_only"] + lab["llm_no_value"] + lab["llm_uncoded"])
        == 2 * len(llm_facts)
    )
    # what ``agree`` and the agreement rate mean is unchanged
    assert lab["comparable"] == lab["agree"] + lab["value_mismatch"] and lab["pct_agree"] == 50.0


# ── pure helpers ────────────────────────────────────────────────────────


def first_page_cards(report):
    return [p for d in report["documents"] for p in d["page"].values()]


def _call(finish, prompt, completion, seconds, **extra):
    return {"finish_reason": finish, "prompt_tokens": prompt, "completion_tokens": completion,
            "reasoning_tokens": 0, "seconds": seconds, **extra}  # fmt: skip


def test_page_card_per_call_telemetry_of_an_unsplit_page():
    card = sc.page_card(_call("stop", 4000, 300, 20.0))
    assert card["calls"] == 1 and card["max_call_prompt_tokens"] == 4000
    assert card["completion_tokens_per_s"] == 15.0
    assert card["call_completion_tokens_per_s"] == [15.0]
    assert card["wasted_truncated_tokens"] == 0
    # zero seconds (a mocked call) gives no rate rather than a division error
    zero = sc.page_card(_call("stop", 10, 5, 0.0))
    assert zero["completion_tokens_per_s"] is None and zero["call_completion_tokens_per_s"] == []


def test_page_card_per_call_telemetry_of_a_truncated_then_split_page():
    """The card's tokens are sums; calls, the largest single request and the
    wasted decode of the truncated whole-page call come from the call list."""
    first = _call("length", 4500, 4000, 250.0)
    chunks = [_call("stop", 4200, 900, 60.0, lines=20), _call("stop", 4300, 1200, 80.0, lines=22)]
    diag = {**_call("stop", 13000, 6100, 390.0), "split": True, "split_trigger": "truncated",
            "first_call": first, "chunks": chunks, "chunk_count": 2}  # fmt: skip
    card = sc.page_card(diag)
    assert card["calls"] == 3 and card["prompt_tokens"] == 13000
    assert card["max_call_prompt_tokens"] == 4500
    assert card["wasted_truncated_tokens"] == 4000
    assert card["call_completion_tokens_per_s"] == [16.0, 15.0, 15.0]
    assert card["completion_tokens_per_s"] == round(6100 / 390.0, 2)
    # a proactive split has no whole-page call: nothing wasted
    proactive = sc.page_card({**diag, "split_trigger": "proactive", "first_call": None})
    assert proactive["calls"] == 2 and proactive["wasted_truncated_tokens"] == 0
    assert proactive["max_call_prompt_tokens"] == 4300


def test_totals_per_call_telemetry_and_no_version_bump():
    split = {**_call("stop", 9000, 2100, 140.0), "split": True, "profile": "imaging",
             "first_call": _call("length", 4700, 4000, 260.0),
             "chunks": [_call("stop", 4600, 1000, 70.0),
                        _call("stop", 4400, 1100, 70.0)]}  # fmt: skip
    plain = {**_call("stop", 3800, 400, 25.0), "profile": "oncology"}
    card = {"page": {"1": sc.page_card(plain), "1:imaging": sc.page_card(split)}}
    speed = sc.totals([card])["speed"]
    assert speed["calls"] == 4
    assert speed["max_call_prompt_tokens_p95"] == 4700
    assert speed["max_call_prompt_tokens_max"] == 4700
    assert speed["wasted_truncated_tokens"] == 4000
    rates = sorted([16.0, 15.38, 14.29, 15.71])
    assert speed["completion_tokens_per_s_p50"] == rates[1]
    assert speed["completion_tokens_per_s_p95"] == rates[-1]
    assert speed["card_completion_tokens_per_s_p95"] == 16.0
    imaging = sc.totals([card])["profiles"]["imaging"]
    assert imaging["calls"] == 1 and imaging["model_calls"] == 3
    assert imaging["max_call_prompt_tokens_p95"] == 4700
    assert imaging["wasted_truncated_tokens"] == 4000
    # added fields only: the version (what existing totals mean) is unchanged
    assert sc.SCORECARD_VERSION == "scorecard-v2"
    _assert_counts_only({"totals": sc.totals([card])})


def test_percentile_is_nearest_rank():
    assert sc.percentile([], 0.5) is None
    assert sc.percentile([3.0], 0.95) == 3.0
    vals = [float(v) for v in range(1, 21)]
    assert sc.percentile(vals, 0.5) == 10.0 and sc.percentile(vals, 0.95) == 19.0


def test_cards_keep_numbers_and_codes_only():
    entry = {
        "document_id": 1, "category": "labs", "result": "compared", "pages": 1,
        "pages_not_assessed": [], "seconds": 1.5, "llm_machine": 2, "llm_unverified": 1,
        "agree": 1, "value_mismatch": 0,
        "rule_only": 0, "llm_only": 2,
        "dropped": {"no_evidence": 1, "free text with spaces": 3},
        "unverified_reasons": {"label_unmapped": 1},
        "page_diagnostics": {"1": {"finish_reason": "stop", "seconds": 1.5,
                                   "completion_tokens": 10, "reasoning_tokens": 0,
                                   "answer": {"masked": "S-ALT 9,99"}}},
        "rule_only_codes": ["ALT"], "llm_only_codes": ["GLU"], "facts": [{"value": "0,45"}],
    }  # fmt: skip
    card = sc.lab_card(entry)
    assert card["page"]["1"]["finish_reason"] == "stop" and "answer" not in card["page"]["1"]
    assert card["items"]["lab"]["machine"] == 2
    assert card["items"]["lab"]["unverified"] == card["items"]["lab"]["dropped"] == 1
    assert card["dropped_reasons"] == {"no_evidence": 1}
    _assert_counts_only(card)
    skipped = sc.clinical_card({"document_id": 2, "result": "skipped", "error": "no page text"})
    assert skipped["error"] == "no_page_text" and skipped["items"] == {}
    clin = sc.clinical_card({
        "document_id": 3, "result": "previewed", "counts": {"lesions": {"machine": 2,
                                                                       "unverified": 1}},
        "dropped": {"lesions:no_evidence": 2, "cycles:missing_required": 1},
    })  # fmt: skip
    lesions, cycles = clin["items"]["lesions"], clin["items"]["cycles"]
    assert lesions["machine"] == lesions["dropped"] == 2 and lesions["unverified"] == 1
    assert cycles["machine"] == cycles["unverified"] == 0 and cycles["dropped"] == 1

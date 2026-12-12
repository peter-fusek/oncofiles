"""Masked per-item evidence diagnostics of the lab shadow preview (lab
verifier 8/9 follow-up, #1313 / #1324). Synthetic data only: invented names,
labels, values and dates (2027+); the local model is always mocked.

``unverified_items_masked`` and ``value_mismatch_masked`` ride only in the
in-memory reports (shadow preview, scorecard card): never in the persisted
lab write report, never a raw digit (the mask's ``9`` only) and never a word
outside the lab vocabulary."""

from __future__ import annotations

import ast
import asyncio
import inspect
import json
import re
import threading
from collections import Counter
from unittest.mock import MagicMock

from oncofiles import config, pre_store
from oncofiles.curated import llm, llm_extract
from oncofiles.curated import scorecard as sc
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID

DOC = 8251
DAY = "2027-06-14"
DOB = "2027-01-02"
PATIENT_WORDS = ("Zuzana", "Testovacia", "Plumbizin", "Kvetinova")
PAGE = "\n".join(
    [
        "Meno: Zuzana Testovacia",
        "Adresa: Kvetinova",
        "Dátum odberu: 14.6.2027",
        "ALT: 0,47 µkat/l",
        "Plumbizin: 3,46 mg/l",
        "",
        "| Plumbizin | 2,38 | mg/l |",
    ]
)
ITEMS = [
    # coded, same day as the stored rule fact, another value → value_mismatch
    ("ALT", "0,47", "µkat/l", "ALT: 0,47 µkat/l"),
    # quoted across two key/value lines, label maps to nothing → unverified
    ("Plumbizin", "3,46", "mg/l", "ALT: 0,47 µkat/l\nPlumbizin: 3,46 mg/l"),
    # not printed on the page → evidence_not_found
    ("Plumbizin", "5,12", "mg/l", "Plumbizin 5,12 mg/l"),
]
NEW_KEYS = ("unverified_items_masked", "value_mismatch_masked")
TEXT_FIELDS = sc._MASKED_TEXT_FIELDS
RAW_DIGIT = re.compile(r"[0-8]")


def _answer() -> str:
    return json.dumps({"facts": [
        {"label_as_printed": label, "value": v, "comparator": None, "unit_as_printed": u,
         "ref_range_as_printed": None, "flag_as_printed": None, "date_as_printed": "14.6.2027",
         "date_role": "sample", "date_evidence": "Dátum odberu: 14.6.2027", "evidence": ev}
        for label, v, u, ev in ITEMS
    ]}, ensure_ascii=False)  # fmt: skip


def model_chat(system, user, info=None, **kw):
    if info is not None:
        info.update(finish_reason="stop", raw_content=_answer())
    return _answer()


def _assert_masked(items: list[dict]) -> None:
    """No raw digit and no patient word in any text field of the items."""
    for it in items:
        for key in TEXT_FIELDS:
            text = it.get(key)
            if text is None:
                continue
            assert not RAW_DIGIT.search(text), (key, text)
            for word in PATIENT_WORDS:
                assert word not in text, (key, text)
    dumped = json.dumps(items, ensure_ascii=False)
    for token in ("0,47", "3,46", "5,12", "0,58", "14.6.2027", *PATIENT_WORDS):
        assert token not in dumped, token


# ── pure helpers ─────────────────────────────────────────────────────────


def test_evidence_shape_counts_lines_kv_neighbours_and_masks():
    known = llm_extract.known_words()
    known = known | {"alt", "kat", "l", "mg"}
    one_line = llm_extract.evidence_shape("ALT: 0,47 µkat/l Plumbizin: 3,46 mg/l", PAGE, known)
    assert one_line["evidence_located"] is True
    assert one_line["evidence_lines"] == 2 and one_line["evidence_spans_lines"] is True
    # lines 1-5 of the page hold the key/value shape (meno … plumbizin)
    assert one_line["kv_lines_around"] == 5
    assert one_line["in_table_row"] is False
    multi = llm_extract.evidence_shape("ALT: 0,47 µkat/l\nPlumbizin: 3,46 mg/l", PAGE, known)
    assert "⏎" in multi["evidence_masked"] and multi["evidence_lines"] == 2
    row = llm_extract.evidence_shape("Plumbizin 2,38 mg/l", PAGE, known)
    assert row["in_table_row"] is True and row["evidence_lines"] == 1
    missing = llm_extract.evidence_shape("Plumbizin 5,12 mg/l", PAGE, known)
    assert missing["evidence_located"] is False and missing["kv_lines_around"] == 0
    for shape in (one_line, multi, row, missing):
        text = shape["evidence_masked"]
        assert len(text) <= llm_extract.EVIDENCE_DIAG_CHARS
        assert not RAW_DIGIT.search(text) and "Plumbizin" not in text, text
    assert one_line["evidence_masked"].startswith("ALT: 9,99")


def test_items_and_pairs_are_capped():
    facts = [{"verification": "unverified", "page_number": 1, "code": None,
              "metadata": {"unverified_reasons": ["label_unmapped"]}}
             for _ in range(llm_extract.UNVERIFIED_DIAG_MAX + 4)]  # fmt: skip
    facts.append({"verification": "machine", "metadata": {}})
    items, omitted, by_reason = llm_extract.unverified_items_masked(facts, [])
    assert len(items) == llm_extract.UNVERIFIED_DIAG_MAX and omitted == 4
    assert by_reason == {"label_unmapped": 4}
    assert items[0] == {"page": 1, "reasons": ["label_unmapped"], "code": None}


def _unverified(reasons: list[str], page: int = 1) -> dict:
    return {"verification": "unverified", "page_number": page, "code": None,
            "metadata": {"unverified_reasons": reasons}}  # fmt: skip


# the production shape: one common reason fills the cap ahead of a rare one
CROWDED = (
    [_unverified(["label_unmapped"], page=1)] * 70
    + [_unverified(["evidence_not_found", "label_unmapped"], page=2)] * 22
    + [_unverified([], page=3)] * 2
)
# pages of the reason groups, by frequency descending (one item each per round)
PAGE_GROUPS = sorted({it["page_number"] for it in CROWDED})


def test_without_a_filter_rare_reasons_are_interleaved_not_hidden():
    items, omitted, by_reason = llm_extract.unverified_items_masked(CROWDED, [])
    cap = llm_extract.UNVERIFIED_DIAG_MAX
    assert len(items) == cap and omitted == len(CROWDED) - cap
    # one item per reason group in turn, groups by frequency descending:
    # label_unmapped (70) first, then evidence_not_found (22), then no reason
    first_round = [it["page"] for it in items[: len(PAGE_GROUPS)]]
    assert first_round == PAGE_GROUPS
    shown = Counter(it["page"] for it in items)
    assert shown[2] == 22 and "evidence_not_found" not in by_reason  # all 22 shown
    assert shown[3] == 2 and "none" not in by_reason
    assert by_reason["label_unmapped"] == omitted  # every omitted item carries it


def test_diag_reasons_fill_the_cap_first_and_omitted_is_split_by_reason():
    items, omitted, by_reason = llm_extract.unverified_items_masked(
        CROWDED, [], diag_reasons=["evidence_not_found"]
    )
    cap = llm_extract.UNVERIFIED_DIAG_MAX
    assert [it["page"] for it in items[:22]] == [2] * 22  # all 22 listed first
    assert len(items) == cap and omitted == len(CROWDED) - cap
    assert "evidence_not_found" not in by_reason
    assert by_reason["label_unmapped"] + by_reason.get("none", 0) >= omitted
    # a filter that matches more than the cap lists only matching items
    many = [_unverified(["date_unknown"])] * (cap + 5) + [_unverified(["implausible"])]
    items, omitted, by_reason = llm_extract.unverified_items_masked(
        many, [], diag_reasons=["date_unknown"]
    )
    assert all(it["reasons"] == ["date_unknown"] for it in items)
    extra = len(many) - cap
    assert by_reason == {"date_unknown": extra - 1, "implausible": 1}
    assert omitted == extra


def test_diag_reasons_are_validated_against_the_known_codes():
    err = llm_extract.diag_reasons_error
    assert err(None) is None
    assert err(["evidence_not_found", "handwritten", "code_proposed_by_model"]) is None
    assert "unknown reason" in err(["evidence_not_found", "made_up"])
    for bad in ([], "evidence_not_found", [3], {"evidence_not_found": 1}):
        assert err(bad), bad
    assert "evidence_not_found" in llm_extract.diag_reason_codes()


async def test_the_tools_refuse_an_unknown_reason_before_anything_starts(db, monkeypatch):
    _env(monkeypatch)
    out = json.loads(await tool.curated_llm_extract_preview(
        _ctx(db), document_ids=[DOC], diag_reasons=["made_up"]))  # fmt: skip
    assert "unknown reason" in out["error"] and tool._reocr_jobs == {}
    out = json.loads(await tool.curated_extraction_scorecard(
        _ctx(db), document_ids=[], lab_document_ids=[DOC], diag_reasons=["made_up"]))  # fmt: skip
    assert "unknown reason" in out["error"] and tool._reocr_jobs == {}


def test_value_mismatch_pairs_quote_both_sides_masked():
    stored = [{"id": 5, "source_document_id": DOC, "code": "ALT", "occurred_at": DAY,
               "value_canonical": 0.58, "page_number": 1, "verification": "machine"}]  # fmt: skip
    llm_facts = [{"code": "ALT", "occurred_at": DAY, "value_canonical": 0.47, "page_number": 1,
                  "evidence": "ALT: 0,47 µkat/l", "unit": "µkat/l",
                  "verification": "machine", "metadata": {}}]  # fmt: skip
    pairs, omitted = llm_extract.value_mismatch_masked(
        stored, llm_facts, known=llm_extract.known_words() | {"alt", "kat", "l"},
        rule_evidence={5: {"evidence": "ALT 0,58 µkat/l Zuzana", "unit": "µkat/l"}},
    )  # fmt: skip
    assert omitted == 0
    assert pairs == [{
        "code": "ALT", "day_shape": "9999-99-99",
        # "µkat" is not in this test's known words: masked like any word
        "rule_evidence_masked": "ALT 9,99 aaaa/l aaaaaa",
        "llm_evidence_masked": "ALT: 9,99 aaaa/l",
        "rule_unit": "µkat/l", "llm_unit": "µkat/l", "same_digit_shape": True,
    }]  # fmt: skip
    _assert_masked(pairs)


def test_the_scorecard_recheck_drops_unmasked_digits_and_persists_nothing():
    good = {"page": 1, "reasons": ["evidence_not_found"], "code": None,
            "evidence_masked": "aaaa 9,99"}  # fmt: skip
    bad = {**good, "evidence_masked": "aaaa 3,46"}
    assert sc.masked_items([good, bad, "x"]) == [good]
    card = sc.lab_card({"result": "compared", "unverified_items_masked": [good, bad],
                        "unverified_items_masked_omitted": 2,
                        "value_mismatch_masked": []})  # fmt: skip
    assert card["unverified_items_masked"] == [good]
    assert card["unverified_items_masked_omitted"] == 2 and card["value_mismatch_masked"] == []
    persisted = sc.persisted({"scorecard": "x", "totals": {}, "documents": [card]})
    assert "unverified_items_masked" not in json.dumps(persisted)


def test_only_the_in_memory_reports_carry_the_diagnostics():
    tree = ast.parse(inspect.getsource(tool))
    callers = {
        fn.name
        for fn in ast.walk(tree)
        if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef)
        for node in ast.walk(fn)
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "_add_evidence_diag"
    }
    assert callers == {"_llm_shadow_job", "_scorecard_job"}
    for key in (*NEW_KEYS, "evidence_shapes"):
        assert key not in tool._SHADOW_DOC_KEYS


# ── the jobs ─────────────────────────────────────────────────────────────


def _ctx(db):
    ctx = MagicMock()
    ctx.request_context.lifespan_context = {"db": db}
    return ctx


async def _seed(db):
    meta = {"ocr_engine": "qwen-local", "curated": {"sidecar_id": f"s{DOC}"}}
    await db.db.execute(
        "INSERT INTO documents (id, file_id, filename, original_filename, category, mime_type, "
        "size_bytes, patient_id, gdrive_id, structured_metadata, document_date) "
        "VALUES (?, ?, ?, ?, 'labs', 'application/pdf', 1, ?, ?, ?, ?)",
        (DOC, f"gdrive:g{DOC}", f"d{DOC}.pdf", f"d{DOC}.pdf", PRIMARY_TEST_UUID, f"g{DOC}",
         json.dumps(meta), DAY),
    )  # fmt: skip
    await db.save_ocr_page(DOC, 1, PAGE, "curated-sidecar")
    await db.db.commit()
    await db.replace_document_facts(
        patient_id=PRIMARY_TEST_UUID, document_id=DOC, extracted_by="rule:test",
        facts=[{"code": "ALT", "label": "ALT", "value_num": 0.58, "value_canonical": 0.58,
                "unit": "µkat/l", "occurred_at": DAY, "page_number": 1,
                "evidence": "ALT 0,58 µkat/l Zuzana", "metadata": {}}],
    )  # fmt: skip


def _env(monkeypatch):
    monkeypatch.setattr(config, "LLM_EXTRACT_SHADOW_DISABLED", False)
    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", "http://local.invalid/v1")
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL", "mock-model")
    monkeypatch.setattr(llm, "chat", model_chat)
    monkeypatch.setattr(tool, "_reocr_jobs", {})
    monkeypatch.setattr(tool, "_stopping", threading.Event())
    monkeypatch.setattr(tool, "_readme_births", {PRIMARY_TEST_UUID: {DOB}})


async def test_the_preview_reports_masked_items_in_memory(db, monkeypatch, caplog):
    await _seed(db)
    _env(monkeypatch)
    await tool.curated_llm_extract_preview(_ctx(db), document_ids=[DOC])
    await asyncio.wait_for(tool._reocr_jobs[PRIMARY_TEST_UUID]["task"], 10)
    job = json.loads(await tool.curated_reocr_status(_ctx(db)))
    assert job["state"] == "done", job
    doc = job["report"]["documents"][0]
    assert doc["result"] == "compared", doc
    items = doc["unverified_items_masked"]
    assert len(items) == doc["llm_unverified"] >= 2
    by_reason = {r: it for it in items for r in it["reasons"]}
    spanning = next(it for it in items if it["evidence_spans_lines"])
    assert spanning["evidence_lines"] == 2 and "⏎" in spanning["evidence_masked"]
    assert spanning["kv_lines_around"] >= 2
    assert by_reason["evidence_not_found"]["evidence_located"] is False
    _assert_masked(items)
    pairs = doc["value_mismatch_masked"]
    assert doc["value_mismatch"] == len(pairs) == 1
    assert pairs[0]["code"] == "ALT" and pairs[0]["same_digit_shape"] is True
    assert pairs[0]["rule_unit"] == "µkat/l" and pairs[0]["llm_unit"] == "µkat/l"
    _assert_masked(pairs)
    # #1364: the pair's LLM value is held by no other rule fact of the page
    assert doc["value_shift_none"] == 1 and doc["value_shift_pairs"] == {}
    assert job["report"]["totals"]["value_shift_none"] == 1
    assert job["report"]["value_shift_pairs"] == {}
    # never stored: no curated_runs row carries the diagnostics
    async with db.db.execute("SELECT report_json FROM curated_runs") as cur:
        for (report,) in await cur.fetchall():
            for key in (*NEW_KEYS, "evidence_shapes", "evidence_masked"):
                assert key not in (report or ""), key
    # never logged
    logged = "\n".join(r.getMessage() for r in caplog.records)
    for key in (*NEW_KEYS, "evidence_masked"):
        assert key not in logged


async def test_the_preview_puts_the_requested_reason_first(db, monkeypatch):
    await _seed(db)
    _env(monkeypatch)
    await tool.curated_llm_extract_preview(
        _ctx(db), document_ids=[DOC], diag_reasons=["evidence_not_found"]
    )
    await asyncio.wait_for(tool._reocr_jobs[PRIMARY_TEST_UUID]["task"], 10)
    job = json.loads(await tool.curated_reocr_status(_ctx(db)))
    assert job["state"] == "done", job
    assert job["report"]["diag_reasons"] == ["evidence_not_found"]
    doc = job["report"]["documents"][0]
    assert "evidence_not_found" in doc["unverified_items_masked"][0]["reasons"]
    assert doc["unverified_items_masked_omitted_by_reason"] == {}
    _assert_masked(doc["unverified_items_masked"])
    card = sc.lab_card(doc)
    assert card["unverified_items_masked_omitted_by_reason"] == {}


async def test_the_persisted_lab_write_report_never_carries_them(db, monkeypatch):
    await _seed(db)
    _env(monkeypatch)
    monkeypatch.setattr(config, "LLM_LAB_WRITE_ENABLED", True)
    monkeypatch.setattr(pre_store, "make_copy", lambda db, job: f"copy-{job}.db")
    for dry in (True, False):
        tool._reocr_jobs.clear()
        started = json.loads(await tool.curated_lab_extract(_ctx(db), [DOC], dry_run=dry))
        assert "error" not in started, started
        await asyncio.wait_for(tool._reocr_jobs[PRIMARY_TEST_UUID]["task"], 10)
        job = tool._reocr_jobs[PRIMARY_TEST_UUID]
        assert job["state"] == "done", job
        dumped = json.dumps(job.get("report"), ensure_ascii=False, default=str)
        for key in (*NEW_KEYS, "evidence_shapes", "evidence_masked"):
            assert key not in dumped, (dry, key)
    async with db.db.execute("SELECT report_json FROM curated_runs") as cur:
        rows = await cur.fetchall()
    assert rows
    for (report,) in rows:
        for key in (*NEW_KEYS, "evidence_shapes", "evidence_masked"):
            assert key not in (report or ""), key

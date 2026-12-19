"""Masked per-item diagnostics of the clinical dry preview (the clinical twin
of ``tests/test_lab_masked_evidence_diag.py``). Synthetic data only: invented
names, variants and dates (2027+); the local model is always mocked.

``unverified_items_masked`` rides only in the in-memory preview report:
never in the persisted dry report (``dry_report.DOC_KEYS``), never in a
write job's report, never a raw digit and never a word outside the
vocabulary. ``in_evidence`` is the verifier's own token rule."""

from __future__ import annotations

import asyncio
import json
import re
from unittest.mock import MagicMock

import pytest

from oncofiles import pre_store
from oncofiles.cloud_guard import local_only
from oncofiles.curated import dry_report, llm
from oncofiles.curated import llm_extract_clinical as lx
from oncofiles.curated import verifier_clinical as vc
from oncofiles.curated.facts_rules import Vocabulary
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID

DOC = 8261
DAY = "2027-06-14"
DOB = "2027-01-02"
PATIENT_WORDS = ("Zuzana", "Testovacia", "Kvetinova")
PAGE = "\n".join(
    [
        "Meno: Zuzana Testovacia",
        "Adresa: Kvetinova",
        "Molekulárna analýza NGS",
        "",
        "| Gén | Variant | Výsledok |",
        "|---|---|---|",
        "| KRAS | c.35G>A | detegovaný |",
    ]
)
ROW = "| KRAS | c.35G>A | detegovaný |"
BIOMARKERS = [
    # marker and method printed, variant and result not as returned
    {
        "marker_as_printed": "KRAS", "variant_as_printed": "c.35G>T",
        "result_as_printed": "pozitívny", "method_as_printed": "NGS",
        "date_as_printed": None, "evidence": ROW,
    },
    # quoted from nowhere on the page
    {
        "marker_as_printed": "KRAS", "variant_as_printed": "p.G12V",
        "result_as_printed": "Kvetinova", "method_as_printed": None,
        "date_as_printed": None, "evidence": "KRAS p.G12V Kvetinova",
    },
    # every field inside the evidence: machine, never listed
    {
        "marker_as_printed": "KRAS", "variant_as_printed": "c.35G>A",
        "result_as_printed": "detegovaný", "method_as_printed": None,
        "date_as_printed": None, "evidence": ROW,
    },
]  # fmt: skip
NEW_KEYS = (
    "unverified_items_masked",
    "unverified_items_masked_omitted",
    "unverified_items_masked_omitted_by_reason",
)
RAW_DIGIT = re.compile(r"[0-8]")


def _answer() -> str:
    return json.dumps({"biomarkers": BIOMARKERS}, ensure_ascii=False)


def model_chat(system, user, info=None, **kw):
    if info is not None:
        info.update(finish_reason="stop", raw_content=_answer())
    return _answer()


async def _vocab(db):
    return Vocabulary.from_rows(await db.fact_code_vocabulary())


async def _out(db):
    vocab = await _vocab(db)
    with local_only("test"):
        out = lx.extract_document(
            [(1, PAGE)], vocab=vocab, report_date=DAY, birth_dates={DOB},
            chat=model_chat, document_category="genetics",
        )  # fmt: skip
    return out, vocab


def _assert_masked(items: list[dict]) -> None:
    for it in items:
        texts = [it["evidence_masked"], *(f["masked"] for f in it["fields"])]
        for text in texts:
            assert not RAW_DIGIT.search(text), text
            for word in PATIENT_WORDS:
                assert word not in text, text
    dumped = json.dumps(items, ensure_ascii=False)
    for token in ("c.35G", "G12V", "detegovaný", "pozitívny", *PATIENT_WORDS):
        assert token not in dumped, token


# ── pure helper ──────────────────────────────────────────────────────────


async def test_items_name_each_field_its_verdict_and_mask_everything(db):
    out, vocab = await _out(db)
    known = lx.clinical_known_words(vocab)
    assert "kras" in known  # the gene side of the vocabulary stays readable
    items, omitted, by_reason = lx.unverified_items_masked(out["items"], [(1, PAGE)], known)
    assert omitted == 0 and by_reason == {}
    assert len(items) == 2  # the machine item is not listed
    first = next(it for it in items if it["evidence_located"])
    assert first["page"] == 1 and first["kind"] == "biomarkers"
    assert {"variant_not_in_evidence", "result_not_in_evidence"} <= set(first["reasons"])
    verdicts = {f["field"]: f["in_evidence"] for f in first["fields"]}
    assert verdicts == {
        "marker_as_printed": True, "variant_as_printed": False,
        "result_as_printed": False, "method_as_printed": False,
    }  # fmt: skip
    assert first["fields"][0]["masked"] == "KRAS"
    assert first["evidence_masked"] == "| KRAS | c.99G>A | aaaaaaaaaa |"
    second = next(it for it in items if not it["evidence_located"])
    assert "evidence_not_found" in second["reasons"]
    assert [f["field"] for f in second["fields"]] == [
        "marker_as_printed",
        "variant_as_printed",
        "result_as_printed",
    ]  # an empty field is not listed
    _assert_masked(items)


async def test_in_evidence_is_exactly_the_verifier_verdict(db):
    out, vocab = await _out(db)
    items, _, _ = lx.unverified_items_masked(
        out["items"], [(1, PAGE)], lx.clinical_known_words(vocab)
    )
    for it in items:
        for f in it["fields"]:
            reason = f"{vc._short(f['field'])}_not_in_evidence"
            assert f["in_evidence"] is (reason not in it["reasons"]), (f, it["reasons"])


def test_entries_are_capped_and_omitted_counted_by_reason():
    item = {
        "kind": "biomarkers", "page_number": 1, "evidence": ROW, "verification": "unverified",
        "reasons": ["result_not_in_evidence"], "fields": {"marker_as_printed": "KRAS"},
    }  # fmt: skip
    many = [item] * 70 + [{**item, "reasons": ["label_unmapped"]}]
    items, omitted, by_reason = lx.unverified_items_masked(many, [(1, PAGE)], frozenset())
    assert len(items) == 60 and omitted == 11
    assert any(it["reasons"] == ["label_unmapped"] for it in items)  # the rare one is kept
    assert by_reason == {"result_not_in_evidence": 11}


# ── preview vs persisted / write reports ─────────────────────────────────


async def _doc(db):
    meta = {"ocr_engine": "qwen-local", "curated": {"sidecar_id": f"s{DOC}"}}
    await db.db.execute(
        "INSERT INTO documents (id, file_id, filename, original_filename, category, mime_type, "
        "size_bytes, patient_id, gdrive_id, structured_metadata, document_date) "
        "VALUES (?, ?, ?, ?, 'genetics', 'application/pdf', 1, ?, ?, ?, ?)",
        (DOC, f"gdrive:g{DOC}", f"d{DOC}.pdf", f"d{DOC}.pdf", PRIMARY_TEST_UUID, f"g{DOC}",
         json.dumps(meta), DAY),
    )  # fmt: skip
    await db.save_ocr_page(DOC, 1, PAGE, "curated-sidecar")
    await db.db.commit()


def _ctx(db):
    ctx = MagicMock()
    ctx.request_context.lifespan_context = {"db": db}
    return ctx


@pytest.fixture
def local_model(monkeypatch):
    from oncofiles import config

    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", "http://local.invalid/v1")
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL", "mock-model")
    monkeypatch.setattr(config, "LLM_CLINICAL_EXTRACT_DISABLED", False)
    monkeypatch.setattr(llm, "chat", model_chat)
    monkeypatch.setattr(tool, "_reocr_jobs", {})
    monkeypatch.setattr(tool, "_readme_births", {PRIMARY_TEST_UUID: {DOB}})
    monkeypatch.setattr(pre_store, "make_copy", lambda db, job: f"oncofiles-copy-{job}.db")


def test_the_keys_are_never_persisted():
    for key in NEW_KEYS:
        assert key not in dry_report.DOC_KEYS
        assert key not in tool._CLINICAL_DOC_KEYS


async def test_preview_carries_the_items_but_its_persisted_row_does_not(db, local_model):
    await _doc(db)
    await tool.curated_clinical_extract_preview(_ctx(db), [DOC])
    await asyncio.wait_for(tool._reocr_jobs[PRIMARY_TEST_UUID]["task"], 10)
    job = tool._reocr_jobs[PRIMARY_TEST_UUID]
    assert job["state"] == "done", job
    (entry,) = job["report"]["documents"]
    assert len(entry["unverified_items_masked"]) == 2
    assert entry["unverified_items_masked_omitted"] == 0
    _assert_masked(entry["unverified_items_masked"])
    async with db.db.execute(
        "SELECT report_json FROM curated_runs WHERE trigger = 'dry_report'"
    ) as cur:
        rows = [r[0] for r in await cur.fetchall()]
    assert rows
    for raw in rows:
        assert not any(key in raw for key in NEW_KEYS)
        assert "KRAS" not in raw


async def test_a_write_report_never_carries_the_items(db, local_model):
    await _doc(db)
    await tool.curated_clinical_extract(_ctx(db), [DOC], dry_run=False)
    await asyncio.wait_for(tool._reocr_jobs[PRIMARY_TEST_UUID]["task"], 10)
    job = tool._reocr_jobs[PRIMARY_TEST_UUID]
    assert job["state"] == "done", job
    dumped = json.dumps(job["report"], ensure_ascii=False)
    assert not any(key in dumped for key in NEW_KEYS)
    async with db.db.execute("SELECT report_json FROM curated_runs") as cur:
        assert not any(k in (r[0] or "") for r in await cur.fetchall() for k in NEW_KEYS)


async def test_items_say_where_the_quote_sits_and_show_the_method_line(db):
    """#1447 diagnostics: the lab's evidence shape (lines, table row) and, for
    a biomarker naming one, its method line masked and located."""
    out, vocab = await _out(db)
    known = lx.clinical_known_words(vocab)
    items, _, _ = lx.unverified_items_masked(out["items"], [(1, PAGE)], known)
    row = next(it for it in items if it["evidence_located"])
    assert row["in_table_row"] is True and row["evidence_lines"] == 1
    assert row["evidence_spans_lines"] is False
    assert "method_evidence_masked" not in row  # no method line was given
    nowhere = next(it for it in items if not it["evidence_located"])
    assert nowhere["in_table_row"] is False
    item = dict(next(i for i in out["items"] if i["verification"] != "machine"))
    item["fields"] = {**item["fields"], "method_evidence": "Molekulárna analýza NGS"}
    (entry,), _, _ = lx.unverified_items_masked([item], [(1, PAGE)], known)
    assert entry["method_evidence_located"] is True
    assert not RAW_DIGIT.search(entry["method_evidence_masked"])
    gone = dict(item, fields={**item["fields"], "method_evidence": "Metóda: Kvetinova 2027"})
    (entry,), _, _ = lx.unverified_items_masked([gone], [(1, PAGE)], known)
    assert entry["method_evidence_located"] is False
    assert "Kvetinova" not in entry["method_evidence_masked"]

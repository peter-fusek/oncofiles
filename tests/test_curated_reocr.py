"""Local re-OCR of uncertain transcriptions (#660). Synthetic data only."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from oncofiles.curated import llm, reocr
from oncofiles.curated.facts_rules import Vocabulary
from oncofiles.curated.indexer import parse_sidecar
from tests.test_curated_runner import LABS, LOGS, FakeDrive

NOW = datetime(2027, 5, 3, 21, 0, tzinfo=UTC)
OLD_SIDECAR = (
    "---\n"
    "source_file: 20270412-JanaTestova-LabX-Labs-KrvnyObraz.pdf\n"
    "doc_date: 2027-04-12\n"
    "doc_type: Labs\n"
    "diagnoses:\n"
    "  - C99.9\n"
    "extraction: tesseract eng-only\n"
    "handwritten: false\n"
    "review_needed: false\n"
    "---\n\n"
    "<!-- page 1 -->\nLeukocyty 6,3? [?] G/l 4,0 - 11\n"
)


@pytest.fixture
async def vocab(db):
    return Vocabulary.from_rows(await db.fact_code_vocabulary())


def _pdf(text: str | None) -> bytes:
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    if text:
        page.insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


def test_needs_reocr_reasons():
    assert reocr.needs_reocr({"extraction": "tesseract eng-only"}, []) == ["cowork_ocr"]
    assert reocr.needs_reocr({"ocr_engine": "qwen3-vl-local"}, ["ok"]) == []
    assert reocr.needs_reocr({"ocr_engine": "qwen3-vl"}, ["WBC 4,1 [?]"]) == ["ocr_uncertain"]
    assert reocr.needs_reocr({}, ["a [?]"]) == ["cowork_ocr", "ocr_uncertain"]


def test_reconcile_flags_only_lines_the_second_pass_does_not_confirm():
    first = ["Leukocyty 6,37 G/l\nHemoglobín 131 g/l\nPoznámka bez čísel"]
    second = ["Leukocyty 6,87 G/l\nHemoglobín 131 g/l\nPoznámka bez čísel"]
    pages, flagged = reocr.reconcile(first, second)
    assert flagged == 1
    lines = pages[0].splitlines()
    assert lines[0].endswith("[?]") and not lines[1].endswith("[?]")
    assert lines[2] == "Poznámka bez čísel"
    again, n = reocr.reconcile(pages, second)  # an existing [?] is not doubled
    assert not n
    assert again[0].count("[?]") == flagged


def test_rewrite_keeps_front_matter_and_replaces_body():
    rr = reocr.Reread(["Leukocyty 7,93 G/l", "Strana B"], "vision2", "qwenvl")
    new = reocr.rewrite_sidecar(OLD_SIDECAR, rr, previous_engine="tesseract", now=NOW)
    front, pages = parse_sidecar(new)
    assert front["doc_date"] == "2027-04-12" and front["doc_type"] == "Labs"
    assert front["extraction"] == "vision2" and front["ocr_engine"] == "qwenvl"
    assert front["reocr_previous_engine"] == "tesseract"
    assert "  - C99.9" in new  # list continuation lines are kept verbatim
    assert pages == ["Leukocyty 7,93 G/l", "Strana B"]


def test_reread_uses_a_real_text_layer_without_the_model(monkeypatch):
    monkeypatch.setattr(llm, "chat", lambda *a, **k: pytest.fail("no model for a text layer"))
    text = "Leukocyty 6,37 G/l 4,0 - 11 " * 6
    rr = reocr.reread("lab.pdf", _pdf(text))
    assert rr.method == "text_layer" and rr.engine == "pymupdf"
    assert "6,37" in rr.pages[0]


def test_reread_two_vision_passes_with_high_effort(monkeypatch):
    calls = []
    # pass 1 (whole page), then pass 2 as two halves (#883)
    answers = iter(["Leukocyty 6,37 G/l", "Leukocyty 6,87 G/l", ""])

    def fake_chat(system, content, **kw):
        calls.append(kw)
        return next(answers)

    monkeypatch.setattr(llm, "chat", fake_chat)
    monkeypatch.setattr(llm, "model_id", lambda: "qwen-local")
    rr = reocr.reread("scan.pdf", _pdf(None))
    assert rr.method == "vision2" and rr.engine == "qwen-local"
    assert len(calls) == 3 and all(c["reasoning_effort"] == "high" for c in calls)
    assert rr.flagged_lines == 1 and rr.pages[0].endswith("[?]")


def _setup():
    drive = FakeDrive()
    src = drive.add("20270412-JanaTestova-LabX-Labs-KrvnyObraz.pdf", drive.folder[LABS],
                    _pdf("Leukocyty 6,37 G/l 4,0 - 11 " * 6))  # fmt: skip
    side = drive.add("20270412-JanaTestova-LabX-Labs-KrvnyObraz.pdf.md", drive.folder[LABS],
                     OLD_SIDECAR.encode())  # fmt: skip
    doc = {"document_id": 7, "filename": "20270412-JanaTestova-LabX-Labs-KrvnyObraz.pdf",
           "gdrive_id": src, "sidecar_id": side, "engine": "tesseract eng-only",
           "reasons": ["cowork_ocr"]}  # fmt: skip
    return drive, doc, side


async def test_dry_run_writes_nothing(vocab):
    drive, doc, side = _setup()
    rep = reocr.run_reocr(drive, drive.root, [doc], vocab, dry_run=True, now=NOW)
    d = rep.documents[0]
    assert d.result == "previewed" and d.method == "text_layer"
    assert d.uncertain_before == 1 and d.uncertain_after == 0
    assert drive.writes == []
    assert drive.items[side]["content"] == OLD_SIDECAR.encode()


async def test_real_run_backs_up_before_updating_in_place(vocab):
    drive, doc, side = _setup()
    rep = reocr.run_reocr(drive, drive.root, [doc], vocab, dry_run=False, now=NOW)
    assert rep.documents[0].result == "rewritten"
    kinds = [w[0] for w in drive.writes]
    assert kinds == ["create", "update"]  # backup first, never a delete or move
    backup = drive.find(drive.folder[LOGS], f"_reocr-backup-20270503-210000-{doc['filename']}.md")
    assert backup and drive.items[backup]["content"] == OLD_SIDECAR.encode()
    front, pages = parse_sidecar(drive.items[side]["content"].decode())
    assert front["extraction"] == "text_layer" and "6,37" in pages[0]


async def test_failed_reread_writes_nothing(vocab, monkeypatch):
    drive, doc, _ = _setup()
    monkeypatch.setattr(
        reocr, "reread", lambda *a, **k: reocr.Reread([], "none", "-", error="LLM down")
    )
    rep = reocr.run_reocr(drive, drive.root, [doc], vocab, dry_run=False, now=NOW)
    assert rep.documents[0].result == "failed" and drive.writes == []


async def test_stop_skips_remaining_documents(vocab):
    drive, doc, _ = _setup()
    rep = reocr.run_reocr(drive, drive.root, [doc], vocab, dry_run=False, now=NOW,
                          stop=lambda: True)  # fmt: skip
    assert rep.documents[0].result == "skipped" and drive.writes == []


def test_reocr_job_counts_as_an_active_run():
    from oncofiles.tools import curated as tool

    tool._reocr_jobs["p-test"] = {"state": "running"}
    try:
        assert tool.run_active() is True
    finally:
        tool._reocr_jobs.pop("p-test")
    assert tool.run_active() is False


async def test_targets_prefer_documents_with_unverified_facts(db):
    import json as _json

    from oncofiles.tools import curated as tool
    from tests.conftest import PRIMARY_TEST_UUID

    def meta(engine):
        return _json.dumps({"curated": {"sidecar_id": "side"}, "ocr_engine": engine})

    rows = [  # id, gdrive id, mime, engine, unverified facts
        (9101, "g1", "application/pdf", "tesseract eng-only", 3),
        (9102, "g2", "application/pdf", "tesseract eng-only", 0),
        (9103, "g3", "application/pdf", "qwen-local", 2),
        (9104, "g4", "application/vnd.google-apps.document", "claude-vision", 4),
        (9105, "g5", "application/pdf", "claude-vision", 7),
    ]
    for doc_id, gid, mime, engine, n in rows:
        await db.db.execute(
            "INSERT INTO documents (id, file_id, filename, original_filename, category, "
            "mime_type, size_bytes, patient_id, gdrive_id, structured_metadata) "
            "VALUES (?, ?, ?, ?, 'labs', ?, 1, ?, ?, ?)",
            (doc_id, f"gdrive:{gid}", f"d{doc_id}.pdf", f"d{doc_id}.pdf", mime,
             PRIMARY_TEST_UUID, gid, meta(engine)),
        )  # fmt: skip
        for _ in range(n):
            await db.db.execute(
                "INSERT INTO clinical_records (patient_id, record_type, source_document_id, "
                "param, verification, source) VALUES (?, 'lab', ?, 'X', 'unverified', 't')",
                (PRIMARY_TEST_UUID, doc_id),
            )
    await db.db.commit()
    got = await tool._reocr_targets(db, PRIMARY_TEST_UUID, None)
    assert [t["document_id"] for t in got] == [9105, 9101]  # most unverified first
    everything = await tool._reocr_targets(db, PRIMARY_TEST_UUID, None, only_with_facts=False)
    assert {t["document_id"] for t in everything} == {9105, 9101, 9102}  # never 9103 / 9104


async def test_guard_never_rewrites_when_values_would_be_lost(vocab, monkeypatch):
    report = (
        "---\ndoc_date: 2027-06-20\ndoc_type: Report\nextraction: tesseract eng-only\n---\n\n"
        "<!-- page 1 -->\nLab 12.6.2027: WBC 5,10; HGB 121; PLT 240; CEA 4,4\n"
    )
    drive = FakeDrive()
    src = drive.add("r.pdf", drive.folder[LABS], b"%PDF")
    side = drive.add("r.pdf.md", drive.folder[LABS], report.encode())
    doc = {"document_id": 8, "filename": "r.pdf", "gdrive_id": src, "sidecar_id": side,
           "engine": "tesseract eng-only", "reasons": ["cowork_ocr"]}  # fmt: skip
    monkeypatch.setattr(
        reocr,
        "reread",
        lambda *a, **k: reocr.Reread(
            ["Lab 12.6.2027: WBC 5,10; HGB 121; CEA 4,4"], "vision2", "qwen-local"
        ),
    )  # PLT dropped
    rep = reocr.run_reocr(drive, drive.root, [doc], vocab, dry_run=False, now=NOW)
    d = rep.documents[0]
    assert d.result == "review" and d.lost_codes == {"PLT": 1}
    # the sidecar stays; the new text is kept as one candidate in logs
    assert [w[0] for w in drive.writes] == ["create"] and d.candidate
    assert drive.items[side]["content"] == report.encode()


# ── #667: bounded memory ──


def _scan_pdf(pages: int) -> bytes:
    import pymupdf

    doc = pymupdf.open()
    for _ in range(pages):
        doc.new_page()
    data = doc.tobytes()
    doc.close()
    return data


def test_vision_reads_page_by_page_with_one_shared_client(monkeypatch):
    calls = []

    def fake_chat(system, content, **kw):
        calls.append((content[0]["text"], kw["client"]))
        return "Leukocyty 7,93 G/l"

    monkeypatch.setattr(llm, "chat", fake_chat)
    n = 3
    rr = reocr.reread("scan.pdf", _scan_pdf(n))
    assert rr.method == "vision2" and len(rr.pages) == n
    # both passes of a page (pass 2 as two halves, #883) before the next page:
    # only one page is ever rendered
    expected = [
        prompt
        for i in range(n)
        for prompt in (reocr.tile_prompt(i, n, None), reocr.tile_prompt(i, n, (1, 2)),
                       reocr.tile_prompt(i, n, (2, 2)))
    ]  # fmt: skip
    assert [c[0] for c in calls] == expected
    shared = calls[0][-1]
    assert shared is not None and all(c[-1] is shared for c in calls)


def test_isolated_reader_runs_in_a_child_and_never_raises(monkeypatch):
    rr = reocr.reread_isolated("lab.pdf", _pdf("Leukocyty 6,37 G/l 4,0 - 11 " * 6))
    assert rr.method == "text_layer" and "6,37" in rr.pages[0] and rr.error is None

    import subprocess

    def broken_run(*a, **k):
        raise OSError("no exec")

    monkeypatch.setattr(subprocess, "run", broken_run)
    bad = reocr.reread_isolated("lab.pdf", b"%PDF")
    assert bad.error and bad.error.startswith("worker:") and bad.pages == []


def test_child_is_local_only_and_gets_no_secrets(monkeypatch):
    import json as _json
    import subprocess
    import sys

    from oncofiles.curated import reocr_child

    for key in reocr_child.SECRET_PROBES:
        monkeypatch.setenv(key, "test-secret-not-real")
    monkeypatch.setenv("LOCAL_LLM_MODEL", "qwen-local")
    env = reocr_child.child_env()
    assert env["LOCAL_LLM_MODEL"] == "qwen-local"
    assert not set(reocr_child.SECRET_PROBES) & set(env)
    proc = subprocess.run(
        [sys.executable, "-m", "oncofiles.curated.reocr_child", "--probe"],
        capture_output=True, env=env, check=True,
    )  # fmt: skip
    seen = _json.loads(proc.stdout)
    address_space, cpu = seen.pop("limits")
    assert seen == {"cloud_forbidden": True, "secrets": []}
    # #1618: bounded like the PDF child (macOS refuses the address-space limit)
    assert cpu == reocr.CHILD_TIMEOUT_S + 5
    if sys.platform.startswith("linux"):
        from oncofiles.curated import pdf_child

        assert pdf_child.AS_LIMIT_DEFAULT <= address_space <= pdf_child.AS_LIMIT_MAX


async def test_no_document_starts_above_the_rss_limit(vocab):
    drive, doc, side = _setup()
    rep = reocr.run_reocr(drive, drive.root, [doc], vocab, dry_run=False, now=NOW,
                          rss_limit_mb=450, rss_mb=lambda: 480.0,
                          reader=lambda *a, **k: pytest.fail("must not read"))  # fmt: skip
    d = rep.documents[0]
    assert d.result == "skipped" and "480" in d.error and drive.writes == []


async def test_reocr_jobs_are_persisted_apart_from_curated_runs(db):
    from tests.conftest import PRIMARY_TEST_UUID

    run = await db.insert_curated_run(patient_id=PRIMARY_TEST_UUID, dry_run=True, trigger="mcp")
    await db.finish_curated_run(
        run, patient_id=PRIMARY_TEST_UUID, status="ok", message="", report={}
    )
    job = await db.insert_curated_run(patient_id=PRIMARY_TEST_UUID, dry_run=False, trigger="reocr")
    # a re-OCR job is never mistaken for a curated run (preview gate, history)
    assert (await db.get_last_curated_run(patient_id=PRIMARY_TEST_UUID))["id"] == run
    assert [r["id"] for r in await db.list_curated_runs(patient_id=PRIMARY_TEST_UUID)] == [run]
    # a restart reports the cut job instead of losing it
    assert await db.mark_interrupted_curated_runs() == 1
    last = await db.get_last_reocr_job(patient_id=PRIMARY_TEST_UUID)
    assert last["id"] == job and last["status"] == "interrupted"
    assert await db.get_last_reocr_job(patient_id="someone-else") is None


# ── #674: same-day retry, already handled documents ──


async def test_a_same_day_retry_gets_its_own_backup(vocab):
    from datetime import timedelta

    drive, doc, side = _setup()
    reocr.run_reocr(drive, drive.root, [{**doc, "explicit": True}], vocab, dry_run=False, now=NOW)
    later = NOW + timedelta(minutes=7)
    rep = reocr.run_reocr(drive, drive.root, [{**doc, "explicit": True}], vocab, dry_run=False,
                          now=later)  # fmt: skip
    assert rep.documents[0].result == "rewritten"
    backups = [n for n in drive.names(drive.folder[LOGS]) if n.startswith("_reocr-backup-")]
    assert len(backups) == 2  # two backups, nothing overwritten


async def test_an_existing_backup_name_is_never_overwritten(vocab):
    drive, doc, side = _setup()
    name = f"_reocr-backup-{NOW:%Y%m%d-%H%M%S}-{doc['filename']}.md"
    drive.add(name, drive.folder[LOGS], b"earlier backup")
    rep = reocr.run_reocr(drive, drive.root, [{**doc, "explicit": True}], vocab, dry_run=False,
                          now=NOW)  # fmt: skip
    assert rep.documents[0].result == "failed"
    assert drive.items[drive.find(drive.folder[LOGS], name)]["content"] == b"earlier backup"
    assert drive.items[side]["content"] == OLD_SIDECAR.encode()


async def test_handled_documents_are_skipped_unless_listed(vocab):
    for marker in ("_reocr-backup-20270101-", "_reocr-text-20270101-"):
        drive, doc, side = _setup()
        drive.add(f"{marker}{doc['filename']}.md", drive.folder[LOGS], b"x")
        auto = reocr.run_reocr(drive, drive.root, [doc], vocab, dry_run=False, now=NOW)
        assert auto.documents[0].result == "skipped" and drive.writes == []
        listed = reocr.run_reocr(drive, drive.root, [{**doc, "explicit": True}], vocab,
                                 dry_run=False, now=NOW)  # fmt: skip
        assert listed.documents[0].result == "rewritten"


async def test_lab_sheets_are_chosen_before_reports(db):
    import json as _json

    from oncofiles.tools import curated as tool
    from tests.conftest import PRIMARY_TEST_UUID

    meta = _json.dumps({"curated": {"sidecar_id": "side"}, "ocr_engine": "tesseract eng-only"})
    for doc_id, cat, n in ((9201, "report", 9), (9202, "labs", 2)):
        await db.db.execute(
            "INSERT INTO documents (id, file_id, filename, original_filename, category, "
            "mime_type, size_bytes, patient_id, gdrive_id, structured_metadata) "
            "VALUES (?, ?, ?, ?, ?, 'application/pdf', 1, ?, ?, ?)",
            (doc_id, f"gdrive:g{doc_id}", f"d{doc_id}.pdf", f"d{doc_id}.pdf", cat,
             PRIMARY_TEST_UUID, f"g{doc_id}", meta),
        )  # fmt: skip
        for _ in range(n):
            await db.db.execute(
                "INSERT INTO clinical_records (patient_id, record_type, source_document_id, "
                "param, verification, source) VALUES (?, 'lab', ?, 'X', 'unverified', 't')",
                (PRIMARY_TEST_UUID, doc_id),
            )
    await db.db.commit()
    got = await tool._reocr_targets(db, PRIMARY_TEST_UUID, None)
    assert [t["document_id"] for t in got] == [9202, 9201]
    assert not any(t["explicit"] for t in got)
    listed = await tool._reocr_targets(db, PRIMARY_TEST_UUID, [9201])
    assert [t["document_id"] for t in listed] == [9201] and listed[0]["explicit"]


def test_handled_before_matches_the_exact_file_name():
    names = ["_reocr-backup-20270101-120000-b-Labs.pdf.md", "_reocr-text-20270101-x.pdf.md"]
    assert reocr.handled_before(names, "b-Labs.pdf")
    assert reocr.handled_before(names, "x.pdf")
    assert not reocr.handled_before(names, "Labs.pdf")  # a hyphen-suffix is another file
    assert not reocr.handled_before(["_reocr-backup-20270101-a.pdf.md.bak"], "a.pdf")


def test_parallel_passes_equal_sequential_passes(monkeypatch):
    """#593: concurrent passes are independent requests and give the same result."""
    import threading

    threads = set()

    def fake_chat(system, content, **kw):
        threads.add(threading.get_ident())
        page = content[0]["text"]
        return f"{page} img={len(content[1]['image_url']['url'])}"  # depends only on its input

    monkeypatch.setattr(llm, "chat", fake_chat)
    pages, dpis = 3, [100, 120]
    pdf = _scan_pdf(pages)
    seq = reocr._vision_passes(pdf, "pdf", dpis, client=object(), parallel=1)
    threads.clear()
    par = reocr._vision_passes(pdf, "pdf", dpis, client=object(), parallel=len(dpis))
    assert par == seq and len(seq) == len(dpis) and len(seq[0]) == pages
    assert seq[0] != seq[1]  # the two resolutions are separate requests


def test_reread_parallelism_is_capped_by_running_jobs(monkeypatch):
    """#593: re-reads never hold more than 3 LM Studio slots together."""
    from oncofiles import config
    from oncofiles.tools import curated as tool

    monkeypatch.setattr(config, "REOCR_PARALLEL_PASSES", 2)
    monkeypatch.setattr(tool, "_reocr_jobs", {"p1": {"state": "running"}})
    assert tool._reread_parallel() == 2  # alone: both passes at once
    monkeypatch.setattr(tool, "_reocr_jobs", {"p1": {"state": "running"},
                                               "p2": {"state": "running"}})  # fmt: skip
    assert tool._reread_parallel() == 1  # two patients: one pass each
    monkeypatch.setattr(config, "REOCR_PARALLEL_PASSES", 1)
    monkeypatch.setattr(tool, "_reocr_jobs", {})
    assert tool._reread_parallel() == 1  # default: sequential


def _scanned_pdf_with_invisible_text(text: str) -> bytes:
    """A 'scan': a full-page image with an invisible OCR text layer on top."""
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 60, 80), False)
    pix.clear_with(230)
    page.insert_image(page.rect, pixmap=pix)
    page.insert_text((72, 72), text, render_mode=3)
    data = doc.tobytes()
    doc.close()
    return data


def test_only_a_born_digital_text_layer_is_trusted(monkeypatch):
    import pymupdf

    text = "Leukocyty 7,21 G/l 4,0 - 11 " * 6
    with pymupdf.open(stream=_pdf(text), filetype="pdf") as doc:
        assert reocr.born_digital(doc[0])
    with pymupdf.open(stream=_scanned_pdf_with_invisible_text(text), filetype="pdf") as doc:
        assert not reocr.born_digital(doc[0])
    # an OCR'd layer is ignored: the scan goes to the vision path instead
    monkeypatch.setattr(llm, "chat", lambda *a, **k: "Leukocyty 7,21 G/l")
    monkeypatch.setattr(llm, "model_id", lambda: "qwen-local")
    rr = reocr.reread("scan.pdf", _scanned_pdf_with_invisible_text(text))
    assert rr.method == "vision2"
    assert reocr.reread("lab.pdf", _pdf(text)).method == "text_layer"


def test_a_transparent_text_layer_is_not_born_digital():
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Leukocyty 7,21 G/l " * 8, fill_opacity=0)
    with pymupdf.open(stream=doc.tobytes(), filetype="pdf") as again:
        assert not reocr.born_digital(again[0])
    doc.close()


@pytest.mark.parametrize(
    ("ocr_marker", "reocr_thinking", "expected"),
    [
        (True, "auto", (False, True)),  # #1044 production: thinking off + marker
        (True, "off", (False, True)),
        (True, "on", (None, None)),  # explicit "on": the re-OCR passes' rollback
        (False, "auto", (None, None)),  # the rollback env: the pre-#1044 requests
        (False, "on", (None, None)),
        (False, "off", (False, None)),
    ],
)
def test_pass_mode_follows_the_ocr_marker_and_reocr_thinking(
    monkeypatch, ocr_marker, reocr_thinking, expected
):
    from oncofiles import config

    sent = []
    monkeypatch.setattr(config, "OCR_REASONING_MARKER", ocr_marker)
    monkeypatch.setattr(config, "REOCR_THINKING", reocr_thinking)
    monkeypatch.setattr(
        llm,
        "chat",
        lambda *a, **k: sent.append((k.get("thinking"), k.get("reasoning_marker"))) or "x",
    )
    reocr._vision_passes(_scan_pdf(1), "pdf", [100], client=object())
    assert sent == [expected]


def test_reocr_thinking_defaults_to_auto(monkeypatch):
    import importlib

    from oncofiles import config

    monkeypatch.delenv("REOCR_THINKING", raising=False)
    monkeypatch.delenv("LOCAL_LLM_OCR_REASONING_MARKER", raising=False)
    try:
        importlib.reload(config)
        assert config.REOCR_THINKING == "auto"
        assert config.OCR_REASONING_MARKER is True
    finally:
        monkeypatch.undo()
        importlib.reload(config)


def test_chat_payload_carries_enable_thinking(monkeypatch):
    import httpx

    from oncofiles import config

    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", "http://llm.test/v1")
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL", "qwen-local")
    bodies = []

    def handler(request):
        import json as _json

        bodies.append(_json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"},
                                                      "finish_reason": "stop"}]})  # fmt: skip

    client = httpx.Client(transport=httpx.MockTransport(handler))
    llm.chat("sys", "hi", client=client, thinking=False)
    llm.chat("sys", "hi", client=client)
    assert bodies[0]["chat_template_kwargs"] == {"enable_thinking": False}
    assert "chat_template_kwargs" not in bodies[1]

"""#1096: word-level misreads and a false 'handwritten' on a printed scan.

* the strict handwriting rule (``LOCAL_LLM_OCR_STRICT_HANDWRITING``, default
  off: the OCR request and every sidecar are byte-identical) replaces one
  sentence of the prompt, adds ``+hand`` to the OCR version and sets a long,
  readable flagged page apart as ``handwritten_doubtful_pages`` (recorded,
  not trusted);
* the two-pass word-level agreement (``REOCR_WORD_AGREEMENT``, default off)
  marks a line whose words the second pass does not have; every re-read
  counts those lines either way (``word_flag_lines``);
* ``curated_reocr(local_reread=True)`` reads a listed local-engine sidecar
  without ``[?]`` and only ever keeps a candidate, never rewrites;
* the dry compare takes ``ocr_prompt="handwriting"`` and reports the counts.

Synthetic only: invented lines, dates 2027+, stub model.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pymupdf
import pytest

from oncofiles import config
from oncofiles.curated import extract, llm, reocr, reocr_compare
from oncofiles.curated.facts_rules import Vocabulary
from oncofiles.tools import curated as tool
from tests.conftest import PRIMARY_TEST_UUID
from tests.test_curated_reocr import NOW
from tests.test_reocr_loss_guard import FRONT, OLD_BODY, _run

# an invented printed report: long, ordinary words, no uncertain line
PRINTED = "\n".join(
    f"Riadok {i}: pacientka je bez tazkosti, nalez je stabilny a kontrola bude podla planu."
    for i in range(1, 25)
)
SHORT_NOTE = "Kontrola o tri tyzdne [?]\nPodpis [?]"
PAGE_A, PAGE_B = 1, 2
PAGES_AB = [PAGE_A, PAGE_B]


@pytest.fixture(autouse=True)
def _switches_off(monkeypatch):
    monkeypatch.setattr(config, "OCR_STRICT_HANDWRITING", False)
    monkeypatch.setattr(config, "OCR_STAMP_MARKER", False)
    monkeypatch.setattr(config, "REOCR_WORD_AGREEMENT", False)
    monkeypatch.setattr(config, "OCR_ORIENTATION", "prefilter")


def _portrait_png() -> bytes:
    doc = pymupdf.open()
    page = doc.new_page(width=300, height=420)
    page.insert_text((20, 40), "Vzorova strana", fontsize=11)
    png = page.get_pixmap(dpi=72).tobytes("png")
    doc.close()
    return png


# --- the prompt switch -------------------------------------------------------


def test_default_request_and_version_are_unchanged():
    assert extract.ocr_system_prompt() is extract.OCR_SYSTEM_PROMPT
    assert extract.ocr_version() == extract.OCR_VERSION
    assert reocr.reocr_system_prompt() == reocr.REOCR_SYSTEM_PROMPT
    assert "MAIN text" not in extract.OCR_SYSTEM_PROMPT


def test_strict_rule_replaces_only_the_handwriting_sentence(monkeypatch):
    strict = extract.ocr_system_prompt(hand=True)
    assert "MAIN text of the page is handwritten" in strict
    assert "monospace" in strict and "If the page is handwritten" not in strict
    assert strict.replace(extract._HAND_RULE_STRICT, extract._HAND_RULE) == (
        extract.OCR_SYSTEM_PROMPT
    )
    assert extract.ocr_version(hand=True) == extract.OCR_VERSION + "+hand"
    both = extract.ocr_system_prompt(stamp=True, hand=True)
    assert "[rotated stamp]" in both and "MAIN text" in both
    assert extract.ocr_version(True, True) == extract.OCR_VERSION + "+stamp+hand"
    monkeypatch.setattr(config, "OCR_STRICT_HANDWRITING", True)  # the env decides None
    assert extract.ocr_system_prompt() == strict
    assert reocr.reocr_system_prompt() == strict + reocr.REOCR_TAIL


def test_prompt_variant_codes():
    assert reocr.prompt_variant(None) == (None, None)
    assert reocr.prompt_variant("plain") == (None, None)
    assert reocr.prompt_variant("stamp") == (True, None)
    assert reocr.prompt_variant("handwriting") == (None, True)
    assert reocr.prompt_variant("stamp+handwriting") == (True, True)
    for code in reocr.OCR_PROMPTS:
        assert reocr.ocr_prompt_error(code) is None
    assert reocr.ocr_prompt_error("hand") is not None


def test_audit_redaction_knows_every_prompt_code():
    from oncofiles import audit_redaction

    assert set(reocr.OCR_PROMPTS) == set(audit_redaction.ENUM_VALUES["ocr_prompt"])


# --- the sanity check --------------------------------------------------------


def test_handwriting_doubtful_only_for_long_readable_pages():
    assert len(PRINTED) >= extract.HAND_DOUBT_MIN_CHARS
    assert extract.handwriting_doubtful(PRINTED)
    assert not extract.handwriting_doubtful(SHORT_NOTE)
    gappy = PRINTED.replace("stabilny", "stabilny [?]")
    assert not extract.handwriting_doubtful(gappy)  # real handwriting reads with gaps


def test_split_is_a_no_op_while_the_rule_is_off(monkeypatch):
    assert extract.split_handwriting([1], [PRINTED]) == ([1], [])
    both = [PRINTED, SHORT_NOTE]
    trusted, doubtful = extract.split_handwriting(PAGES_AB, both, hand=True)
    assert trusted == [PAGE_B] and doubtful == [PAGE_A]
    monkeypatch.setattr(config, "OCR_STRICT_HANDWRITING", True)
    assert extract.split_handwriting([1], [PRINTED]) == ([], [1])


def _ingest(monkeypatch, answer: str):
    systems: list[str] = []

    def fake(system, content, **kw):
        systems.append(system)
        return answer

    monkeypatch.setattr(llm, "chat", fake)
    return extract._vision_extraction([_portrait_png()], 1), systems


def test_ingest_off_keeps_every_flag(monkeypatch):
    ex, systems = _ingest(monkeypatch, "[handwritten]\n" + PRINTED)
    assert systems == [extract.OCR_SYSTEM_PROMPT]
    assert ex.handwritten and ex.handwritten_pages == [1]
    assert ex.handwritten_doubtful_pages == []
    assert "handwritten_doubtful_pages" not in ex.front_matter()
    assert ex.ocr_version == extract.OCR_VERSION


def test_ingest_strict_records_a_printed_page_but_does_not_trust_it(monkeypatch):
    monkeypatch.setattr(config, "OCR_STRICT_HANDWRITING", True)
    ex, systems = _ingest(monkeypatch, "[handwritten]\n" + PRINTED)
    assert systems == [extract.ocr_system_prompt(hand=True)]
    assert not ex.handwritten and ex.handwritten_pages == []
    assert ex.handwritten_doubtful_pages == [1]
    assert ex.front_matter()["handwritten_doubtful_pages"] == [1]
    assert ex.ocr_version == extract.OCR_VERSION + "+hand"
    assert not ex.text.startswith("[handwritten]") and "[handwritten]" not in ex.text


def test_ingest_strict_keeps_a_real_handwritten_note(monkeypatch):
    monkeypatch.setattr(config, "OCR_STRICT_HANDWRITING", True)
    ex, _ = _ingest(monkeypatch, "[handwritten]\n" + SHORT_NOTE)
    assert ex.handwritten and ex.handwritten_pages == [1]
    assert ex.handwritten_doubtful_pages == []


# --- word-level agreement ----------------------------------------------------

FIRST = ["Nalez: pocetne lozisko v pecni 12 mm\nKontrola 14.03.2027"]
SECOND_WORD = ["Nalez: pociatocne lozisko v pecni 12 mm\nKontrola 14.03.2027"]


def test_reconcile_off_marks_numbers_only():
    pages, flagged = reocr.reconcile(FIRST, SECOND_WORD)
    assert (pages, flagged) == (FIRST, 0)
    assert reocr.word_disagreement(FIRST, SECOND_WORD) == 1  # measured either way


def test_reconcile_with_words_marks_the_misread_line():
    pages, flagged = reocr.reconcile(FIRST, SECOND_WORD, words=True)
    assert flagged == 1
    head, tail = pages[0].splitlines()
    want_head, want_tail = FIRST[0].splitlines()
    assert head == want_head + " [?]" and tail == want_tail
    again, n = reocr.reconcile(pages, SECOND_WORD, words=True)
    assert n == 0 and again == pages  # never doubled


def test_word_rule_never_loosens_the_number_rule():
    second = ["Nalez: pocetne lozisko v pecni 13 mm\nKontrola 14.03.2027"]
    for words in (False, True):
        pages, flagged = reocr.reconcile(FIRST, second, words=words)
        assert flagged == 1
        assert pages[0].splitlines()[0].endswith("[?]")
    assert reocr.word_disagreement(FIRST, second) == 0  # already the number rule's line


def test_word_rule_ignores_short_words_and_skipped_pages():
    assert reocr.word_disagreement(["Je to v norme"], ["Ja to v norme"]) == 0
    assert reocr.reconcile(FIRST, [None], words=True) == (FIRST, 0)
    assert reocr.word_disagreement(FIRST, [None]) == 0


def test_env_switch_turns_the_word_rule_on(monkeypatch):
    monkeypatch.setattr(config, "REOCR_WORD_AGREEMENT", True)
    assert reocr.reconcile(FIRST, SECOND_WORD)[1] == 1


def test_reread_reports_word_lines_and_doubtful_pages(monkeypatch):
    def fake_chat(system, content, **kw):
        if "part" in content[0]["text"]:  # a pass-2 half
            return SECOND_WORD[0] + "\n" + PRINTED
        return "[handwritten]\n" + FIRST[0] + "\n" + PRINTED

    monkeypatch.setattr(llm, "chat", fake_chat)
    doc = pymupdf.open()
    doc.new_page().insert_text((40, 60), "Vzor", fontsize=11)
    pdf = doc.tobytes()
    doc.close()
    rr = reocr.reread("x.pdf", pdf, passes=2)
    assert rr.error is None
    assert rr.word_flag_lines == 1 and rr.flagged_lines == 0  # off: counted, not marked
    assert rr.handwritten and rr.handwritten_flagged_pages == [1]
    assert rr.handwritten_doubtful_pages == []

    rr = reocr.reread("x.pdf", pdf, passes=2, ocr_prompt="handwriting")
    assert not rr.handwritten and rr.handwritten_doubtful_pages == [1]
    assert rr.ocr_version == extract.OCR_VERSION + "+hand"
    assert all(r.get("ocr_prompt") == "handwriting" for r in rr.llm_passes)

    monkeypatch.setattr(config, "REOCR_WORD_AGREEMENT", True)
    rr = reocr.reread("x.pdf", pdf, passes=2)
    assert rr.flagged_lines == 1 and rr.word_flag_lines == 1


def test_rewrite_sidecar_records_doubtful_pages_and_drops_stale_ones():
    old = FRONT.replace("---\n\n", "handwritten_doubtful_pages: [2]\n---\n\n", 1) + OLD_BODY
    assert "handwritten_doubtful_pages: [2]" in old
    plain = reocr.Reread(["Text 2027"], "vision2", "qwen-local")
    assert "handwritten_doubtful_pages" not in reocr.rewrite_sidecar(
        old, plain, previous_engine="x", now=NOW
    )
    doubtful = reocr.Reread(["Text 2027"], "vision2", "qwen-local", handwritten_doubtful_pages=[1])
    new = reocr.rewrite_sidecar(old, doubtful, previous_engine="x", now=NOW)
    assert "handwritten_doubtful_pages: [1]" in new and "handwritten: false" in new


# --- explicit re-read of a local-engine sidecar ------------------------------


@pytest.fixture
async def vocab(db):
    return Vocabulary.from_rows(await db.fact_code_vocabulary())


async def test_local_reread_is_candidate_only(vocab):
    drive, side, old, doc, reader = _run([OLD_BODY.strip()])  # a clean, lossless reading
    doc = {**doc, "engine": "qwen-local", "reasons": [reocr.LOCAL_REREAD], "explicit": True}
    rep = reocr.run_reocr(drive, drive.root, [doc], vocab, dry_run=False, now=NOW,
                          reader=reader)  # fmt: skip
    d = rep.documents[0]
    assert d.decision == "review" and d.result == "review"
    assert d.review_reasons == [reocr.LOCAL_REREAD_REVIEW]
    assert d.candidate and d.backup is None
    assert [w[0] for w in drive.writes] == ["create"]  # no update of the sidecar
    assert drive.items[side]["content"] == old.encode()


async def test_the_same_reading_of_a_cowork_sidecar_still_rewrites(vocab):
    drive, _side, _old, doc, reader = _run([OLD_BODY.strip()])
    rep = reocr.run_reocr(drive, drive.root, [doc], vocab, dry_run=False, now=NOW,
                          reader=reader)  # fmt: skip
    assert rep.documents[0].result == "rewritten"  # nothing changed for other reasons


async def _seed_local(db, doc_id: int, *, uncertain: bool = False):
    meta = json.dumps({"curated": {"sidecar_id": f"s{doc_id}"}, "ocr_engine": "qwen-local"})
    await db.db.execute(
        "INSERT INTO documents (id, file_id, filename, original_filename, category, "
        "mime_type, size_bytes, patient_id, gdrive_id, structured_metadata) "
        "VALUES (?, ?, ?, ?, 'report', 'application/pdf', 1, ?, ?, ?)",
        (doc_id, f"gdrive:g{doc_id}", f"d{doc_id}.pdf", f"d{doc_id}.pdf", PRIMARY_TEST_UUID,
         f"g{doc_id}", meta),
    )  # fmt: skip
    await db.db.commit()


async def test_targets_select_a_local_sidecar_only_when_listed_with_local_reread(db):
    await _seed_local(db, 9601)
    assert await tool._reocr_targets(db, PRIMARY_TEST_UUID, [9601]) == []
    assert await tool._reocr_targets(db, PRIMARY_TEST_UUID, None, only_with_facts=False) == []
    assert (
        await tool._reocr_targets(
            db, PRIMARY_TEST_UUID, None, only_with_facts=False, local_reread=True
        )
        == []
    )  # never the default selection
    got = await tool._reocr_targets(db, PRIMARY_TEST_UUID, [9601], local_reread=True)
    assert [(t["document_id"], t["reasons"], t["explicit"]) for t in got] == [
        (9601, [reocr.LOCAL_REREAD], True)
    ]


async def test_start_reocr_refuses_local_reread_without_ids(db):
    out = await tool.start_reocr(db, PRIMARY_TEST_UUID, local_reread=True)
    assert out == {"error": "missing_field", "param": "document_ids"}


async def test_tool_passes_local_reread_through(db):
    ctx = MagicMock()
    ctx.request_context.lifespan_context = {"db": db}
    seen = {}

    async def fake_start(_db, _pid, **kw):
        seen.update(kw)
        return {"status": "ok"}

    with (
        patch.object(tool, "start_reocr", fake_start),
        patch.object(tool, "_resolve_patient_id", AsyncMock(return_value=PRIMARY_TEST_UUID)),
        patch.object(tool, "_get_db", lambda _ctx: db),
    ):
        await tool.curated_reocr(ctx, document_ids=[9601], local_reread=True)
    assert seen["local_reread"] is True and seen["document_ids"] == [9601]


# --- the dry compare ---------------------------------------------------------


def test_compare_reports_handwriting_and_word_counts(vocab):
    today = FRONT + "<!-- page 1 -->\n" + OLD_BODY
    drive = MagicMock()
    drive.download_capped.side_effect = lambda fid, **kw: (
        today.encode() if fid == "side" else b"%PDF"
    )
    d = {"id": 5, "filename": "a.pdf", "gdrive_id": "src", "mime_type": "application/pdf",
         "structured_metadata": {"curated": {"sidecar_id": "side"}}}  # fmt: skip
    seen = {}

    def reader(*a, **kw):
        seen.update(kw)
        return reocr.Reread([OLD_BODY.strip()], "vision2", "qwen-local", dpi=[150, 200],
                            handwritten_flagged_pages=[1], handwritten_doubtful_pages=[1],
                            word_flag_lines=3)  # fmt: skip

    res = reocr_compare.compare_one(drive, d, vocab, reader=reader, ocr_prompt="handwriting")
    assert seen["ocr_prompt"] == "handwriting"
    assert res["vision"]["handwritten_flagged_pages"] == 1
    assert res["vision"]["handwritten_doubtful_pages"] == 1
    assert res["words"] == {"word_flag_lines": 3, "word_agreement_on": False,
                            "word_overlap": 1.0, "mixed_script_words_today": 0,
                            "mixed_script_words_new": 0, "script_retry_pages": 0,
                            "script_mixed_before": 0, "script_mixed_after": 0,
                            "script_seconds": 0.0}  # fmt: skip

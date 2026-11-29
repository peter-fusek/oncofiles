"""A search hit on page text cites the page it matched (#1061).

A fact held only as page text (a blood group printed in a report, never an
indexed fact) is found through ``search_documents``; the hit now carries
``matched_page`` + a bounded ``match_snippet``, so an answer that repeats the
matched words cites that page instead of becoming ``uncited``.

Synthetic data only: the invented patient of the chat core tests, invented
report text, dates 2027+.
"""

from __future__ import annotations

import json
from datetime import date

from oncofiles.chat import core, prompts
from oncofiles.chat import tools as chat_tools
from oncofiles.chat.scope import chat_scope
from oncofiles.models import DocumentCategory
from oncofiles.tools import documents
from tests import test_1020_chat_core as _base
from tests.helpers import make_doc
from tests.source_refs_compat_fixture import _Ctx
from tests.test_1020_chat_core import (  # noqa: F401 (fixtures)
    A,
    B,
    _chat_state,
    _fake,
    _seq,
    act,
    ask,
)

seeded = _base.seeded  # the chat core tests' synthetic patient (fixture)

PAGE_TWO = 2
BLOOD_LINE = "Krvná skupina: A Rh+"
PAGE_ONE_TEXT = "Ambulantná kontrola. Pacientka bez ťažkostí, pokračuje v liečbe."
PAGE_TWO_TEXT = (
    "Anamnéza: alergie neguje. " + "Výplň textu správy. " * 30 + f"{BLOOD_LINE}. "
    + "Odporúčanie: kontrola o tri mesiace. " * 20
)  # fmt: skip
SEARCH = act("tool", name="search_documents", args={"text": "krvná skupina"})
OLD_KEYS = {
    "id", "file_id", "filename", "document_date", "institution", "category", "description",
    "gdrive_url", "dashboard_url", "source_ref",
}  # fmt: skip
NEW_KEYS = {"matched_page", "match_snippet"}


async def _blood_report(db, pid=A, n=7) -> int:
    doc = make_doc(
        file_id=f"chat_bg_{pid[-2:]}_{n}",
        filename=f"20270410_Vzor_UstavLipova_Report_Kontrola{n}.pdf",
        original_filename=f"kontrola{n}.pdf",
        document_date=date(2027, 4, 10),
        institution="UstavLipova",
        category=DocumentCategory.REPORT,
        description="Kontrola",
        gdrive_id=f"gdchatbg{pid[-2:]}{n}",
    )
    did = (await db.insert_document(doc, patient_id=pid)).id
    await db.save_ocr_page(did, 1, PAGE_ONE_TEXT, "curated-sidecar")
    await db.save_ocr_page(did, PAGE_TWO, PAGE_TWO_TEXT, "curated-sidecar")
    await db.db.commit()
    return did


# ── search_documents ──


async def test_search_hit_carries_page_and_bounded_snippet(seeded, db):
    did = await _blood_report(db)
    other = await _blood_report(db, pid=B, n=8)  # another patient's page: never read
    rows = json.loads(await documents.search_documents(_Ctx(db), text="krvná skupina"))
    (row,) = [r for r in rows["documents"] if r["id"] == did]
    assert other not in {r["id"] for r in rows["documents"]}
    assert row["matched_page"] == PAGE_TWO and BLOOD_LINE in row["match_snippet"]
    assert len(row["match_snippet"]) <= documents.SNIPPET_MAX_CHARS
    assert row["source_ref"]["page"] == PAGE_TWO
    assert BLOOD_LINE in row["source_ref"]["evidence"]
    assert row["source_ref"]["dashboard_url"].endswith(f"#doc={did}&page={PAGE_TWO}")


async def test_search_keeps_its_existing_keys(seeded, db):
    did = await _blood_report(db)
    hit = json.loads(await documents.search_documents(_Ctx(db), text="skupina"))["documents"]
    (row,) = [r for r in hit if r["id"] == did]
    assert set(row) >= OLD_KEYS and set(row) - OLD_KEYS == NEW_KEYS
    # a match outside the page text, or no text at all: no new key
    by_name = json.loads(await documents.search_documents(_Ctx(db), text="Kontrola7"))
    plain = json.loads(await documents.search_documents(_Ctx(db), category="report"))
    for r in by_name["documents"] + plain["documents"]:
        assert not NEW_KEYS & set(r)
        assert r["source_ref"]["page"] is None and r["source_ref"]["evidence"] is None


def test_snippet_is_bounded():
    long_page = "x " * 5000 + "Krvná skupina: 0 Rh-" + " y" * 5000
    count, snippet = documents.page_snippet(long_page, ["skupina"])
    assert count == 1 and "skupina" in snippet
    assert len(snippet) <= documents.SNIPPET_MAX_CHARS <= 400
    assert documents.page_snippet(long_page, ["nenájdené"]) is None
    # the page with the most terms wins
    assert documents.page_snippet("krvná skupina", ["krvná", "skupina"])[0] == 2


async def test_genotype_document_never_gets_a_snippet(seeded, db):
    raw = make_doc(file_id="chat_bg_raw", filename="raw_data_export.txt",
                   original_filename="r.txt", mime_type="text/plain",
                   category=DocumentCategory.GENETICS, document_date=date(2027, 2, 1))  # fmt: skip
    raw_id = (await db.insert_document(raw, patient_id=A)).id
    await db.save_ocr_page(raw_id, 1, "Krvná skupina rs1001 AA", "curated-sidecar")
    marked = await _blood_report(db, n=9)
    await db.save_ocr_page(marked, 3, "Krvná skupina rs2002 rs3003", "curated-sidecar")
    await db.db.commit()
    rows = json.loads(await documents.search_documents(_Ctx(db), text="krvná"))["documents"]
    by_id = {r["id"]: r for r in rows}
    assert not NEW_KEYS & set(by_id[raw_id])
    assert by_id[marked]["matched_page"] == PAGE_TWO  # the rsID page gives no snippet
    assert "rs2002" not in by_id[marked]["match_snippet"]
    with chat_scope(A):
        hits = await chat_tools.run_tool(db, "search_documents", {"text": "krvná"})
    assert hits.ok and "rs1001" not in hits.text and "raw_data_export" not in hits.text
    assert raw_id not in {c.document_id for c in chat_tools.citation_candidates([hits])
                          if c.page is not None}  # fmt: skip


# ── chat ──


async def test_page_text_fact_cites_the_matched_page(seeded, db, monkeypatch):
    did = await _blood_report(db)
    _fake(monkeypatch, _seq(SEARCH, act("answer", text="Vaša krvná skupina je A Rh+.")))
    out = await ask(db, "Akú mám krvnú skupinu?")
    assert out["done"]["result"] == "answered" and not out["done"]["uncited_replaced"]
    cite = next(c for c in out["citations"] if c["document_id"] == did)
    assert cite["page"] == PAGE_TWO and BLOOD_LINE in (cite["evidence"] or "")
    assert cite["dashboard_url"].endswith(f"&page={PAGE_TWO}")


async def test_unrelated_answer_gets_no_citation_from_the_snippet(seeded, db, monkeypatch):
    did = await _blood_report(db)
    _fake(monkeypatch, _seq(SEARCH, act("answer", text="Hemoglobín bol v norme.")))
    out = await ask(db, "Akú mám krvnú skupinu?")
    assert did not in {c["document_id"] for c in out["citations"]}
    assert out["done"]["result"] == "not_found" and out["done"]["uncited_replaced"]
    assert out["text"].startswith(prompts.NOT_FOUND["sk"])


def test_snippet_hit_needs_two_answer_words():
    words = {"krvna", "skupinu"}
    assert core._snippet_hit("… Krvná skupina: A Rh+ …", words)
    assert not core._snippet_hit("… Krvná skupina: A Rh+ …", {"krvna"})
    assert not core._snippet_hit(None, words)

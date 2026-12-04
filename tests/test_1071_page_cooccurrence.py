"""The blood-group page wins over pages where the words are only scattered (#1071 q06).

Root cause of the remaining uncited q06 answers: the page-text search is an
AND over all pages and fields, so "krvn skupi" also matched newer lab sheets
that print "Krvný obraz" on one page and "skupina" on another; those ranked
first by date and the 5-row retry search could miss the report that prints
"Krvná skupina" at all. The snippet showed the first term found ("Krvný
obraz"), so even a matching document's snippet did not hold both words and
``_snippet_hit`` could not cite it. And the retry never ran after a search of
the model's own whose words missed every page ("krvnú skupinu").

Now: a page holding every term ranks the document higher, the snippet is the
window with the most terms, the page whose snippet holds the most terms is
the matched page, and the retry is skipped only when a search of the turn
already returned that page. Synthetic data only (invented text, dates 2027+).
"""

from __future__ import annotations

import json
from datetime import date

from oncofiles.chat import core
from oncofiles.models import DocumentCategory
from oncofiles.tools import documents
from tests import test_1061_page_text_citations as _p
from tests.helpers import make_doc
from tests.source_refs_compat_fixture import _Ctx
from tests.test_1020_chat_core import A, _fake, _seq, act, ask

seeded = _p.seeded  # fixture
_chat_state = _p._chat_state  # autouse fixture of the chat core tests

DISTRACTORS = 6
FILLER = "Výplň textu nálezu. " * 20
SIDECAR = "curated-sidecar"


async def _lab_sheets(db, n: int = DISTRACTORS) -> list[int]:
    """Newer lab sheets: "Krvný obraz" on page one, "skupina" on page two."""
    ids = []
    for i in range(n):
        doc = make_doc(
            file_id=f"chat_lab_dis_{i}",
            filename=f"2027052{i}_Vzor_UstavLipova_Labs_KrvnyObraz{i}.pdf",
            original_filename=f"labs{i}.pdf",
            document_date=date(2027, 5, 20 + i),
            institution="UstavLipova",
            category=DocumentCategory.LABS,
            description="Laboratórium",
            gdrive_id=f"gdchatlabdis{i}",
        )
        did = (await db.insert_document(doc, patient_id=A)).id
        await db.save_ocr_page(did, 1, "Krvný obraz: leukocyty v norme. " + FILLER, SIDECAR)
        await db.save_ocr_page(did, 2, FILLER + "Skupina vyšetrení: biochémia.", SIDECAR)
        ids.append(did)
    await db.db.commit()
    return ids


def test_snippet_is_the_window_with_the_most_terms():
    page = "Krvný obraz: v norme. " + "Výplň. " * 60 + "Krvná skupina: A Rh+. Koniec."
    count, snippet = documents.page_snippet(page, ["krvn", "skupi"])
    assert count == 2
    assert "Krvná skupina: A Rh+" in snippet and "obraz" not in snippet
    assert len(snippet) <= documents.SNIPPET_MAX_CHARS


async def test_matched_page_is_where_the_terms_stand_together(seeded, db):
    doc = make_doc(
        file_id="chat_bg_pages", filename="20270411_Vzor_UstavLipova_Report_Kontrola.pdf",
        original_filename="k.pdf", document_date=date(2027, 4, 11), institution="UstavLipova",
        category=DocumentCategory.REPORT, description="Kontrola", gdrive_id="gdchatbgpages",
    )  # fmt: skip
    did = (await db.insert_document(doc, patient_id=A)).id
    await db.save_ocr_page(did, 1, "Krvný obraz. " + FILLER + "Skupina liekov.", "curated-sidecar")
    await db.save_ocr_page(did, 2, "Krvná skupina: A Rh+.", "curated-sidecar")
    await db.db.commit()
    rows = json.loads(await documents.search_documents(_Ctx(db), text="krvn skupi"))
    (row,) = [r for r in rows["documents"] if r["id"] == did]
    assert row["matched_page"] == 2
    assert "Krvná skupina" in row["match_snippet"]


async def test_page_with_every_term_ranks_above_newer_scattered_hits(seeded, db):
    lab_ids = await _lab_sheets(db)
    did = await _p._blood_report(db)  # older than every lab sheet
    rows = json.loads(
        await documents.search_documents(_Ctx(db), text="krvn skupi", limit=core.TEXT_SEARCH_LIMIT)
    )["documents"]
    assert rows[0]["id"] == did
    assert set(lab_ids) & {r["id"] for r in rows}  # the AND filter itself is unchanged


async def test_retry_finds_the_report_behind_newer_lab_sheets(seeded, db, monkeypatch):
    await _lab_sheets(db)
    did = await _p._blood_report(db)
    _fake(
        monkeypatch,
        _seq(
            act("tool", name="fact_catalog", args={}),
            act("answer", text="Krvnú skupinu máte A Rh+."),
            act("answer", text="Podľa správy máte krvnú skupinu A Rh+."),
        ),
    )
    out = await ask(db, "Aká je moja krvná skupina?")
    assert out["done"]["result"] == "answered" and out["done"]["text_search_retry"] is True
    cite = next(c for c in out["citations"] if c["document_id"] == did)
    assert cite["page"] == _p.PAGE_TWO


async def test_retry_runs_after_a_model_search_that_missed_the_page(seeded, db, monkeypatch):
    did = await _p._blood_report(db)
    fake = _fake(
        monkeypatch,
        _seq(
            # a declined form: a substring of no page, so the search is empty
            act("tool", name="search_documents", args={"text": "krvnú skupinu"}),
            act("answer", text="Krvnú skupinu máte A Rh+."),
            act("answer", text="Podľa správy máte krvnú skupinu A Rh+."),
        ),
    )
    out = await ask(db, "Akú mám krvnú skupinu?")
    done = out["done"]
    assert done["result"] == "answered" and done["text_search_retry"] is True
    assert [t["tool"] for t in done["tool_trace"]] == ["search_documents", "search_documents"]
    assert any(c["document_id"] == did and c["page"] == _p.PAGE_TWO for c in out["citations"])
    assert len(fake.calls) == 3


async def test_unrelated_answer_after_the_retry_is_still_not_found(seeded, db, monkeypatch):
    await _p._blood_report(db)
    _fake(
        monkeypatch,
        _seq(
            act("tool", name="search_documents", args={"text": "blood group"}),
            act("answer", text="Krvnú skupinu máte A Rh+."),
            act("answer", text="Tlak bol v norme."),  # shares no word with the page
        ),
    )
    out = await ask(db, "Akú mám krvnú skupinu?")
    assert out["done"]["result"] == "not_found" and out["done"]["uncited_replaced"]


def test_already_hit_needs_the_same_text_or_a_snippet_with_every_term():
    from oncofiles.chat import tools as chat_tools

    def res(text, snippet):
        row = {"id": 7, "filename": "k.pdf", "document_date": "2027-04-10",
               "match_snippet": snippet}  # fmt: skip
        return chat_tools.ToolResult(
            "search_documents", {"text": text}, True, {"documents": [row]}, ""
        )

    assert core._search_already_hit([res("skupi krvn", None)], "krvn skupi")
    assert core._search_already_hit([res("skupina", "Krvná skupina: A Rh+")], "krvn skupi")
    assert not core._search_already_hit([res("krvn", "Krvný obraz v norme")], "krvn skupi")
    assert not core._search_already_hit([], "krvn skupi")


def test_terms_keep_the_question_letters():
    assert core.text_search_terms("Aké mám očkovanie?") == "očkov"
    assert core.text_search_terms("Aká je moja krvná skupina?") == "krvn skupi"


def test_snippet_scan_is_bounded_for_many_terms_and_a_long_page():
    terms = [f"term{i:02d}" for i in range(50)]
    page = " ".join(terms * 80) + " " + "Výplň. " * 2000 + " Krvná skupina: A Rh+."
    assert documents.snippet_terms(terms + ["TERM00", ""]) == terms[: documents.SNIPPET_MAX_TERMS]
    needles = documents.snippet_terms(terms)
    hits = documents.snippet_hits(page.casefold(), needles)
    assert len(hits) == documents.SNIPPET_MAX_HITS  # 10 terms x 80 hits, capped
    assert hits == sorted(hits)
    count, snippet = documents.page_snippet(page, terms)
    assert count == documents.SNIPPET_MAX_TERMS  # only the first ten terms count
    assert len(snippet) <= documents.SNIPPET_MAX_CHARS
    assert "term00" in snippet  # the earliest densest window is still found
    # the cap keeps the right answer: the two terms together beat scattered ones
    page2 = "krvn " + "x " * 400 + ("skupi " + "y " * 200) * 30 + "Krvná skupina: A Rh+."
    _c, snip2 = documents.page_snippet(page2, ["krvn", "skupi", *terms])
    assert "Krvná skupina: A Rh+" in snip2

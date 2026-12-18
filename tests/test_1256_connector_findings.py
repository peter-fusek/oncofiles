"""Connector test findings (#1256): list paging, diagnosis grouping, filename
descriptions. Synthetic data only (invented names, texts and dates 2027+).

N1: ``total`` of ``list_documents`` / ``search_documents`` is the number of
rows returned (kept for compatibility); ``total_matches``, ``has_more`` and
``next_offset`` tell a client to page.
N2: two prints of one diagnosis that differ only in case, punctuation,
spacing or an immediately repeated word are one ``patient_overview`` item
with both documents as ``sources``; a one-letter difference stays two.
N4: a curated row's filename description leaves out ``Unknown`` and a
collision suffix.
"""

from __future__ import annotations

import json
from datetime import date

from oncofiles.chat import core
from oncofiles.chat import tools as chat_tools
from oncofiles.curated import indexer
from oncofiles.curated.drive_ops import Item
from oncofiles.fact_labels import condition_norm
from oncofiles.models import Condition, DocumentCategory, SearchQuery
from oncofiles.tools import clinical_facts as cf
from oncofiles.tools import documents
from tests.helpers import PRIMARY_TEST_UUID, make_doc
from tests.source_refs_compat_fixture import _Ctx

PID = PRIMARY_TEST_UUID


async def _docs(db, n: int, *, institution: str = "UstavLipova") -> list[int]:
    ids = []
    for i in range(n):
        doc = make_doc(
            file_id=f"f1256_{institution}_{i}",
            filename=f"202703{i + 1:02d}_Vzor_{institution}_Labs_Kontrola{i}.pdf",
            original_filename=f"k{i}.pdf",
            document_date=date(2027, 3, i + 1),
            institution=institution,
            category=DocumentCategory.LABS,
            description=f"Kontrola{i}",
        )
        ids.append((await db.insert_document(doc, patient_id=PID)).id)
    await db.db.commit()
    return ids


# ── N1: paging fields ────────────────────────────────────────────────────


def test_page_info():
    first = documents.page_info(0, 7, 23)
    assert first == {"total_matches": 23, "has_more": True, "next_offset": 7}
    last = documents.page_info(21, 7, 23)
    assert last == {"total_matches": 23, "has_more": False, "next_offset": None}
    exact = documents.page_info(0, 23, 23)  # the page ends exactly at the last match
    assert exact["has_more"] is False
    assert documents.page_info(0, 0, 7)["has_more"] is False


async def test_list_documents_pages(db):
    await _docs(db, 7)
    ctx = _Ctx(db)
    first = json.loads(await documents.list_documents(ctx, limit=5))
    assert first["total"] == len(first["documents"]) == 5  # unchanged meaning
    assert first["total_matches"] == 7
    assert first["has_more"] is True and first["next_offset"] == 5
    second = json.loads(await documents.list_documents(ctx, limit=5, offset=5))
    assert second["total"] == 2 and second["total_matches"] == 7
    assert second["has_more"] is False and second["next_offset"] is None
    seen = {d["id"] for d in first["documents"]} | {d["id"] for d in second["documents"]}
    assert len(seen) == 7


async def test_search_documents_counts_with_the_same_filters(db):
    await _docs(db, 6, institution="UstavLipova")
    await _docs(db, 3, institution="NemocnicaBreza")
    ctx = _Ctx(db)
    res = json.loads(await documents.search_documents(ctx, institution="UstavLipova", limit=4))
    assert res["total"] == 4 and res["total_matches"] == 6
    assert res["has_more"] is True and res["next_offset"] == 4
    assert "paging_note" not in res

    text = json.loads(await documents.search_documents(ctx, text="Kontrola", limit=2))
    assert text["total"] == 2 and text["total_matches"] == 9

    dated = json.loads(
        await documents.search_documents(
            ctx, date_from="2027-03-02", date_to="2027-03-03", limit=50
        )
    )
    assert dated["total"] == dated["total_matches"] == 4  # two days, two institutions
    assert dated["has_more"] is False and dated["next_offset"] is None


async def test_count_search_documents_matches_the_search(db):
    await _docs(db, 5)
    doc_id = (await _docs(db, 1, institution="Trash"))[0]
    await db.delete_document(doc_id, patient_id=PID)  # soft-deleted: never counted
    for q in (
        SearchQuery(text="Kontrola", limit=200),
        SearchQuery(institution="UstavLipova", limit=200),
        SearchQuery(text="Kontrola Labs", date_from=date(2027, 3, 2), limit=200),
        SearchQuery(text="nothing-matches-this", limit=200),
    ):
        rows = await db.search_documents(q, patient_id=PID)
        assert await db.count_search_documents(q, patient_id=PID) == len(rows), q
    assert await db.count_search_documents(SearchQuery(limit=200), patient_id="other") == 0


def test_chat_ignores_the_paging_fields():
    empty = {"documents": [], "total": 0, "total_matches": 0, "has_more": False,
             "next_offset": None}  # fmt: skip
    assert core._has_data(empty) is False
    assert core._has_data({**empty, "total_matches": 3, "next_offset": 10}) is False

    docs = [{"id": i, "document_date": f"2027-01-{i:02d}"} for i in range(1, 16)]
    data = {"documents": docs, "total": 15, "total_matches": 40, "has_more": True,
            "next_offset": 15}  # fmt: skip
    result = chat_tools.ToolResult("search_documents", {}, True, data, json.dumps(data))
    trimmed, hidden = core.list_preview(result, rows=10)
    assert hidden == 5 and trimmed.data["total"] == 10
    assert not set(trimmed.data) & core._PAGING_KEYS


# ── N2: diagnosis grouping ───────────────────────────────────────────────


def test_condition_norm():
    assert condition_norm("susp., susp. Morbus Vzor") == condition_norm("susp. Morbus Vzor")
    assert condition_norm("SUSP.  morbus  VZOR") == condition_norm("susp. Morbus Vzor")
    assert condition_norm("Morbus Vzor (I)") == condition_norm("Morbus Vzor I")
    assert condition_norm("Morbus Vzor") != condition_norm("Morbus Vzar")  # misreading stays
    assert condition_norm("vzor vzor") == "vzor"
    assert condition_norm("vzor x vzor") == "vzor x vzor"  # only immediate repeats
    assert condition_norm(None) == ""


async def _condition(db, doc_id: int, text: str) -> None:
    await db.insert_condition(
        Condition(
            printed_text=text, source_document_id=doc_id, page_number=1,
            evidence=f"Dg: {text}", extracted_by="llm-clinical-v19/model", verification="machine",
        ),
        patient_id=PID,
    )  # fmt: skip


async def test_overview_groups_two_prints_of_one_diagnosis(db):
    a, b, c = await _docs(db, 3)
    await _condition(db, a, "susp., susp. Morbus Vzor")
    await _condition(db, b, "Susp. morbus vzor")
    await _condition(db, c, "susp. Morbus Vzar")  # one letter differs: its own item
    dm = json.loads(await cf.patient_overview(_Ctx(db)))["diagnoses_and_markers"]
    conds = [d for d in dm if d.get("kind") == "condition"]
    assert len(conds) == 2
    grouped = next(d for d in conds if len(d["sources"]) == 2)
    assert {s["document_id"] for s in grouped["sources"]} == {a, b}
    assert grouped["name"] == "susp., susp. Morbus Vzor"  # first print shown as printed
    other = next(d for d in conds if len(d["sources"]) == 1)
    assert other["sources"][0]["document_id"] == c
    assert len(await db.condition_rows(patient_id=PID)) == 3  # nothing merged in the DB


def test_timeline_key_uses_condition_norm_for_conditions_only():
    row = {"kind": "condition", "entity": "condition", "title": "susp., susp. Vzor",
           "value": None, "detail": None, "at": "2027-03-01"}  # fmt: skip
    twin = {**row, "title": "Susp. vzor"}
    assert cf._timeline_key(row) == cf._timeline_key(twin)
    visit = {**row, "kind": "encounter", "entity": "encounter"}
    assert cf._timeline_key(visit) != cf._timeline_key({**visit, "title": "Susp. vzor"})


# ── N4: filename description ─────────────────────────────────────────────


def _desc(name: str) -> str | None:
    item = Item(id="gd1256", name=name, mime="application/pdf", parent="p1256", size=1,
                modified="2031-07-23T08:15:00Z", md5="0")  # fmt: skip
    return indexer._record("labs", DocumentCategory.LABS, item).description


def test_filename_description():
    base = "20270301-Vzor-UstavLipova-Labs-Novak"
    assert _desc(f"{base}-Unknown-KrvnyObraz.pdf") == "KrvnyObraz"
    assert _desc(f"{base}-PoliklinikaBreza-KrvnyObraz.pdf") == "PoliklinikaBreza-KrvnyObraz"
    assert _desc(f"{base}-PoliklinikaBreza.pdf") == "PoliklinikaBreza"
    assert _desc(f"{base}-Unknown.pdf") is None
    assert _desc(f"{base}-Unknown-KrvnyObraz-02.pdf") == "KrvnyObraz"
    assert _desc(f"{base}-Unknown-02.pdf") is None  # a suffix is never the description
    assert _desc(f"{base}-PoliklinikaBreza-02.pdf") == "PoliklinikaBreza"
    assert _desc("20270301-Vzor-UstavLipova-Labs.pdf") is None


def test_index_version():
    assert indexer.INDEX_VERSION >= 35

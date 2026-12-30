"""#1674: short abbreviations match as words; administrative documents have a category."""

from __future__ import annotations

import pytest

from oncofiles.models import Document, DocumentCategory, SearchQuery
from oncofiles.search_match import has_word, whole_word
from oncofiles.tools.documents import page_snippet
from tests.helpers import PRIMARY_TEST_UUID

NOISE = "Pacientka eupnoe, PND negat., bez dyspnoe."
LEAVE = "Potvrdenie: PN vystavená elektronicky."


@pytest.mark.parametrize(
    ("term", "expected"),
    [("PN", True), ("pn", True), ("CT", True), ("CEA", True), ("lab", False), ("Lab", False),
     ("krvn", False), ("", False), (None, False), ("3,5", False), ("%", False)],
)  # fmt: skip
def test_which_terms_are_words(term, expected):
    assert whole_word(term) is expected


@pytest.mark.parametrize(
    ("text", "term"),
    [("PN od pondelka", "PN"), ("(pn)", "PN"), ("ePN", "PN"), ("PNka trvá", "PN"),
     ("20270304_KontrolaCT_x.pdf", "CT"), ("CTAbdomen", "CT"), ("HER2", "HER"),
     ("NovaPN2.pdf", "PN"), ("hodnota CEA: ", "CEA")],
)  # fmt: skip
def test_the_abbreviation_is_found_as_a_word(text, term):
    assert has_word(text, term) == 1


@pytest.mark.parametrize(
    ("text", "term"),
    [("PND negat.", "PN"), ("eupnoe", "PN"), ("DYSPNOE", "PN"), ("doctor", "CT"),
     ("125", "12"), ("PNEUMONIA", "PN"), (None, "PN"), (7, "PN")],
)  # fmt: skip
def test_letters_inside_another_word_are_no_hit(text, term):
    assert has_word(text, term) == 0


async def _doc(db, n: int, text: str, category=DocumentCategory.OTHER) -> int:
    doc = await db.insert_document(
        Document(
            file_id=f"file_{n}", filename=f"2027030{n}_Doc.pdf", original_filename=f"d{n}.pdf",
            mime_type="application/pdf", size_bytes=1, category=category,
        ),
        patient_id=PRIMARY_TEST_UUID,
    )  # fmt: skip
    await db.save_ocr_page(doc.id, 1, text, "curated-sidecar")
    return doc.id


async def _found(db, text: str) -> list[int]:
    q = SearchQuery(text=text)
    rows = [d.id for d in await db.search_documents(q, patient_id=PRIMARY_TEST_UUID)]
    assert await db.count_search_documents(q, patient_id=PRIMARY_TEST_UUID) == len(rows)
    return rows


async def test_the_search_finds_the_leave_and_not_the_noise(db):
    noise, leave = await _doc(db, 1, NOISE), await _doc(db, 2, LEAVE)
    assert await _found(db, "PN") == [leave]
    assert await _found(db, "pn elektronicky") == [leave]
    assert set(await _found(db, "ega")) == {noise}  # a lower-case fragment as before
    pages = await db.matching_pages(
        patient_id=PRIMARY_TEST_UUID, document_ids=[noise, leave], terms=["PN", "potvrdenie"]
    )
    assert list(pages) == [leave]


def test_the_snippet_shows_the_word_not_the_fragment():
    filler = "text " * 100
    hits, snippet = page_snippet(f"{NOISE} {filler} {LEAVE}", ["PN"])
    assert hits == 1 and "PN vystavená" in snippet
    assert page_snippet(NOISE, ["PN"]) is None
    assert page_snippet(NOISE, ["CEA", "pacientka"])[0] == 1


async def test_a_read_only_database_has_the_function_too(tmp_path):
    from oncofiles.database import Database

    path = tmp_path / "x.db"
    rw = Database(path)
    await rw.connect()
    await rw.db.execute("PRAGMA journal_mode=DELETE")
    await rw.db.execute("CREATE TABLE t (a TEXT)")
    await rw.db.commit()
    await rw.close()
    ro = Database(path)
    await ro.connect_read_only()
    try:
        async with ro.db.execute("SELECT has_word('PN od', 'PN')") as cur:
            assert (await cur.fetchone())[0] == 1
    finally:
        await ro.close()


async def test_admin_documents_have_their_own_category_and_labels(db):
    from oncofiles import source_refs
    from oncofiles.curated import indexer
    from oncofiles.gdrive_folders import (
        LEGACY_FOLDERS,
        bilingual_name,
        en_key_from_folder_name,
    )  # fmt: skip
    from oncofiles.tools.curated import _NO_ENCOUNTER

    assert indexer.category_for("Admin") is DocumentCategory.ADMIN
    assert bilingual_name("admin") == "admin — administratíva"  # the folder of both templates
    assert en_key_from_folder_name("admin — administratíva") == "admin"
    assert "admin" not in LEGACY_FOLDERS and "admin" in _NO_ENCOUNTER
    assert source_refs.document_label("admin") == {
        "sk": "Administratívny doklad", "en": "Administrative document",
    }  # fmt: skip
    doc = await _doc(db, 3, LEAVE, DocumentCategory.ADMIN)
    found = await db.search_documents(
        SearchQuery(category=DocumentCategory.ADMIN), patient_id=PRIMARY_TEST_UUID
    )
    assert [d.id for d in found] == [doc]

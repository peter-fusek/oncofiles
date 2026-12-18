"""``document_text``: the read text of one document, page by page (2026-12-02).

A connector client (a caregiver's dashboard artifact) could not check a new
curated document's content: ``document_detail`` returns facts only and
``view_document`` takes a Files API id. The new read-only user tool returns
the stored page text (the transcript the facts came from), patient-scoped,
with birth-number-like identifiers masked and raw genotype exports refused.
Existing tool answers are unchanged. Synthetic data only.
"""

from __future__ import annotations

import json

import pytest

from oncofiles.tool_surface import USER_TOOLS
from oncofiles.tools import clinical_facts as cf
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_clinical_facts import (  # noqa: F401 (fixtures)
    BOB_SLUG,
    BOB_UUID,
    _Ctx,
    lab_env,
    non_admin_bound_to_jana,
)


async def _doc_id(db, lab_env):  # noqa: F811
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    doc = await db.get_document_by_gdrive_id(lab_env[1], patient_id=PRIMARY_TEST_UUID)
    return doc.id


async def test_returns_every_page_with_identifiers_masked(db, lab_env):  # noqa: F811
    did = await _doc_id(db, lab_env)
    out = json.loads(await cf.document_text(_Ctx(db), document_id=did))
    assert out["document"]["id"] == did
    assert out["document"]["dashboard_url"].endswith(f"#doc={did}")
    assert out["page_count"] == len(out["pages"]) >= 1
    first = out["pages"][0]
    assert first["page"] == 1 and "Leukocyty" in first["text"]
    assert "0000000000" not in first["text"] and "[ID]" in first["text"]
    assert first["truncated"] is False and first["chars"] >= len(first["text"])


async def test_one_page_and_bad_page(db, lab_env):  # noqa: F811
    did = await _doc_id(db, lab_env)
    one = json.loads(await cf.document_text(_Ctx(db), document_id=did, page=1))
    assert [p["page"] for p in one["pages"]] == [1]
    none = json.loads(await cf.document_text(_Ctx(db), document_id=did, page=99))
    assert none["pages"] == []
    bad = json.loads(await cf.document_text(_Ctx(db), document_id=did, page=0))
    assert "error" in bad


async def test_long_pages_are_cut(db, lab_env, monkeypatch):  # noqa: F811
    did = await _doc_id(db, lab_env)
    monkeypatch.setattr(cf, "TEXT_PAGE_MAX_CHARS", 20)
    out = json.loads(await cf.document_text(_Ctx(db), document_id=did))
    assert len(out["pages"][0]["text"]) == 20 and out["pages"][0]["truncated"] is True


async def test_unknown_document_is_not_found(db):
    out = json.loads(await cf.document_text(_Ctx(db), document_id=987654))
    assert out == {"error": "not_found"}


async def test_another_patients_slug_is_denied(db, non_admin_bound_to_jana):  # noqa: F811
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) "
        "VALUES (?, ?, ?, ?)",
        (BOB_UUID, BOB_SLUG, "Bob Test", "bob@example.com"),
    )
    await db.db.commit()
    with pytest.raises(ValueError, match="access denied"):
        await cf.document_text(_Ctx(db), document_id=1, patient_slug=BOB_SLUG)


async def test_raw_genotype_export_is_never_returned(db, lab_env, monkeypatch):  # noqa: F811
    did = await _doc_id(db, lab_env)
    from oncofiles.curated import llm_input

    monkeypatch.setattr(llm_input, "extraction_exclusion", lambda d, p=(): "raw_genotype_excluded")
    out = json.loads(await cf.document_text(_Ctx(db), document_id=did))
    assert out["excluded"] == "raw_genotype_excluded" and out["pages"] == []


async def test_exclude_extract_in_stored_metadata_is_honoured(db, lab_env):  # noqa: F811
    did = await _doc_id(db, lab_env)
    row = await db.document_row(patient_id=PRIMARY_TEST_UUID, document_id=did)
    meta = row.get("structured_metadata")
    meta = json.loads(meta) if isinstance(meta, str) and meta else dict(meta or {})
    await db.update_structured_metadata(did, json.dumps({**meta, "exclude_extract": True}))
    out = json.loads(await cf.document_text(_Ctx(db), document_id=did))
    assert out["excluded"] == "raw_genotype_excluded" and out["pages"] == []


def test_registered_as_a_read_only_user_tool():
    assert "document_text" in USER_TOOLS
    assert cf.document_text in _registered()


def _registered():
    seen = []

    class _M:
        def tool(self, annotations=None):
            assert annotations == cf.READ_ONLY

            def deco(fn):
                seen.append(fn)
                return fn

            return deco

    cf.register(_M())
    return seen


# ── birth date, address and control markers (artifact feedback 2026-12-15) ──


@pytest.mark.parametrize(
    ("printed", "hidden", "kept"),
    [
        ("Pacientka Jana Testová, nar. 12.3.2027, poisťovňa 25", "12.3.2027", "poisťovňa 25"),
        ("Dátum narodenia: 2027-03-12", "2027-03-12", "Dátum narodenia"),
        ("DOB: 12/03/2027", "12/03/2027", "DOB"),
        ("born 3 June 2027", "3 June 2027", "born"),
        ("Bydlisko: Lipová 12, 811 01 Bratislava 1\nDiagnóza C18", "Lipová", "Diagnóza C18"),
        ("Trvalý pobyt Horná 7, Senec", "Horná 7", "Trvalý pobyt"),
        ("Kontakt: Hlavná 5, 040 01 Košice, tel.", "040 01", "tel."),
    ],
)
def test_birth_date_and_address_are_masked(printed, hidden, kept):
    out = cf._mask_identifiers(printed)
    assert hidden not in out and kept in out
    assert "[DOB]" in out or "[ADDRESS]" in out


@pytest.mark.parametrize(
    "printed",
    [
        "Hgb 120 g/l, PLT 245 10^9/l, CEA 4,3 ug/l",
        "Kontrola 12.3.2027 o 10:00, odber 2027-03-10",
        "Adresa pracoviska: Nemocničná 3",
        "CA 19-9 2037 kU/l",
    ],
)
def test_clinical_text_and_other_dates_stay(printed):
    assert cf._mask_identifiers(printed) == printed


def test_a_stored_reasoning_marker_and_its_empty_block_are_dropped_on_read():
    from oncofiles.curated.llm import REASONING_OFF_MARKER

    page = f"Správa\n[turned text]\n{REASONING_OFF_MARKER}\n[/turned text]\nZáver"
    out = cf._strip_control_markers(page)
    assert REASONING_OFF_MARKER not in out and "[turned text]" not in out
    assert out.startswith("Správa") and out.endswith("Záver")
    kept = "[turned text]\nPoznámka\n[/turned text]"
    assert cf._strip_control_markers(kept) == kept
    assert cf._strip_control_markers("Bez značky") == "Bez značky"


async def test_document_text_drops_the_marker_on_the_pages_that_hold_it(db, lab_env):  # noqa: F811
    # Production shape (2026-12-15): the marker once on each page with a turned
    # block (pages 2 and 4), nowhere else; the empty wrapper goes with it.
    from oncofiles.curated.llm import REASONING_OFF_MARKER

    did = await _doc_id(db, lab_env)
    block = f"[turned text]\n{REASONING_OFF_MARKER}\n[/turned text]"
    pages = range(2, 5)
    for n in pages:
        text = f"Strana {n}\n{block}\nKoniec" if n % 2 == 0 else f"Strana {n}"
        await db.save_ocr_page(did, n, text, "curated-sidecar")
    out = json.loads(await cf.document_text(_Ctx(db), document_id=did))
    by_page = {p["page"]: p["text"] for p in out["pages"]}
    for n in (2, 4):
        assert REASONING_OFF_MARKER not in by_page[n] and "[turned text]" not in by_page[n]
        assert by_page[n].startswith(f"Strana {n}") and by_page[n].endswith("Koniec")
    assert by_page[3] == "Strana 3"


# ── the patient's own known birth date, with or without a label (2026-12-17) ──

_BORN = __import__("datetime").date(2027, 3, 9)


@pytest.mark.parametrize(
    "printed",
    [
        "| Meno | Testová Jana | 09.03.2027 |",  # a table cell, no label
        "Testová Jana, 9. 3. 2027, poisťovňa 27",  # a header line, no label
        "Testová Jana 9.III.2027",  # Roman month
        "Pacient: Testová Jana  09/03/27",  # two-digit year
        "2027-03-09 Testová Jana",  # ISO
        "id 20270309",  # compact
        "Narodená\n09.03.2027",  # the label on the line above
    ],
)
def test_the_known_birth_date_is_masked_in_any_shape(printed):
    out = cf._mask_known_birth_dates(printed, {_BORN})
    assert "[DOB]" in out
    for shown in ("09.03.2027", "9. 3. 2027", "9.III.2027", "09/03/27", "2027-03-09", "20270309"):
        assert shown not in out


@pytest.mark.parametrize(
    "printed",
    ["Odber 10.03.2027 HGB 135", "Kontrola 9.3.2028", "CRP 9.3 mg/l", "Dávka 2027 mg"],
)
def test_other_dates_and_numbers_stay(printed):
    assert cf._mask_known_birth_dates(printed, {_BORN}) == printed


def test_without_a_known_birth_date_nothing_changes():
    assert cf._mask_known_birth_dates("09.03.2027", set()) == "09.03.2027"


async def test_document_text_masks_the_known_birth_date(db, lab_env, monkeypatch):  # noqa: F811
    did = await _doc_id(db, lab_env)
    await db.save_ocr_page(did, 2, "| Testová Jana | 09.03.2027 | VšZP |", "curated-sidecar")
    monkeypatch.setattr(tool, "_readme_births", {PRIMARY_TEST_UUID: {"20270309"}})
    out = json.loads(await cf.document_text(_Ctx(db), document_id=did, page=2))
    [page] = out["pages"]
    assert "09.03.2027" not in page["text"] and "[DOB]" in page["text"]

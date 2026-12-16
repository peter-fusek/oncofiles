"""#1258 phase 1: ``visit_brief``, what is new since the last visit (facts only).

Synthetic data only: invented values, invented dates (2027+, here 2031)."""

from __future__ import annotations

import json
from datetime import date

import pytest

from oncofiles import sharing, sk_connector, tool_surface
from oncofiles.persistent_oauth import (
    _verified_caller_email,
    _verified_caller_is_admin,
    _verified_patient_id,
)
from oncofiles.tools import visit_brief as vb
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_clinical_facts import _Ctx

A = PRIMARY_TEST_UUID
B = "00000000-0000-4000-8000-000000000002"
B_SLUG = "bob-test"
TODAY = date(2031, 6, 20)

DOC_OLD, DOC_NEW, DOC_CT, DOC_REVIEW, DOC_LATE = 501, 502, 503, 504, 505


async def _doc(db, did, pid, category, day, created, *, file_id=None, meta=None):
    await db.db.execute(
        "INSERT INTO documents (id, file_id, filename, original_filename, title, category, "
        "document_date, mime_type, size_bytes, patient_id, created_at, structured_metadata) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'application/pdf', 1, ?, ?, ?)",
        (did, file_id or f"t:{did}", f"d{did}.pdf", f"d{did}.pdf", None, category, day, pid,
         created, json.dumps(meta) if meta else None),
    )  # fmt: skip


async def _fact(db, pid, did, code, day, *, value=None, text=None, flag=None, meta=None,
                verification="machine", record_type="lab", lo=None, hi=None):  # fmt: skip
    await db.db.execute(
        "INSERT INTO clinical_records (patient_id, record_type, source_document_id, param, "
        "code, occurred_at, value_num, value_canonical, value_text, unit, verification, flag, "
        "ref_range_low, ref_range_high, page_number, evidence, metadata_json, source) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, 't')",
        (pid, record_type, did, code, code, day, value, value, text,
         "g/L" if value is not None else None, verification, flag, lo, hi,
         f"{code} {value if value is not None else text}", json.dumps(meta or {})),
    )  # fmt: skip


async def _encounter(db, pid, day, status, key, title="Kontrola u onkologa"):
    await db.db.execute(
        "INSERT INTO encounters (patient_id, start_at, kind, title, status, natural_key, "
        "verification) VALUES (?, ?, 'visit', ?, ?, ?, 'machine')",
        (pid, day, title, status, key),
    )


async def _seed(db):
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) "
        "VALUES (?, ?, ?, ?)",
        (B, B_SLUG, "Bob Test", "bob@example.com"),
    )
    await _doc(db, DOC_OLD, A, "labs", "2031-03-01", "2031-03-02T08:17:43Z")
    await _doc(db, DOC_NEW, A, "labs", "2031-06-10", "2031-06-11T08:17:43Z")
    await _doc(db, DOC_CT, A, "imaging", "2031-06-12", "2031-06-13T08:17:43Z")
    # an older report that only arrived after the visit
    await _doc(db, DOC_LATE, A, "discharge", "2031-02-01", "2031-06-01T08:17:43Z")
    review_meta = {"review_needed": True, "curated": {"review_reasons": ["no_date"]}}
    await _doc(db, DOC_REVIEW, A, "labs", "2031-01-23", "2031-01-27T09:41:17Z",
               file_id="gdrive:ReviewDriveId0001", meta=review_meta)  # fmt: skip
    # visits: an older one, the last past one, a planned one, and Bob's own
    await _encounter(db, A, "2031-01-10", "finished", "vb-a-1")
    await _encounter(db, A, "2031-05-20", "finished", "vb-a-2")
    await _encounter(db, A, "2031-07-15", "planned", "vb-a-3", "Kontrolne CT")
    await _encounter(db, B, "2031-06-18", "finished", "vb-b-1")
    # labs: HGB before and after the visit, CEA only after (unverified), WBC only before
    await _fact(db, A, DOC_OLD, "HGB", "2031-03-01", value=121.0, lo=120.0, hi=160.0)
    await _fact(db, A, DOC_NEW, "HGB", "2031-06-10", value=98.0, flag="L",
                meta={"flag_source": "generic"})  # fmt: skip
    await _fact(db, A, DOC_NEW, "CEA", "2031-06-10", value=7.4, flag="H", lo=0.0, hi=5.0,
                verification="unverified")  # fmt: skip
    await _fact(db, A, DOC_OLD, "WBC", "2031-03-01", value=6.1)
    await _fact(db, A, DOC_CT, "IMAGING_CONCLUSION", "2031-06-12", text="Bez zmeny.",
                record_type="imaging", meta={"examination": "CT hrudníka"})  # fmt: skip
    # Bob: a value after A's window start, never shown to A
    await _doc(db, 601, B, "labs", "2031-06-15", "2031-06-15T08:17:43Z")
    await _fact(db, B, 601, "HGB", "2031-06-15", value=140.0)
    await db.db.commit()


@pytest.fixture
async def seeded(db, monkeypatch):
    await _seed(db)
    monkeypatch.setattr(vb, "_today", lambda: TODAY)
    return db


async def _call(db, **kwargs) -> dict:
    return json.loads(await vb.visit_brief(_Ctx(db), **kwargs))


# ── registration ──


def test_registered_as_a_read_only_user_tool():
    assert "visit_brief" in tool_surface.USER_TOOLS
    assert tool_surface.USER_TOOL_TITLES["visit_brief"]
    assert sk_connector.USER_TOOL_TITLES_SK["visit_brief"]
    assert "visit_brief" in sharing.VIEWER_TOOLS
    assert vb.READ["readOnlyHint"] is True and vb.READ["destructiveHint"] is False


# ── since resolution ──


async def test_default_since_is_the_last_past_visit(seeded):
    out = await _call(seeded)
    assert out["since_source"] == "last_visit"
    assert out["since"] == "2031-05-20" and out["window_start"] == "2031-05-21"
    assert out["last_visit"]["at"].startswith("2031-05-20")
    assert out["last_visit"]["source_ref"]["date_kind"] == "event"


async def test_planned_and_today_visits_never_count_as_last(seeded):
    # a visit today is not "the last visit" (the brief is made before it)
    await _encounter(seeded, A, TODAY.isoformat(), "finished", "vb-a-today")
    await seeded.db.commit()
    out = await _call(seeded)
    assert out["since"] == "2031-05-20"


async def test_default_window_without_a_past_visit(db, monkeypatch):
    monkeypatch.setattr(vb, "_today", lambda: TODAY)
    await _encounter(db, A, "2031-08-01", "planned", "vb-only-planned")
    await db.db.commit()
    out = await _call(db)
    assert out["since_source"] == "default_window"
    assert out["since"] == out["window_start"] == "2031-03-22"  # 90 days back


async def test_explicit_since_and_an_invalid_one(seeded):
    out = await _call(seeded, since="2031-02-15")
    assert out["since_source"] == "argument" and out["window_start"] == "2031-02-15"
    hgb = next(c for c in out["lab_values"]["codes"] if c["code"] == "HGB")
    assert [v["value"] for v in hgb["values"]] == [98.0, 121.0]
    assert hgb["previous"] is None
    assert (await _call(seeded, since="next week")) == {
        "error": "invalid_since", "expected": "YYYY-MM-DD"
    }  # fmt: skip


# ── content ──


async def test_lab_values_stand_next_to_the_previous_value(seeded):
    labs = (await _call(seeded))["lab_values"]
    codes = {c["code"]: c for c in labs["codes"]}
    assert set(codes) == {"HGB", "CEA"}  # WBC was only measured before the visit
    hgb = codes["HGB"]
    [now] = hgb["values"]
    assert now["value"] == 98.0 and now["at"].startswith("2031-06-10")
    assert hgb["previous"]["value"] == 121.0 and hgb["previous"]["at"].startswith("2031-03-01")
    assert hgb["previous"]["source_ref"]["document_id"] == DOC_OLD
    assert now["source_ref"]["document_id"] == DOC_NEW and now["fact_id"]
    assert now["source_ref"]["fact_id"] == now["fact_id"]
    assert codes["CEA"]["previous"] is None


async def test_generic_flag_is_labelled_and_printed_flag_is_not(seeded):
    codes = {c["code"]: c for c in (await _call(seeded))["lab_values"]["codes"]}
    hgb = codes["HGB"]["values"][0]
    assert hgb["flag"] == "L" and hgb["flag_source"] == "generic"
    assert set(hgb["flag_note"]) == {"sk", "en"}
    cea = codes["CEA"]["values"][0]
    assert cea["flag"] == "H" and cea["flag_source"] == "printed" and "flag_note" not in cea


async def test_unverified_items_are_marked(seeded):
    out = await _call(seeded)
    cea = next(c for c in out["lab_values"]["codes"] if c["code"] == "CEA")["values"][0]
    assert cea["unverified"] is True and cea["verification"] == "unverified"
    hgb = next(c for c in out["lab_values"]["codes"] if c["code"] == "HGB")["values"][0]
    assert hgb["unverified"] is False
    assert out["unverified_items"] == 1


async def test_no_judgement_or_trend_words(seeded):
    out = await _call(seeded)
    text = json.dumps(out["lab_values"], ensure_ascii=False).lower()
    for word in ("improv", "worse", "better", "increase", "decrease", "trend", "rising",
                 "falling", "concern", "normal", "zlepš", "zhorš", "change"):  # fmt: skip
        assert word not in text, word


async def test_documents_imaging_planned_and_review(seeded):
    out = await _call(seeded)
    docs = out["new_documents"]
    by_cat = {g["category"]: g for g in docs["by_category"]}
    assert docs["count"] == 3 and docs["omitted"] == 0
    assert [d["document_id"] for d in by_cat["labs"]["documents"]] == [DOC_NEW]
    assert by_cat["imaging"]["label"]["en"] and by_cat["imaging"]["label"]["sk"]
    late = by_cat["discharge"]["documents"][0]
    assert late["new_by"] == "received" and late["date"] == "2031-02-01"
    assert by_cat["labs"]["documents"][0]["new_by"] == "document_date"
    assert all(d["source_ref"]["document_id"] for g in docs["by_category"]
               for d in g["documents"])  # fmt: skip

    [ct] = out["imaging_conclusions"]["items"]
    assert ct["conclusion"] == "Bez zmeny." and ct["examination"] == "CT hrudníka"
    assert ct["source_ref"]["document_id"] == DOC_CT and ct["unverified"] is False

    [plan] = out["planned"]["items"]
    assert plan["at"].startswith("2031-07-15") and plan["source_ref"]["date_kind"] == "planned"

    [review] = out["needs_review"]["items"]
    assert review["document_id"] == DOC_REVIEW and review["review_reasons"] == ["no_date"]
    assert out["my_questions"] == []


# ── isolation ──


async def test_another_patients_data_never_appears(seeded):
    out = await _call(seeded)
    text = json.dumps(out)
    assert "140.0" not in text and '"document_id": 601' not in text
    # Bob's visit (2031-06-18) is not A's last visit
    assert out["since"] == "2031-05-20"


async def test_admin_sees_the_named_patient_only(seeded):
    token = _verified_caller_is_admin.set(True)
    try:
        with pytest.raises(ValueError, match="patient_slug"):
            await _call(seeded)
        default = await _call(seeded, patient_slug=B_SLUG)
        out = await _call(seeded, patient_slug=B_SLUG, since="2031-06-01")
    finally:
        _verified_caller_is_admin.reset(token)
    # Bob's own last visit; his value (2031-06-15) lies before the day after it
    assert default["since"] == "2031-06-18" and default["lab_values"]["codes"] == []
    codes = {c["code"]: c for c in out["lab_values"]["codes"]}
    assert set(codes) == {"HGB"} and codes["HGB"]["previous"] is None
    assert codes["HGB"]["values"][0]["value"] == 140.0
    assert [d["document_id"] for g in out["new_documents"]["by_category"]
            for d in g["documents"]] == [601]  # fmt: skip
    assert out["needs_review"]["count"] == 0 and out["imaging_conclusions"]["count"] == 0
    assert out["planned"]["count"] == 0


async def test_non_admin_cannot_read_a_foreign_patient(seeded):
    tokens = (
        _verified_caller_is_admin.set(False),
        _verified_caller_email.set(""),
        _verified_patient_id.set(A),
    )
    try:
        with pytest.raises(ValueError, match="access denied"):
            await _call(seeded, patient_slug=B_SLUG)
    finally:
        _verified_caller_is_admin.reset(tokens[0])
        _verified_caller_email.reset(tokens[1])
        _verified_patient_id.reset(tokens[2])


# ── caps ──


async def test_sections_are_capped_with_omitted_counts(seeded, monkeypatch):
    monkeypatch.setattr(vb, "DOCS_MAX", 1)
    monkeypatch.setattr(vb, "LAB_CODES_MAX", 1)
    monkeypatch.setattr(vb, "LAB_VALUES_PER_CODE", 1)
    await _fact(seeded, A, DOC_NEW, "HGB", "2031-06-11", value=99.0)
    await seeded.db.commit()
    out = await _call(seeded)
    docs = out["new_documents"]
    assert docs["count"] == 3 and docs["omitted"] == 2
    assert sum(len(g["documents"]) for g in docs["by_category"]) == 1
    labs = out["lab_values"]
    assert labs["count"] == 2
    assert labs["omitted"] == len(labs["codes"])  # one shown, one left out
    [hgb] = labs["codes"]
    assert hgb["code"] == "HGB" and hgb["values_omitted"] == 1
    assert hgb["values"][0]["value"] == 99.0  # newest first


# ── anchor on one place, planned repeats (artifact feedback 2026-12-15) ──


async def _place_visit(db, day, key, *, org, dept=None, title="Kontrola"):
    org_id = await db.upsert_organization(org)
    dept_id = await db.upsert_department(org_id, dept) if dept else None
    await db.upsert_encounter(
        patient_id=A, natural_key=key, start_at=day, kind="visit", title=title,
        organization_id=org_id, department_id=dept_id, practitioner_id=None,
    )  # fmt: skip
    await db.db.commit()


async def test_institution_anchors_on_that_places_last_visit(seeded):
    await _place_visit(seeded, "2031-06-01", "vb-onc", org="Lucnica",
                       dept="KlinikaKlinickejOnkologie")  # fmt: skip
    await _place_visit(seeded, "2031-06-15", "vb-rehab", org="Lipova",
                       dept="Rehabilitacia", title="Rehabilitácia")  # fmt: skip
    default = await _call(seeded)
    assert default["since"] == "2031-06-15" and "institution_match" not in default
    out = await _call(seeded, institution="Klinika klinickej onkológie")
    assert out["since_source"] == "last_visit_institution"
    assert out["since"] == "2031-06-01" and out["window_start"] == "2031-06-02"
    assert out["institution_match"] == "matched"
    # the token, another case, the organisation
    for q in ("klinikaklinickejonkologie", "LUCNICA", "onkológia klinika"):
        assert (await _call(seeded, institution=q))["since"] == "2031-06-01", q


async def test_institution_without_a_match_keeps_the_default(seeded):
    out = await _call(seeded, institution="Kardiologia")
    assert out["since_source"] == "last_visit" and out["since"] == "2031-05-20"
    assert out["institution_match"] == "none"


async def test_since_wins_over_institution_and_a_long_value_is_refused(seeded):
    out = await _call(seeded, since="2031-04-01", institution="Lucnica")
    assert out["since_source"] == "argument"
    assert (await _call(seeded, institution="x" * 500))["error"] == "invalid_value"


async def test_planned_repeats_are_shown_once(seeded):
    for key in ("vb-dup-1", "vb-dup-2"):
        await _encounter(seeded, A, "2031-07-15", "planned", key, "Kontrolne CT")
    await _encounter(seeded, A, "2031-07-15", "planned", "vb-dup-3", "Kontrola u onkologa")
    await seeded.db.commit()
    out = await _call(seeded)
    titles = [i["title"] for i in out["planned"]["items"]]
    assert titles.count("Kontrolne CT") == 1 and titles.count("Kontrola u onkologa") == 1
    assert out["planned"]["duplicates_hidden"] == 2


def test_place_matching_is_folded_and_stem_based():
    row = {"dept_code": "KlinikaKlinickejOnkologie", "org_name": "Nemocnica Lučnica"}
    assert vb.place_matches("klinika klinickej onkologie", row)
    assert vb.place_matches("nemocnica lucnica", row)
    assert not vb.place_matches("rehabilitácia", row)
    assert not vb.place_matches("", row)

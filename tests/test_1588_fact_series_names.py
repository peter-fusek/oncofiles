"""#1588: fact_series accepts a plain name for a code and says what it did not
find; patient_overview key values carry a stable fact id and a SourceRef.

Synthetic data only: invented values, ids and titles, dates in 2027.
"""

from __future__ import annotations

import json

import pytest

from oncofiles.chat import tools as chat_tools
from oncofiles.tools import clinical_facts as cf
from tests import source_refs_compat_fixture as fx

OTHER = "00000000-0000-4000-8000-0000000000b0"
OTHER_SLUG = "bob-test-1588"
NEW_KEYS = {"resolved", "unknown_codes", "ambiguous", "no_values", "hint"}


async def _series(db, codes, **kw) -> dict:
    return json.loads(await cf.fact_series(fx._Ctx(db), codes=codes, **kw))


@pytest.fixture
async def seeded(db):
    await fx.seed(db)
    return db


async def test_name_resolves_to_its_code(seeded):
    by_code = await _series(seeded, ["HGB"])
    for name in ("hemoglobin", "Hemoglobin", "HB", "hb"):
        out = await _series(seeded, [name])
        assert out["resolved"] == {name: "HGB"}
        assert out["series"] == by_code["series"]
        assert "unknown_codes" not in out and "hint" not in out and "no_values" not in out


async def test_alias_with_diacritics_and_slovak_name(seeded):
    for name in ("Hemoglobín", "HEMOGLOBÍN", "  hemoglobín "):
        out = await _series(seeded, [name])
        assert out["resolved"] == {name: "HGB"}
        assert list(out["series"]) == ["HGB"]
    out = await _series(seeded, ["Trombocyty", "hemoglobin"])
    assert out["resolved"] == {"Trombocyty": "PLT", "hemoglobin": "HGB"}
    assert set(out["series"]) == {"HGB", "PLT"}


async def test_code_input_answers_exactly_as_before(seeded):
    out = await _series(seeded, ["HGB", "PLT"])
    assert not NEW_KEYS & set(out)
    assert set(out) == {"series", "duplicates_removed", "duplicates", "note"}
    lower = await _series(seeded, ["hgb", "plt"])  # case-insensitive, as before
    assert lower == out
    # a name and its code together are one series, read once
    both = await _series(seeded, ["HGB", "hemoglobin"])
    assert both["series"] == {"HGB": out["series"]["HGB"]}


async def test_unknown_name_is_listed_with_a_hint(seeded):
    out = await _series(seeded, ["shoe size"])
    assert out["series"] == {}
    assert out["unknown_codes"] == ["shoe size"]
    assert out["hint"] == cf.EMPTY_SERIES_HINT
    assert "resolved" not in out and "no_values" not in out and "ambiguous" not in out
    mixed = await _series(seeded, ["hemoglobin", "ZZZ_NOPE"])
    assert mixed["unknown_codes"] == ["ZZZ_NOPE"] and "hint" not in mixed
    assert list(mixed["series"]) == ["HGB"]


async def test_ambiguous_name_names_its_candidates(seeded):
    await seeded.db.execute(
        "INSERT INTO fact_codes (code, category, name_sk, name_en, unit_canonical, aliases, "
        "unit_conversions) VALUES ('ZZ_ONE', 'lab', 'Skusobna A', 'Twin marker', 'g/L', "
        "'[\"dvojicka\"]', '{}'), ('ZZ_TWO', 'lab', 'Skusobna B', 'Other twin', 'g/L', "
        "'[\"Dvojička\"]', '{}')"
    )
    await seeded.db.commit()
    out = await _series(seeded, ["dvojicka"])
    assert out["ambiguous"] == {"dvojicka": ["ZZ_ONE", "ZZ_TWO"]}
    assert out["unknown_codes"] == ["dvojicka"]
    assert out["series"] == {} and out["hint"] == cf.EMPTY_SERIES_HINT
    assert "resolved" not in out
    # each one's own name still resolves
    assert (await _series(seeded, ["Twin marker"]))["resolved"] == {"Twin marker": "ZZ_ONE"}


async def test_known_code_without_values_is_not_unknown(seeded):
    out = await _series(seeded, ["CEA"])
    assert out["no_values"] == ["CEA"] and "unknown_codes" not in out
    assert out["series"] == {} and out["hint"] == cf.EMPTY_SERIES_HINT
    by_name = await _series(seeded, ["kreatinin", "HGB"])
    assert by_name["resolved"] == {"kreatinin": "CREA"}
    assert by_name["no_values"] == ["kreatinin"] and "hint" not in by_name
    # a window that holds nothing: the code is known, the window is empty
    late = await _series(seeded, ["HGB"], date_from="2027-06-01")
    assert late["series"] == {} and late["no_values"] == ["HGB"]


async def test_empty_and_blank_requests(seeded):
    out = await _series(seeded, [])
    assert out["series"] == {} and out["hint"] == cf.EMPTY_SERIES_HINT
    assert (await _series(seeded, ["  "]))["series"] == {}


async def test_overview_key_values_carry_fact_id_and_source_ref(seeded):
    out = json.loads(await cf.patient_overview(fx._Ctx(seeded)))
    rows = {r["code"]: r for r in out["latest_key_values"]}
    assert set(rows) == {"HGB", "PLT"}
    hgb = rows["HGB"]
    assert hgb["fact_id"] == "cafecafe-0000-5000-8000-00000000000b"
    ref = hgb["source_ref"]
    assert ref["fact_id"] == hgb["fact_id"] and ref["document_id"] == hgb["source_document_id"]
    assert ref["page"] == hgb["page"] == 2 and ref["date"] == "2027-02-09"
    assert ref["dashboard_url"].endswith("#doc=61002&page=2")
    assert ref["drive_url"] is None  # a held file has no Drive link
    assert rows["PLT"]["source_ref"]["drive_url"]
    # the keys that were there keep their values
    assert hgb["value"] == 121.0 and hgb["verification"] == "machine" and hgb["flag"] == "L"


async def test_other_patients_values_never_resolve_in(seeded):
    await seeded.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) "
        "VALUES (?, ?, 'Bob Test', 'bob@example.com')",
        (OTHER, OTHER_SLUG),
    )
    await seeded.db.execute(
        "INSERT INTO clinical_records (patient_id, record_type, param, code, occurred_at, "
        "value_canonical, verification, evidence, fhir_id, metadata_json, source) "
        "VALUES (?, 'lab', 'CEA', 'CEA', '2027-03-03', 7.5, 'machine', 'CEA 7.5', "
        "'cafecafe-0000-5000-8000-0000000000b1', '{}', 't')",
        (OTHER,),
    )
    await seeded.db.commit()
    out = await _series(seeded, ["CEA", "karcinoembryonálny antigén"])
    assert out["series"] == {} and "CEA" in out["no_values"]
    overview = json.loads(await cf.patient_overview(fx._Ctx(seeded)))
    assert {r["code"] for r in overview["latest_key_values"]} == {"HGB", "PLT"}
    with pytest.raises(ValueError):  # a non-admin caller may not name the other patient
        await _series(seeded, ["CEA"], patient_slug=OTHER_SLUG)


async def test_chat_rendering_takes_the_new_keys(seeded):
    out = await _series(seeded, ["hemoglobin", "CEA", "shoe size"])
    text = chat_tools.render_series(out, {"codes": ["hemoglobin"]})
    assert "hemoglobin = HGB" in text and "shoe size" in text and "CEA" in text
    assert "118" in text and "121" in text  # the points are all there
    empty = chat_tools.render_series(await _series(seeded, ["shoe size"]), {})
    assert "(no values)" in empty and "No such code" in empty
    # a plain code request renders as before: no extra line
    plain = chat_tools.render_series(await _series(seeded, ["HGB"]), {})
    assert "Names read as codes" not in plain and "No such code" not in plain

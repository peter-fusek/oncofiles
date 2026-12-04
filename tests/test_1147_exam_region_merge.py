"""One examination, many region spellings (#1147, #1104 follow-up).

Regions of an examination identity are compared as normalised token sets at
read time (``curated.imaging_exam.region_set``): contrast agent, dose and
administration words dropped, abbreviations expanded, synonyms and
inflections mapped to one concept. Equal sets (same modality and date) are
one examination; a subset resolves to the ONE examination it can only mean;
two different regions on one day stay two. Stored keys never change.

Synthetic data only: invented examination names, dated 2031 and later.
"""

from __future__ import annotations

import json

import pytest

from oncofiles import imaging_exams
from oncofiles.curated import imaging_exam
from tests.helpers import PRIMARY_TEST_UUID

DAY = "2031-06-17"  # invented
OTHER_DAY = "2031-06-18"


def _ident(name: str, day: str = DAY, precision: str = "day") -> dict:
    ident = imaging_exam.identity(name, day, precision)
    assert ident is not None
    return ident


def _one_examination(*idents: dict) -> str:
    canon = imaging_exam.canonical_keys(idents)
    targets = {canon[i["key"]] for i in idents}
    assert len(targets) == 1, canon
    return targets.pop()


# ── the shapes of the issue ─────────────────────────────────────────────


def test_abbreviation_with_contrast_agent_and_volume_is_the_same_examination():
    plain = _ident("CT hrudníka, brucha a panvy")
    abbreviated = _ident("CT HBP Iomeron 90 ml i.v.")
    assert imaging_exam.region_set(plain["region"]) == {"chest", "abdomen", "pelvis"}
    assert imaging_exam.region_set(abbreviated["region"]) == {"chest", "abdomen", "pelvis"}
    # the plainest printed spelling names the examination
    assert _one_examination(plain, abbreviated) == plain["key"]


def test_an_inflected_region_is_the_same_examination():
    quote = _ident("CT hrudník, abdomenu, malej panvy")
    report = _ident("CT hrudník, abdomen, malej panvy")
    assert quote["key"] != report["key"]
    assert _one_examination(quote, report) == report["key"]


def test_a_quote_with_extra_contrast_words_is_the_same_examination():
    short = _ident("CT hrudníka, brucha a panvy")
    longer = _ident("CT hrudníka, brucha, panvy RV Iomeron 80 ml")
    _one_examination(short, longer)


def test_synonyms_map_to_one_region():
    assert imaging_exam.region_set("brucha") == imaging_exam.region_set("abdomenu")
    assert imaging_exam.region_set("hrudnika") == imaging_exam.region_set("thoraxu")
    assert imaging_exam.region_set("kontrastnou latkou ml") == frozenset()


def test_a_region_less_mention_resolves_to_the_merged_examination():
    spellings = [
        _ident("CT hrudníka, brucha a panvy"),
        _ident("CT HBP Iomeron 90 ml"),
        _ident("CT hrudník, abdomenu, malej panvy"),
        _ident("CT hrudníka, brucha, panvy RV Iomeron 80 ml"),
    ]
    bare = _ident("CT reštaging")
    month = _ident("CT", DAY[:7], "month")
    target = _one_examination(*spellings, bare, month)
    assert target in {i["key"] for i in spellings}


# ── what must stay apart ────────────────────────────────────────────────


def test_two_different_regions_on_one_day_stay_two():
    neck, belly = _ident("USG krku"), _ident("USG brucha")
    bare = _ident("USG")
    canon = imaging_exam.canonical_keys([neck, belly, bare])
    assert canon[neck["key"]] == neck["key"] and canon[belly["key"]] == belly["key"]
    assert canon[bare["key"]] == bare["key"]  # two candidates: never a pick


def test_a_subset_with_two_non_nested_candidates_is_never_picked():
    chest = _ident("CT hrudníka")
    chest_belly = _ident("CT hrudníka a brucha")
    chest_neck = _ident("CT hrudníka a krku")
    canon = imaging_exam.canonical_keys([chest, chest_belly, chest_neck])
    assert canon[chest["key"]] == chest["key"]
    assert canon[chest_belly["key"]] == chest_belly["key"]
    assert canon[chest_neck["key"]] == chest_neck["key"]


def test_a_subset_with_one_candidate_resolves_to_it():
    chest = _ident("CT hrudníka")
    full = _ident("CT HBP")
    assert imaging_exam.canonical_keys([chest, full])[chest["key"]] == full["key"]


def test_another_day_or_modality_never_merges():
    a = _ident("CT hrudníka, brucha a panvy")
    b = _ident("CT HBP", OTHER_DAY)
    c = _ident("MR hrudníka, brucha a panvy")
    canon = imaging_exam.canonical_keys([a, b, c])
    assert len({canon[a["key"]], canon[b["key"]], canon[c["key"]]}) == 3


def test_stored_keys_and_the_namespace_are_unchanged():
    ident = _ident("CT HBP Iomeron 90 ml")
    assert ident["key"] == f"CT|{DAY}|hbp iomeron ml"  # the key stays as written
    assert imaging_exam.EXAMINATION_NAMESPACE.hex[:4] == "5d0b"  # never changes


# ── read side: one examination in the ranking ───────────────────────────


def _fact(row_id: int, ident: dict, doc: int, category: str, context: str) -> dict:
    meta = {"examination_key": ident["key"], "context": context}
    return {
        "id": row_id, "code": "IMAGING_FINDING", "label_original": f"Site {row_id}",
        "value_text": f"finding {row_id}", "verification": "machine",
        "source_document_id": doc, "document_category": category, "document_date": DAY,
        "metadata_json": json.dumps(meta),
    }  # fmt: skip


def test_the_ranking_groups_all_spellings_into_one_examination():
    facts = [
        _fact(1, _ident("CT hrudníka, brucha a panvy"), 11, "imaging", "this_examination"),
        _fact(2, _ident("CT HBP Iomeron 90 ml"), 11, "imaging", "this_examination"),
        _fact(3, _ident("CT hrudník, abdomenu, malej panvy"), 12, "report",
              "quoted_examination"),
        _fact(4, _ident("CT reštaging"), 13, "report", "quoted_examination"),
        _fact(5, _ident("USG krku"), 14, "imaging", "this_examination"),
    ]  # fmt: skip
    ranking = imaging_exams.rank(PRIMARY_TEST_UUID, facts)
    assert len(ranking.examinations) == 2
    exam_of = {i: m[0].id for i, m in ranking.fact_member.items()}
    ct = {exam_of[i] for i in range(1, 5)}
    assert len(ct) == 1
    assert exam_of[5] not in ct


async def test_imaging_overview_breaks_down_rows_without_an_examination(db):
    """Counts only: by code and by extractor version (never the model name)."""
    from oncofiles.tools import clinical_facts as cf
    from tests.test_1104_imaging_examination import DOC_REPORT, _ctx, _store

    await _store(db, DOC_REPORT)
    overview = json.loads(await cf.imaging_overview(_ctx(db)))
    assert overview["rows_without_examination_breakdown"] == {"by_code": {}, "by_extractor": {}}
    await db.db.execute(
        "UPDATE clinical_records SET metadata_json = '{}' WHERE patient_id = ?",
        (PRIMARY_TEST_UUID,),
    )
    await db.db.commit()
    overview = json.loads(await cf.imaging_overview(_ctx(db)))
    breakdown = overview["rows_without_examination_breakdown"]
    total = overview["rows_without_examination"]
    assert total > 0
    assert sum(breakdown["by_code"].values()) == total
    assert sum(breakdown["by_extractor"].values()) == total
    assert all("/" not in k and "mock-model" not in k for k in breakdown["by_extractor"])


@pytest.mark.parametrize(
    "name",
    ["CT hrudníka", "CT HBP", "USG krku", "MR mozgu s kontrastom Gadovist 7 ml"],
)
def test_region_set_holds_no_contrast_or_dose_word(name):
    regions = imaging_exam.region_set(_ident(name)["region"])
    assert regions and not regions & {"gadov", "ml", "kontr", "iomer"}

"""Two results of one test under one period: "7,3 .. 6,1" = older .. newer.

A report prints a period and pairs of values without a day for either. The
model gives two items, the verifier orders them, and the rule parser keeps the
block's date for the results after such lines. Every value and date is invented.
"""

from __future__ import annotations

import json

import pytest

from oncofiles.cloud_guard import local_only
from oncofiles.curated import facts_rules, lab_store, llm_extract, verifier
from oncofiles.curated.facts_rules import Vocabulary
from tests.helpers import PRIMARY_TEST_UUID

PERIOD = "4.3.2031 - 25.3.2031"
CEA_PAIR = "CEA S 7,3 .. 6,1"
NA_PAIR = "NA v sére 141 .. 141"
PAGE = "\n".join(
    ["Vykonané vyšetrenia:", "laboratórne:", f"{PERIOD}:", "sérum OKB", CEA_PAIR + ";",
     "ALB S 41 ..", "42; " + NA_PAIR, "moč", "Dusitany negat; Leukocyty negat; Krv negat",
     "krv EDTA", "WBC 5,5; HGB 121; PLT 201"]
)  # fmt: skip


def item(label, value, evidence, **kw):
    return llm_extract._example(label, value, evidence, date=PERIOD, role="sample",
                                date_evidence=f"{PERIOD}:", **kw)  # fmt: skip


@pytest.fixture
async def vocab(db):
    return Vocabulary.from_rows(await db.fact_code_vocabulary())


def extract(vocab, items, page=PAGE):
    def chat(system, user, info=None, **kw):
        if info is not None:
            info["finish_reason"] = "stop"
        return json.dumps({"facts": items}, ensure_ascii=False)

    with local_only("test"):
        return llm_extract.extract_document(
            [(1, page)], vocab=vocab, report_date="2031-03-25", birth_dates={"2027-01-02"},
            document_category="report", chat=chat,
        )["facts"]  # fmt: skip


def brief(facts):
    return [(f["code"], f["value_num"], f["metadata"].get("pair_index"), f["verification"])
            for f in facts]  # fmt: skip


async def test_a_pair_gives_two_ordered_results_under_the_period(vocab):
    wrapped = "ALB S 41 ..\n42"
    facts = extract(vocab, [
        item("CEA S", "6,1", CEA_PAIR), item("ALB S", "41", wrapped),
        item("CEA S", "7,3", CEA_PAIR), item("ALB S", "42", wrapped),
    ])  # fmt: skip
    assert brief(facts) == [
        ("CEA", 7.3, 1, "machine"), ("CEA", 6.1, 2, "machine"),
        ("ALB", 41.0, 1, "machine"), ("ALB", 42.0, 2, "machine"),
    ]  # fmt: skip
    for f in facts:
        meta = f["metadata"]
        assert (meta["date_range_start"], meta["date_range_end"]) == ("2031-03-04", "2031-03-25")
        assert meta["date_precision"] == "range"
    assert facts[0]["evidence"] == facts[1]["evidence"] == CEA_PAIR


async def test_equal_numbers_are_two_results_and_a_lone_one_is_not_trusted(vocab):
    facts = extract(vocab, [item("NA v sére", "141", NA_PAIR), item("CEA S", "6,1", CEA_PAIR)])
    assert brief(facts) == [
        ("NA", 141.0, 1, "machine"),
        ("NA", 141.0, 2, "machine"),
        ("CEA", 6.1, None, "unverified"),
    ]  # fmt: skip
    assert facts[2]["metadata"]["unverified_reasons"] == ["pair_incomplete"]
    # the pair as one text is no number and stays unverified
    (whole,) = extract(vocab, [item("CEA S", "7,3 .. 6,1", CEA_PAIR)])
    assert whole["value_num"] is None and whole["verification"] == "unverified"


def test_what_a_pair_is():
    assert verifier.pair_values(CEA_PAIR) == (7.3, 6.1)
    one, leader = "CEA S 7,3", "CEA ........ 7,3"
    span = CEA_PAIR.replace("..", "-")
    two = f"{CEA_PAIR}; {NA_PAIR}"
    for other in (one, leader, span, two, None):
        assert verifier.pair_values(other) is None


async def test_both_values_are_stored_and_read_in_order(db, vocab):
    from tests.test_1353_exercise_extract import _doc

    await _doc(db, 9301, PRIMARY_TEST_UUID, PAGE, category="report")
    facts = extract(vocab, [item("CEA S", "7,3", CEA_PAIR), item("CEA S", "6,1", CEA_PAIR),
                            item("NA v sére", "141", NA_PAIR)])  # fmt: skip
    ids = []
    for _ in range(2):  # a second extraction keeps the ids
        out = await lab_store.store_document(
            db, patient_id=PRIMARY_TEST_UUID, document_id=9301, facts=facts,
            birth_dates={"2027-01-02"},
        )  # fmt: skip
        assert out["stored"]["added"] == len(facts)
        async with db.db.execute(
            "SELECT code, value_num, fhir_id, metadata_json FROM clinical_records "
            "WHERE source_document_id = 9301 AND deleted_at IS NULL ORDER BY code, id"
        ) as c:
            rows = [dict(r) for r in await c.fetchall()]
        assert [(r["code"], r["value_num"]) for r in rows] == [
            ("CEA", 7.3), ("CEA", 6.1), ("NA", 141.0), ("NA", 141.0),
        ]  # fmt: skip
        assert len({r["fhir_id"] for r in rows}) == len(rows)
        ids.append([r["fhir_id"] for r in rows])
    assert ids[0] == ids[1]

    from oncofiles.tools import clinical_facts
    from tests.test_1353_exercise_extract import _Ctx

    out = json.loads(await clinical_facts.fact_series(_Ctx(db), ["CEA"]))
    points = out["series"]["CEA"]["values"]
    assert [(p["value"], p["pair_index"]) for p in points] == [(7.3, 1), (6.1, 2)]
    assert out["series"]["CEA"]["stats"]["last"]["value"] == 6.1
    assert out["series"]["CEA"]["latest_any"]["value"] == 6.1
    out = json.loads(await clinical_facts.fact_series(_Ctx(db), ["NA"]))
    points = out["series"]["NA"]["values"]
    assert [(p["value"], p["pair_index"]) for p in points] == [(141.0, 1), (141.0, 2)]
    for rows in (await db.latest_any_rows(patient_id=PRIMARY_TEST_UUID),
                 await db.latest_fact_rows(patient_id=PRIMARY_TEST_UUID)):  # fmt: skip
        assert [(r["code"], r["value_num"]) for r in rows] == [("NA", 141.0), ("CEA", 6.1)]


async def test_an_older_value_stays_when_its_newer_one_is_not_there(db, vocab):
    from tests.test_1353_exercise_extract import _doc

    await _doc(db, 9302, PRIMARY_TEST_UUID, PAGE, category="report")
    facts = extract(vocab, [item("CEA S", "7,3", CEA_PAIR), item("CEA S", "6,1", CEA_PAIR),
                            item("NA v sére", "141", NA_PAIR)])  # fmt: skip
    await lab_store.store_document(
        db, patient_id=PRIMARY_TEST_UUID, document_id=9302, facts=facts,
        birth_dates={"2027-01-02"},
    )  # fmt: skip

    async def newest(reader):
        rows = await reader(patient_id=PRIMARY_TEST_UUID)
        return {r["code"]: r["value_num"] for r in rows}, len(rows)

    async def change(sql):
        await db.db.execute(
            f"UPDATE clinical_records SET {sql} WHERE source_document_id = 9302 "
            "AND code = 'CEA' AND value_num = 6.1"
        )
        await db.db.commit()

    # equal numbers are one newest value, not none and not two
    for reader in (db.latest_fact_rows, db.latest_any_rows):
        assert await newest(reader) == ({"CEA": 6.1, "NA": 141.0}, 2)
    await change("verification = 'unverified'")
    assert await newest(db.latest_fact_rows) == ({"CEA": 7.3, "NA": 141.0}, 2)
    assert await newest(db.latest_any_rows) == ({"CEA": 6.1, "NA": 141.0}, 2)
    await change("deleted_at = '2031-03-26'")
    for reader in (db.latest_fact_rows, db.latest_any_rows):
        assert await newest(reader) == ({"CEA": 7.3, "NA": 141.0}, 2)


async def test_a_pair_line_keeps_the_block_date(vocab):
    facts, _ = facts_rules.extract_lab_facts([PAGE], vocab, report_date="2031-03-25", inline=True)
    got = {f["code"]: (f["verification"], f["metadata"].get("date_range_start")) for f in facts}
    assert got == dict.fromkeys(("HGB", "PLT"), ("machine", "2031-03-04"))
    # the parser never reads the pair itself, and prose still ends the block
    prose = PAGE.replace("moč", "Užíva Liek X 5 mg .. 10 mg denne, kontrola 3x.")
    facts, _ = facts_rules.extract_lab_facts([prose], vocab, report_date="2031-03-25", inline=True)
    assert {f["metadata"]["unverified_reasons"][0] for f in facts} == {"date_unknown"}


async def test_a_word_result_is_never_a_measured_quantity(vocab):
    urine = "Dusitany negat; Leukocyty negat; Krv negat"
    page = f"Odber: 4.3.2031\n{urine}\nU-Leukocyty negat"
    leu = llm_extract._example("Leukocyty", "negat", "Leukocyty negat", date="4.3.2031",
                               role="sample", date_evidence="Odber: 4.3.2031")  # fmt: skip
    strip = {**leu, "label_as_printed": "U-Leukocyty", "evidence": "U-Leukocyty negat"}
    blood, urine_fact = extract(vocab, [leu, strip], page)
    assert blood["code"] is None and "qualitative_value" in blood["metadata"]["unverified_reasons"]
    assert (urine_fact["code"], urine_fact["verification"]) == ("U_LEU", "machine")

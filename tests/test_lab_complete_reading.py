"""A dense lab page is read completely, and a re-run loses nothing (v18).

The local model sometimes leaves out printed results it can see. It is asked
once more for exactly those, and a write keeps a machine row the new run did
not read again. Every value and date is invented.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from oncofiles.cloud_guard import local_only
from oncofiles.curated import lab_store, llm_extract
from oncofiles.curated import llm_extract_call as xcall
from oncofiles.curated.facts_rules import Vocabulary
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_1353_exercise_extract import _doc

DAY = "4.3.2031"
CODES = ["ALB", "CEA", "CRP", "K", "MCV", "NA", "PLT", "HGB", "HCT", "RBC", "WBC", "MCH", "MCHC"]
DOB = {"2027-01-02"}
SOURCE = lab_store.SourceState(frozenset(DOB), None, None, "report", {})


def segment(code, n):
    return f"{code} {n},5"


def dense_page(codes=CODES):
    """More result segments than one call takes; the later ones are unknown labels."""
    known = [segment(c, i + 1) for i, c in enumerate(codes)]
    filler = [f"Faktor Q{chr(97 + i)} {i + 1},5" for i in range(len(codes))]
    return f"Odber: {DAY}\n" + "; ".join(known + filler)


def item(seg):
    label, value = seg.rsplit(" ", 1)
    return llm_extract._example(label, value, seg, date=DAY, role="sample",
                                date_evidence=f"Odber: {DAY}")  # fmt: skip


@pytest.fixture
async def vocab(db):
    return Vocabulary.from_rows(await db.fact_code_vocabulary())


def model(left_out, *, second=True):
    """Reads every segment of its Text except ``left_out`` codes, which it
    returns only when asked for them alone."""
    seen = []

    def chat(system, user, info=None, **kw):
        assert system == llm_extract.SYSTEM_PROMPT
        info["finish_reason"] = "stop"
        seen.append(user)
        first = ", part " in user.split("\n")[0]
        if not first and second == "broken":
            return "sorry"
        body = user.rpartition("Text:\n")[2]
        segs = [s.strip() for line in body.split("\n") for s in line.split(";")]
        segs = [s for s in segs if s[:1].isalpha() and s[-1:].isdigit() and ":" not in s]
        facts = [item(s) for s in segs if not first or s.split(" ")[0] not in left_out]
        return json.dumps({"facts": facts if first or second else []}, ensure_ascii=False)

    return chat, seen


def read(vocab, page, chat, **kw):
    with local_only("test"):
        return llm_extract.extract_document([(1, page)], vocab=vocab, birth_dates=DOB,
                                            chat=chat, **kw)  # fmt: skip


def codes_of(out):
    return sorted(f["code"] for f in out["facts"] if f["code"])


async def test_left_out_results_are_asked_for_once_more(vocab):
    page = dense_page()
    chat, seen = model({"ALB", "WBC"})
    out = read(vocab, page, chat)
    assert codes_of(out) == sorted(CODES)
    look = out["page_diagnostics"]["1"]["second_look"]
    assert look["segments"] == look["items"] == 2
    assert look["calls"] == 1 and not look["failed"]
    asked = seen[-1]
    assert f"Context:\nOdber: {DAY}\nText:" in asked
    assert "ALB" in asked and "WBC" in asked and "PLT" not in asked
    dated = {f["occurred_at"][:10] for f in out["facts"] if f["code"]}
    assert dated == {"2031-03-04"}


@pytest.mark.parametrize("second", [False, "broken"])
async def test_a_fruitless_second_look_changes_nothing(vocab, second):
    chat, _ = model({"ALB"}, second=second)
    out = read(vocab, dense_page(), chat)
    assert codes_of(out) == sorted(set(CODES) - {"ALB"})
    assert out["pages_not_assessed"] == []
    assert out["page_diagnostics"]["1"]["second_look"]["items"] == 0


async def test_no_second_call_when_all_is_read_or_the_page_is_short(vocab):
    chat, seen = model(set())
    out = read(vocab, dense_page(), chat)
    assert "second_look" not in out["page_diagnostics"]["1"]
    assert all(", part " in u.split("\n")[0] for u in seen)
    calls = []

    def empty(system, user, info=None, **kw):
        info["finish_reason"] = "stop"
        calls.append(user)
        return json.dumps({"facts": []})

    read(vocab, f"Odber: {DAY}\nALB 41", empty)
    assert len(calls) == 1


def test_unread_results_knows_wrapped_pairs_and_headings():
    vocab = Vocabulary.from_rows(
        [{"code": c, "category": "lab", "unit_canonical": "x", "aliases": [a]}
         for c, a in (("AA", "Test A"), ("BB", "Test B"), ("CC", "Test C"))]
    )  # fmt: skip
    text = "krv\nTest A 4,1 ..\n4,2; Test B\n5,1; dávka 5 mg; negat\nmoč\nTest C 6,1"
    found = [s for _, s in llm_extract.unread_results(text, [], vocab)]
    assert found == ["Test A 4,1 ..\n4,2", "Test B\n5,1", "Test C 6,1"]
    quotes = [{"evidence": "Test A 4,1 .. 4,2"}, {"evidence": "Test C 6,1"}]
    assert [s for _, s in llm_extract.unread_results(text, quotes, vocab)] == ["Test B\n5,1"]


def test_a_wrapped_result_is_never_cut_between_two_parts():
    text = "Test A 4,1; Test B 5,1\n.. 5,2; Test C 6,1\n7.3.2031\nTest D 8,1"
    parts = [c.text for c in xcall.split_by_density(text, per_chunk=2)]
    assert parts == ["Test A 4,1; Test B 5,1\n.. 5,2;", "Test C 6,1\n7.3.2031\nTest D 8,1"]
    one = [c.text for c in xcall.split_by_density(text, per_chunk=3)]
    assert one[1].startswith("7.3.2031")  # a date line goes with what follows


async def test_a_rerun_keeps_a_machine_row_it_did_not_read(db, vocab):
    page = f"Odber: {DAY}\nCEA 6,5; ALB 41,5; Leukocyty negat; K 4,5"
    await _doc(db, 9401, PRIMARY_TEST_UUID, page, category="report")

    source = replace(SOURCE, pages={1: page})

    async def store(*segs):
        def chat(system, user, info=None, **kw):
            info["finish_reason"] = "stop"
            return json.dumps({"facts": [item(s) for s in segs]}, ensure_ascii=False)

        facts = read(vocab, page, chat, document_category="report")["facts"]
        plan = await lab_store.plan_document(
            db, patient_id=PRIMARY_TEST_UUID, document_id=9401, facts=facts, source=source
        )
        res = await lab_store.store_document(
            db,
            patient_id=PRIMARY_TEST_UUID,
            document_id=9401,
            facts=facts,
            birth_dates=DOB,
            source=source,
        )
        return plan["rerun"], res["stored"]

    async def rows():
        async with db.db.execute(
            "SELECT code, value_num, value_text, fhir_id FROM clinical_records WHERE "
            "source_document_id = 9401 AND deleted_at IS NULL ORDER BY code"
        ) as c:
            return {r["code"]: dict(r) for r in await c.fetchall()}

    rerun, _ = await store("CEA 6,5", "ALB 41,5", "K 4,5")
    assert rerun == {}
    # rows an earlier version stored: a urine word under a blood code, and a
    # value that is not in its quote
    await db.db.execute(
        "UPDATE clinical_records SET code = 'WBC', param = 'Leukocyty', value_num = NULL, "
        "value_text = 'negat', evidence = 'Leukocyty negat' WHERE code = 'K' "
        "AND source_document_id = 9401"
    )
    await db.db.commit()
    before = await rows()
    rerun, stored = await store("CEA 6,5")
    assert rerun == {
        "kept_missing_in_rerun": {"ALB": 1}, "dropped_missing_in_rerun": {"WBC": 1},
    }  # fmt: skip
    after = await rows()
    assert sorted(after) == ["ALB", "CEA"] and after["ALB"] == before["ALB"]
    assert stored["added"] == stored["kept_missing_in_rerun"] == 1
    assert stored["removed"] == 2  # CEA replaced, the urine word gone
    # read again later: one row, the same id
    await store("CEA 6,5", "ALB 41,5")
    assert (await rows())["ALB"]["fhir_id"] == before["ALB"]["fhir_id"]


@pytest.mark.parametrize(
    ("change", "stays"),
    [
        ({}, True),
        ({"source_reason": "handwritten"}, False),
        ({"source_reason": "handwritten", "source_reason_pages": [2]}, True),
        ({"birth_dates": frozenset({"2031-03-04"})}, False),
        ({"birth_dates": frozenset()}, False),
        ({"pages": {}}, False),
        ({"pages": {1: "Odber: 5.3.2031\nCEA 6,5; ALB 41,5"}}, False),
        (None, False),
    ],
)
async def test_an_old_row_stays_only_with_what_is_known_today(db, vocab, change, stays):
    page = f"Odber: {DAY}\nCEA 6,5; ALB 41,5"
    await _doc(db, 9402, PRIMARY_TEST_UUID, page, category="report")

    def one(system, user, info=None, **kw):
        info["finish_reason"] = "stop"
        return json.dumps({"facts": [item("ALB 41,5")]}, ensure_ascii=False)

    facts = read(vocab, page, one, document_category="report")["facts"]
    where = {"patient_id": PRIMARY_TEST_UUID, "document_id": 9402}
    await lab_store.store_document(db, **where, facts=facts, birth_dates=DOB, source=SOURCE)
    source = None if change is None else replace(SOURCE, **{"pages": {1: page}, **change})
    plan = await lab_store.plan_document(db, **where, facts=[], source=source)
    assert bool(plan["keep"]) is stays


async def test_the_report_names_rows_replaced_by_another_value(db):
    """A row read again with another value goes; its code is in the report."""

    def fact(code, num, text=None):
        return {"code": code, "param": code, "category": "tumor_marker", "value_num": num,
                "value_text": text, "occurred_at": "2031-05-03", "page_number": 1,
                "evidence": f"{code} {text or num}", "verification": "machine",
                "metadata": {}}  # fmt: skip

    await db.db.execute(
        "INSERT INTO documents (id, file_id, filename, original_filename, patient_id) "
        "VALUES (9402, 'f9402', 'a.pdf', 'a.pdf', ?)",
        (PRIMARY_TEST_UUID,),
    )
    await db.db.commit()
    source = replace(SOURCE, pages={1: "3.5.2031"})
    ids = {"patient_id": PRIMARY_TEST_UUID, "document_id": 9402}
    await lab_store.store_document(
        db, **ids, facts=[fact("CEA", None, "negat"), fact("ALB", 41.5)], birth_dates=DOB
    )
    new = [fact("CEA", 6.5), fact("ALB", 41.5)]
    plan = await lab_store.plan_document(db, **ids, facts=new, source=source)
    assert plan["rerun"] == {"replaced_by_other_value": {"CEA": 1}}
    assert "negat" not in str(plan["rerun"])

"""Events read from documents wait for a person (#1674, migration 156).

Every document, name and date is invented (2027 and later); the model is mocked."""

from __future__ import annotations

import asyncio
import json
from datetime import date

import pytest

from oncofiles import admin_events as ae
from oncofiles import admin_suggestions as sg
from oncofiles import confirmation_card as card
from oncofiles import data_rights, demo_dashboard, tool_surface
from oncofiles.curated import llm_extract_admin as lx
from oncofiles.persistent_oauth import _verified_caller_is_admin
from oncofiles.tools import admin_extract as tool
from oncofiles.tools import curated as cur
from tests.helpers import PRIMARY_TEST_UUID as A
from tests.test_1353_exercise_extract import _doc
from tests.test_1674_admin_extract import EXTENDED, FIT, LEAVE, OTHER_UUID, env  # noqa: F401

MODEL = "llm-admin-v0/mock-model"
TODAY = date(2031, 5, 1)
FIT_DAY = "2031-05-21"


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("HOLDING_STORE_SECRET", "synthetic-test-secret-0123456789")


@pytest.fixture
def copies(monkeypatch):
    made = []

    def make_copy(db, job):
        made.append(job)
        return "copy.db"

    monkeypatch.setattr("oncofiles.pre_store.make_copy", make_copy)
    return made


async def _extract(env, ids, **kw):  # noqa: F811
    out = json.loads(await tool.curated_admin_extract(env["ctx"], ids, env["slug"], **kw))
    if task := cur._reocr_jobs.get(A, {}).get("task"):
        await task
    return out, cur._reocr_jobs.get(A)


async def _decide(db, sid, action, corrections=None, version=None, pid=A):
    prepared = await card.prepare(db, pid, statement_id=sid, action=action,
                                  corrections=corrections, expected_version=version)  # fmt: skip
    return await card.apply(db, pid, prepared, agent="dashboard:synthetic")


async def _count(db, table):
    async with db.db.execute(f"SELECT COUNT(*) FROM {table}") as cur_:
        return (await cur_.fetchone())[0]


async def test_a_real_run_stores_suggestions_and_never_an_event(env, copies):  # noqa: F811
    db = env["db"]
    out, job = await _extract(env, [9101, 9102])
    assert out["kind"] == "admin_preview" and not copies  # a dry run is the default
    assert await _count(db, "admin_event_suggestions") == 0

    out, job = await _extract(env, [9101, 9102, 9103], dry_run=False)
    assert out["kind"] == "admin_extract" and job["state"] == "done" and copies == ["admin"]
    assert job["report"]["totals"]["suggestions"] == {"suggested": 2}
    assert await _count(db, "admin_events") == 0
    assert await ae.current(db, A, TODAY) == []  # the record says nothing new
    async with db.db.execute("SELECT * FROM admin_event_suggestions") as c:
        stored = [dict(r) for r in await c.fetchall()]
    # the printed words sit in text_enc only, sealed: every readable column is
    # free of them. The sealed bytes are random, so a short word like "PN" can
    # appear there by chance (about one run in four hundred): they are checked
    # as bytes for the long passages, and by opening them.
    for r in stored:
        assert [k for k, v in r.items() if isinstance(v, bytes)] == ["text_enc"]
        readable = {k: str(v) for k, v in r.items() if k != "text_enc"}
        assert not [k for k, v in readable.items() if "neschopnosť" in v or "PN" in v]
        evidence = ae.open_text(r, A)["evidence"]
        assert len(evidence) > 10
        assert evidence.encode() not in r["text_enc"] and not [
            k for k, v in readable.items() if evidence in v
        ]
        assert "neschopnosť".encode() not in r["text_enc"] and b"evidence" not in r["text_enc"]
    async with db.db.execute(
        "SELECT input_summary, output_summary FROM activity_log "
        "WHERE tool_name = 'curated_admin_extract'"
    ) as c:
        ((given, result),) = await c.fetchall()
    assert json.loads(given)["document_ids"] == [9101, 9102]
    assert json.loads(result)["suggestions"] == {"suggested": 2} and "2031" not in result

    _, job = await _extract(env, [9101], dry_run=False)  # the same document again
    assert job["report"]["totals"]["suggestions"] == {"known": 1}


async def test_two_copies_of_one_paper_are_one_suggestion(env, copies):  # noqa: F811
    db = env["db"]
    await _doc(db, 9104, A, FIT, category="admin")
    await _doc(db, 9105, A, FIT, category="admin")
    _, job = await _extract(env, [9104, 9105], dry_run=False)
    assert job["report"]["totals"]["suggestions"] == {"source_added": 1, "suggested": 1}
    (item,) = (await card.pending(db, A))["items"]
    assert [s["document_id"] for s in item["document"]["sources"]] == [9104, 9105]
    assert item["document"]["evidence"] == "Schopná práce od: 21.05.2031"
    assert item["admin"]["issued_by"] is None and item["document"]["changes_record"] is None


async def test_the_person_confirms_corrects_or_dismisses(env, copies):  # noqa: F811
    db = env["db"]
    await _doc(db, 9104, A, FIT, category="admin")
    await _extract(env, [9101, 9102, 9104], dry_run=False)
    items = {i["admin"]["action"]: i for i in (await card.pending(db, A))["items"]}
    assert set(items) == {"started", "extended", "ended"}
    ids = {k: v["statement_id"] for k, v in items.items()}

    with pytest.raises(card.CardError) as err:
        await _decide(db, ids["started"], "confirm", pid=OTHER_UUID)
    assert err.value.code == "not_found"
    with pytest.raises(card.CardError) as err:
        await _decide(db, ids["started"], "confirm", version=7)
    assert err.value.code == "conflict"

    assert (await _decide(db, ids["started"], "confirm"))["result"] == "confirmed"
    (now,) = await ae.current(db, A, TODAY)
    assert (now["valid_from"], now["valid_until"]) == ("2031-04-05", "2031-04-19")
    assert now["verification"] == "verified" and now["source"] == "document"
    assert now["source_document_id"] == 9101
    assert "person" in now["verification_label"]["en"]

    out = await _decide(db, ids["extended"], "correct", {"valid_until": "2031-05-15"})
    assert out["result"] == "corrected"
    assert (await ae.current(db, A, TODAY))[0]["valid_until"] == "2031-05-15"
    row = await db.admin_event_by_uuid(patient_id=A, event_uuid=ids["extended"])
    assert json.loads(row["corrected_from_json"])["valid_until"] == "2031-05-14"

    assert (await _decide(db, ids["ended"], "dismiss"))["result"] == "dismissed"
    assert (await card.pending(db, A))["items"] == []
    for sid in ids.values():
        with pytest.raises(card.CardError) as err:
            await _decide(db, sid, "confirm")
        assert err.value.code == "already_decided"
    # read again: nothing decided comes back
    _, job = await _extract(env, [9101, 9102, 9104], dry_run=False)
    assert job["report"]["totals"]["suggestions"] == {"decided": 3}


async def test_a_decision_on_an_older_version_writes_nothing(env, copies):  # noqa: F811
    db = env["db"]
    await _extract(env, [9101], dry_run=False)
    (item,) = (await card.pending(db, A))["items"]
    seen = await card.prepare(db, A, statement_id=item["statement_id"], action="confirm",
                              corrections=None, expected_version=1)  # fmt: skip
    await _doc(db, 9104, A, LEAVE, category="admin")
    await _extract(env, [9104], dry_run=False)  # another copy arrives meanwhile
    with pytest.raises(card.CardError) as err:
        await card.apply(db, A, seen, agent="dashboard:synthetic")
    assert err.value.code == "conflict" and await _count(db, "admin_events") == 0


async def test_an_event_the_record_holds_is_not_suggested(env, copies):  # noqa: F811
    db = env["db"]
    await _extract(env, [9101], dry_run=False)
    (item,) = (await card.pending(db, A))["items"]
    await _decide(db, item["statement_id"], "confirm")
    less = {"kind": "sick_leave", "action": "started", "event_date": None,
            "valid_from": "2031-04-05", "valid_until": None, "evidence": "PN",
            "page_number": 1}  # fmt: skip
    out = await sg.suggest(db, patient_id=A, document_id=9102, items=[less], extracted_by=MODEL)
    assert out == {"in_record": 1}


async def test_a_contradiction_is_shown_before_the_decision(env, copies):  # noqa: F811
    db = env["db"]
    await _extract(env, [9102], dry_run=False)
    (item,) = (await card.pending(db, A))["items"]
    await _decide(db, item["statement_id"], "confirm")  # it holds until 14 May
    early = {"kind": "sick_leave", "action": "ended", "event_date": "2031-05-02",
             "valid_from": None, "valid_until": None, "evidence": "skončená",
             "page_number": 1}  # fmt: skip
    rows = await db.admin_event_rows(patient_id=A)
    change = sg.effect(rows, early, date(2031, 5, 4))
    assert change["before"][0]["valid_until"] == "2031-05-14"
    assert {p["state"] for p in change["after"]} == {"active", "ended"}
    # a start nobody knew only fills a gap
    start = {**early, "action": "started", "event_date": None, "valid_from": "2031-04-05"}
    assert sg.effect(rows, start, date(2031, 5, 4)) is None
    # another kind never touches this one
    assert sg.effect(rows, {**early, "kind": "insurance"}, date(2031, 5, 4)) is None


async def test_a_deleted_document_takes_its_suggestion_off_the_card(env, copies):  # noqa: F811
    db = env["db"]
    await _extract(env, [9101], dry_run=False)
    await db.delete_document(9101, patient_id=A)
    assert (await card.pending(db, A))["items"] == []
    async with db.db.execute("SELECT suggestion_uuid FROM admin_event_suggestions") as c:
        ((sid,),) = await c.fetchall()
    with pytest.raises(card.CardError) as err:
        await _decide(db, sid, "confirm")
    assert err.value.code == "not_found" and await _count(db, "admin_events") == 0


@pytest.mark.parametrize("what", ["dob", "key", "copy"])
async def test_a_run_that_may_not_write_is_refused(env, monkeypatch, what):  # noqa: F811
    from oncofiles import pre_store

    def broken(db, job):
        raise pre_store.PreStoreError("no space")

    monkeypatch.setattr(pre_store, "make_copy", broken if what == "copy" else lambda *a: "c.db")
    if what == "key":
        monkeypatch.delenv("HOLDING_STORE_SECRET")
    if what == "dob":

        async def none(db, pid):
            return set()

        monkeypatch.setattr(cur, "_all_birth_dates", none)
    out, job = await _extract(env, [9101], dry_run=False)
    assert out == {"error": {"dob": "no_birth_date", "key": "storage_key_missing",
                             "copy": "pre_store_failed"}[what]}  # fmt: skip
    assert job is None and await _count(env["db"], "admin_event_suggestions") == 0


async def test_a_page_not_read_keeps_nothing(env, copies, monkeypatch):  # noqa: F811
    from oncofiles.curated import llm

    def broken(system, user, info=None, **kw):
        info["finish_reason"] = "stop"
        return "no json"

    monkeypatch.setattr(llm, "chat", broken)
    _, job = await _extract(env, [9101], dry_run=False)
    (doc,) = job["report"]["documents"]
    assert (doc["result"], doc["reason"]) == ("skipped", "page_not_assessed")


async def test_only_the_operator_and_the_registries(env):  # noqa: F811
    assert "curated_admin_extract" in tool_surface.OPERATOR_TOOLS
    assert tool.KIND_WRITE in cur.STATUS_KINDS and tool.KIND_WRITE not in cur._NO_WRITE_KINDS
    token = _verified_caller_is_admin.set(False)
    try:
        out, _ = await _extract(env, [9101], dry_run=False)
    finally:
        _verified_caller_is_admin.reset(token)
    assert out == {"error": "forbidden"}
    rule = next(r for r in data_rights.REGISTRY if r.table == "admin_event_suggestions")
    assert rule.export and rule.decoder == "admin_event"
    assert lx.EXTRACTOR_VERSION  # stored with every suggestion


async def test_the_demo_item_has_the_shape_of_a_real_one(env, copies):  # noqa: F811
    await _extract(env, [9101], dry_run=False)
    (real,) = (await card.pending(env["db"], A))["items"]
    (twin,) = [i for i in demo_dashboard._health_facts_pending_demo()["items"] if "document" in i]
    for key in (None, "admin", "document"):
        a, b = (twin, real) if key is None else (twin[key], real[key])
        assert set(a) == set(b)


async def test_two_confirmations_at_once_store_one_event(env, copies):  # noqa: F811
    db = env["db"]
    await _extract(env, [9101], dry_run=False)
    (item,) = (await card.pending(db, A))["items"]
    seen = [
        await card.prepare(db, A, statement_id=item["statement_id"], action="confirm",
                           corrections=None, expected_version=1)
        for _ in range(2)
    ]  # fmt: skip
    results = await asyncio.gather(
        *(card.apply(db, A, p, agent="dashboard:synthetic") for p in seen), return_exceptions=True
    )
    assert sorted(type(r).__name__ for r in results) == ["CardError", "dict"]
    assert next(r.code for r in results if isinstance(r, card.CardError)) == "conflict"
    assert await _count(db, "admin_events") == 1

    # the store itself, without the lock above it
    row = await db.admin_suggestion_by_uuid(patient_id=A, suggestion_uuid=item["statement_id"])
    key = {"patient_id": A, "suggestion_uuid": row["suggestion_uuid"], "agent": "dashboard:x"}
    again = await asyncio.gather(
        *(db.decide_admin_suggestion(**key, expected_version=1, event={"kind": "x"})
          for _ in range(2))
    )  # fmt: skip
    assert again == [False, False] and not db.db.in_transaction


async def test_a_failed_write_leaves_the_suggestion_open(env, copies):  # noqa: F811
    db = env["db"]
    await _extract(env, [9101], dry_run=False)
    (item,) = (await card.pending(db, A))["items"]
    with pytest.raises(Exception, match="constraint"):
        await db.decide_admin_suggestion(
            patient_id=A, suggestion_uuid=item["statement_id"], expected_version=1,
            agent="dashboard:x", event={"kind": "not a kind"},
        )  # fmt: skip
    assert not db.db.in_transaction
    assert [i["version"] for i in (await card.pending(db, A))["items"]] == [1]
    await _decide(db, item["statement_id"], "confirm")
    assert await _count(db, "admin_events") == 1


async def test_an_event_saved_meanwhile_is_no_longer_offered(env, copies):  # noqa: F811
    db = env["db"]
    await _extract(env, [9101], dry_run=False)
    (item,) = (await card.pending(db, A))["items"]
    seen = await card.prepare(db, A, statement_id=item["statement_id"], action="confirm",
                              corrections=None, expected_version=1)  # fmt: skip
    value = {"external_id": "e-1", "kind": "sick_leave", "action": "started",
             "document_form": None, "event_date": None, "valid_from": "2031-04-05",
             "valid_until": "2031-04-19", "date_sources": {},
             "text": {"name_as_said": "PN"}}  # fmt: skip
    result, _ = await ae.save(db, patient_id=A, value=value, grant_key_hash="g",
                              client_kind="claude", created_by="assistant:claude")  # fmt: skip
    assert result == "stored"
    items = (await card.pending(db, A))["items"]
    assert [i.get("document") for i in items] == [None]  # only the one just said
    with pytest.raises(card.CardError) as err:
        await card.apply(db, A, seen, agent="dashboard:synthetic")
    assert err.value.code == "conflict"
    with pytest.raises(card.CardError) as err:
        await _decide(db, item["statement_id"], "confirm")
    assert err.value.code == "not_found" and await _count(db, "admin_events") == 1


async def test_the_confirmed_event_names_a_document_that_exists(env, copies):  # noqa: F811
    db = env["db"]
    await _doc(db, 9104, A, LEAVE, category="admin")
    await _extract(env, [9101, 9104], dry_run=False)
    (item,) = (await card.pending(db, A))["items"]
    await db.delete_document(9101, patient_id=A)
    await _decide(db, item["statement_id"], "confirm")
    assert (await db.admin_event_rows(patient_id=A))[0]["source_document_id"] == 9104


async def test_a_cancelled_start_frees_the_patient(env, monkeypatch):  # noqa: F811
    async def cancelled(db, pid, job):
        raise asyncio.CancelledError

    monkeypatch.setattr(tool, "_before_write", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await tool.curated_admin_extract(env["ctx"], [9101], env["slug"], dry_run=False)
    assert A not in cur._reocr_jobs

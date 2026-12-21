"""chat_store (#1558, epic #1552): chat statements as the source, coded facts derived.

Locks: idempotency (same grant + external_id + payload = the earlier receipt;
another payload = ``external_id_reused``, nothing written), content dedupe
(two client kinds of one account → one statement, ``seen_count`` 2, one fact,
effective date unchanged), the printed comparison (#826 span rule: equal =
hidden behind the document, different = a conflict), the derived fact
(unverified ``said_in_chat``, ``assistant:<client kind>``, the chat fact id,
one provenance row naming the statement), rebuild (idempotent, keeps and
never downgrades a confirmation), retract (soft, only unconfirmed rows of the
same owner), caps, sealed text (never plaintext, AES-GCM with its associated
data, fail closed without a key), patient scope (a foreign id is not found),
the trusted views and verify_fact refusing the derived rows, data rights and
the store map.

Everything is invented: values, labels and dates (2027+).
"""

from __future__ import annotations

import ast
import io
import json
import zipfile
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

import pytest

from oncofiles import chat_store, data_rights, fact_identity, store_map, vocab
from oncofiles.chat_store import ChatStoreError, TidyItem
from oncofiles.database import Database
from oncofiles.database._facts import not_llm_sql
from oncofiles.database._hard_facts import PROVENANCE_AGENT_ROLES
from oncofiles.human_only import HUMAN_APPROVAL_REQUIRED
from oncofiles.tools import fact_review as fr
from tests.conftest import PRIMARY_TEST_UUID
from tests.helpers import make_doc

OTHER_UUID = "00000000-0000-4000-8000-000000001558"
GRANT_A = "grant-hash-a-synthetic"
GRANT_B = "grant-hash-b-synthetic"
AGENT_CLAUDE = "assistant:claude:acct-synthetic-1"
AGENT_CHATGPT = "assistant:chatgpt:acct-synthetic-1"
AGENT_STRANGER = "assistant:claude:acct-synthetic-2"
DAY = "2027-05-14"
LATER_DAY = "2027-06-02"
HGB_SAID = 132.0
HGB_OTHER = 118.0
HGB_CORRECTED = 129.0
WEIGHT_SAID = 71.5
SECRET_SPAN = "moj hemoglobin bol vcera stotridsatdva"
SECRET_NAME = "hemoglobinek synteticky"
SRC = Path(chat_store.__file__).parent
SEEN_TWICE = 2
ONLY_ONE = 1
NOW = datetime.fromisoformat("2027-07-01T09:00:00+00:00")
NEXT_UTC_DAY = datetime.fromisoformat("2027-07-02T00:01:00+00:00")
LOST_AT = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")


class _Ctx:
    class _Req:
        def __init__(self, db):
            self.lifespan_context = {"db": db}

    def __init__(self, db):
        self.request_context = self._Req(db)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("HOLDING_STORE_SECRET", "synthetic-holding-secret-1558")
    monkeypatch.delenv(chat_store.LIVE_CAP_ENV, raising=False)
    monkeypatch.setattr(chat_store, "_now", lambda: NOW)


@pytest.fixture
async def seeded(db: Database):
    await db.db.execute(
        "INSERT OR IGNORE INTO patients (patient_id, slug, display_name) VALUES (?, ?, ?)",
        (OTHER_UUID, "other-chat-store-test", "Other Test Patient"),
    )
    await db.db.commit()
    return db


def _hgb(value: float = HGB_SAID, day: str = DAY, **kw) -> TidyItem:
    base = {
        "kind": "lab_result", "code": "HGB", "value_num": value, "unit_canonical": "g/L",
        "effective_date": day, "date_precision": "day", "date_source": "said",
        "name_as_said": SECRET_NAME, "said_span": SECRET_SPAN, "unit_as_said": "g na liter",
    }  # fmt: skip
    base.update(kw)
    return TidyItem(**base)


async def _save(db, items, *, pid=PRIMARY_TEST_UUID, grant=GRANT_A, client="claude",
                agent=AGENT_CLAUDE):  # fmt: skip
    return await chat_store.save(
        db, patient_id=pid, items=items, grant_key_hash=grant, client_kind=client,
        created_by=agent,
    )  # fmt: skip


async def _all(db, sql, params=()):
    async with db.db.execute(sql, params) as cur:
        return [dict(r) for r in await cur.fetchall()]


async def _statements(db, pid=PRIMARY_TEST_UUID):
    return await _all(db, "SELECT * FROM chat_statements WHERE patient_id = ? ORDER BY id", (pid,))


async def _facts(db, pid=PRIMARY_TEST_UUID, live=True):
    where = " AND deleted_at IS NULL" if live else ""
    return await _all(
        db,
        f"SELECT * FROM clinical_records WHERE patient_id = ? AND source = 'chat-statement'{where} "
        "ORDER BY id",
        (pid,),
    )


async def _printed(db, value: float, *, day: str = DAY, meta: dict | None = None) -> int:
    doc = await db.insert_document(
        make_doc(file_id=f"file_chat_{value}_{day}"), patient_id=PRIMARY_TEST_UUID
    )
    cur = await db.db.execute(
        "INSERT INTO clinical_records (patient_id, record_type, source_document_id, param, code, "
        "occurred_at, value_num, value_canonical, unit, unit_canonical, verification, "
        "extracted_by, page_number, evidence, metadata_json, source) "
        "VALUES (?, 'lab', ?, 'Hemoglobin', 'HGB', ?, ?, ?, 'g/L', 'g/L', 'machine', "
        "'rule', 1, 'Hemoglobin synthetic', ?, 'curated-extract')",
        (PRIMARY_TEST_UUID, doc.id, day, value, value, json.dumps(meta or {})),
    )
    await db.db.commit()
    return int(cur.lastrowid)


# ── acceptance: two client kinds, one fact ──────────────────────────────────


async def test_two_client_kinds_of_one_account_give_one_fact_seen_twice(seeded):
    db = seeded
    first = await _save(db, [_hgb(external_id="c-1")])
    second = await _save(
        db, [_hgb(external_id="g-1", said_span="iny popis toho isteho")],
        grant=GRANT_B, client="chatgpt", agent=AGENT_CHATGPT,
    )  # fmt: skip
    assert first["results"][0]["result"] == "stored"
    assert second["results"][0]["result"] == "duplicate"
    assert second["results"][0]["statement_id"] == first["results"][0]["statement_id"]
    assert "seen_count" not in json.dumps(second)  # never returned to a model
    rows = await _statements(db)
    active = [r for r in rows if r["status"] == "active"]
    assert len(active) == ONLY_ONE and active[0]["seen_count"] == SEEN_TWICE
    assert active[0]["effective_date"] == DAY
    repeat = [r for r in rows if r["status"] == "superseded"]
    assert len(repeat) == ONLY_ONE
    assert repeat[0]["duplicate_of_id"] == active[0]["id"]
    assert repeat[0]["text_enc"] is None  # the repeat keeps no text
    facts = await _facts(db)
    assert len(facts) == 1
    assert facts[0]["fhir_id"] == fact_identity.chat_fact_id(
        PRIMARY_TEST_UUID, code="HGB", when=DAY,
        value_key=chat_store.value_key({"value_num": HGB_SAID, "unit_canonical": "g/L"}),
    )  # fmt: skip
    # a retry of the duplicate stays idempotent: no third count
    again = await _save(
        db, [_hgb(external_id="g-1", said_span="iny popis toho isteho")],
        grant=GRANT_B, client="chatgpt", agent=AGENT_CHATGPT,
    )  # fmt: skip
    assert again["results"][0]["result"] == "replayed"
    assert again["results"][0]["statement_id"] == first["results"][0]["statement_id"]
    assert (await _statements(db))[0]["seen_count"] == 2


async def test_the_chat_fact_id_is_salted_by_family_not_by_client():
    a = fact_identity.chat_fact_id(PRIMARY_TEST_UUID, code="HGB", when=DAY, value_key="132.0|g/L")
    assert a == fact_identity.chat_fact_id(
        PRIMARY_TEST_UUID, code="HGB", when=DAY, value_key="132.0|g/L"
    )
    assert a != fact_identity.chat_fact_id(
        PRIMARY_TEST_UUID, code="HGB", when=DAY, value_key="118.0|g/L"
    )
    assert a != fact_identity.chat_fact_id(OTHER_UUID, code="HGB", when=DAY, value_key="132.0|g/L")
    assert a != fact_identity.device_fact_id(PRIMARY_TEST_UUID, source="x", code="HGB", when=DAY)


# ── acceptance: idempotency ────────────────────────────────────────────────


async def test_same_external_id_and_payload_returns_the_earlier_receipt(seeded):
    db = seeded
    first = await _save(db, [_hgb(external_id="k-1")])
    again = await _save(db, [_hgb(external_id="k-1")])
    assert again["results"][0]["result"] == "replayed"
    assert again["results"][0]["statement_id"] == first["results"][0]["statement_id"]
    assert len(await _statements(db)) == 1 and len(await _facts(db)) == 1
    assert (await _statements(db))[0]["seen_count"] == 1


async def test_same_external_id_with_another_payload_is_refused_and_writes_nothing(seeded):
    db = seeded
    await _save(db, [_hgb(external_id="k-1")])
    before = (await _statements(db), await _facts(db))
    with pytest.raises(ChatStoreError) as exc:
        await _save(db, [_hgb(value=HGB_OTHER, day=LATER_DAY), _hgb(HGB_OTHER, external_id="k-1")])
    assert exc.value.code == "external_id_reused" and exc.value.index == 1
    assert (await _statements(db), await _facts(db)) == before  # not even item 0


async def test_one_external_id_twice_in_one_call_is_refused(seeded):
    with pytest.raises(ChatStoreError) as exc:
        await _save(seeded, [_hgb(external_id="x"), _hgb(HGB_OTHER, external_id="x")])
    assert exc.value.code == "external_id_reused"
    assert await _statements(seeded) == []


async def test_another_grant_may_use_the_same_external_id(seeded):
    db = seeded
    await _save(db, [_hgb(external_id="k-1")])
    out = await _save(db, [_hgb(value=HGB_OTHER, external_id="k-1")], grant=GRANT_B)
    assert out["results"][0]["result"] == "stored"


# ── acceptance: printed values win ─────────────────────────────────────────


async def test_an_equal_printed_value_of_the_day_hides_the_said_value(seeded):
    db = seeded
    printed = await _printed(db, HGB_SAID)
    out = await _save(db, [_hgb()])
    assert out["results"][0]["document_relation"] == "same_as_document"
    row = (await _statements(db))[0]
    assert row["document_record_id"] == printed
    assert await _facts(db) == []  # the printed fact stands alone


async def test_a_different_printed_value_is_a_conflict(seeded):
    db = seeded
    printed = await _printed(db, HGB_OTHER)
    out = await _save(db, [_hgb()])
    assert out["results"][0]["document_relation"] == "differs_from_document"
    facts = await _facts(db)
    assert len(facts) == 1
    meta = json.loads(facts[0]["metadata_json"])
    assert meta["unverified_reasons"] == ["said_in_chat", "differs_from_document"]
    assert meta["document_conflict_record_id"] == printed
    # the printed row is never touched
    rows = await _all(db, "SELECT deleted_at, value_num FROM clinical_records WHERE id = ?",
                      (printed,))  # fmt: skip
    assert rows == [{"deleted_at": None, "value_num": HGB_OTHER}]


async def test_a_printed_range_covers_every_day_of_its_span(seeded):
    db = seeded
    window = {"date_range_start": "2027-05-10", "date_range_end": "2027-05-16"}
    await _printed(db, HGB_SAID, day="2027-05-16", meta=window)
    out = await _save(db, [_hgb()])
    assert out["results"][0]["document_relation"] == "same_as_document"


async def test_a_printed_value_on_another_day_is_no_match(seeded):
    db = seeded
    await _printed(db, HGB_SAID, day=LATER_DAY)
    out = await _save(db, [_hgb()])
    assert out["results"][0]["document_relation"] is None
    assert len(await _facts(db)) == 1


async def test_a_document_arriving_later_hides_the_said_value_on_rebuild(seeded):
    db = seeded
    await _save(db, [_hgb()])
    assert len(await _facts(db)) == 1
    await _printed(db, HGB_SAID)
    counts = await chat_store.rebuild(db, patient_id=PRIMARY_TEST_UUID)
    assert counts == {"removed": 1}
    assert await _facts(db) == []
    assert (await _statements(db))[0]["document_relation"] == "same_as_document"


# ── derived facts ───────────────────────────────────────────────────────────


async def test_the_derived_fact_shape(seeded):
    db = seeded
    out = await _save(db, [_hgb()])
    assert out["results"][0]["fact"] == "inserted"
    fact = (await _facts(db))[0]
    assert fact["verification"] == "unverified"
    assert fact["extracted_by"] == "assistant:claude"
    assert fact["source_document_id"] is None
    assert fact["record_type"] == "lab" and fact["code"] == "HGB"
    assert fact["value_num"] == HGB_SAID and fact["unit_canonical"] == "g/L"
    assert fact["effective_precision"] == "day" and fact["occurred_at"] == DAY
    meta = json.loads(fact["metadata_json"])
    stmt = (await _statements(db))[0]
    assert meta["unverified_reasons"] == ["said_in_chat"]
    assert meta["source_statement_id"] == stmt["id"]
    assert SECRET_SPAN not in fact["metadata_json"] and SECRET_NAME not in json.dumps(fact)
    prov = await _all(db, "SELECT * FROM provenance WHERE patient_id = ? AND target_id = ?",
                      (PRIMARY_TEST_UUID, fact["id"]))  # fmt: skip
    assert len(prov) == 1
    assert prov[0]["source_statement_id"] == stmt["id"]
    assert prov[0]["agent_role"] == "enterer" and prov[0]["activity"] == "derive"
    assert prov[0]["agent_user"] == AGENT_CLAUDE


async def test_only_coded_lab_vital_biomarker_statements_are_derived(seeded):
    db = seeded
    items = [
        TidyItem(
            kind="vital_sign",
            code="WEIGHT",
            value_num=WEIGHT_SAID,
            unit_canonical="kg",
            effective_date="2027-05-14T07:30:00+02:00",
            date_precision="datetime",
            date_source="said",
        ),  # fmt: skip
        TidyItem(
            kind="symptom",
            symptom="synteticka unava",
            effective_date=DAY,
            date_precision="day",
            date_source="said",
        ),  # fmt: skip
        TidyItem(kind="medication", dose="synteticka davka", name_as_said="liekovin"),
        _hgb(date_precision="month", effective_date="2027-05"),  # no day: statement only
        TidyItem(kind="lab_result", code="HGB", name_as_said="bez hodnoty"),  # no value
    ]
    out = await _save(db, items)
    assert [r["result"] for r in out["results"]] == ["stored"] * 5
    facts = await _facts(db)
    assert [(f["code"], f["record_type"]) for f in facts] == [("WEIGHT", "vital")]
    assert facts[0]["occurred_at"] == "2027-05-14T05:30:00Z"
    assert facts[0]["effective_precision"] == "datetime"


async def test_a_code_of_the_wrong_category_is_a_statement_only(seeded):
    # a vital code said as a biomarker: kept, never derived under the wrong kind
    out = await _save(seeded, [TidyItem(kind="biomarker", code="WEIGHT", value_num=WEIGHT_SAID,
                                        effective_date=DAY, date_precision="day")])  # fmt: skip
    assert out["results"][0]["result"] == "stored"
    assert await _facts(seeded) == []


async def test_a_derived_fact_never_replaces_another_writers_row(seeded):
    db = seeded
    fid = fact_identity.chat_fact_id(
        PRIMARY_TEST_UUID, code="HGB", when=DAY,
        value_key=chat_store.value_key({"value_num": HGB_SAID, "unit_canonical": "g/L"}),
    )  # fmt: skip
    await db.db.execute(
        "INSERT INTO clinical_records (patient_id, record_type, code, occurred_at, value_num, "
        "verification, fhir_id, metadata_json, source) "
        "VALUES (?, 'lab', 'HGB', ?, ?, 'verified', ?, '{}', 'manual')",
        (PRIMARY_TEST_UUID, DAY, HGB_SAID, fid),
    )
    await db.db.commit()
    out = await _save(db, [_hgb()])
    assert out["results"][0]["fact"] == "id_taken"
    assert await _facts(db) == []


async def test_derived_rows_stay_out_of_trusted_views_and_rule_reads(seeded):
    db = seeded
    await _save(db, [_hgb()])
    await chat_store.set_confirmation(
        db, patient_id=PRIMARY_TEST_UUID, statement_id=(await _statements(db))[0]["statement_uuid"],
        state="confirmed", channel="dashboard", agent="dashboard:acct-synthetic-1",
    )  # fmt: skip
    assert (await _facts(db))[0]["verification"] == "verified"
    assert await _all(db, "SELECT * FROM latest_fact_v WHERE patient_id = ?",
                      (PRIMARY_TEST_UUID,)) == []  # fmt: skip
    assert await _all(db, "SELECT * FROM timeline_v WHERE patient_id = ? AND entity = 'fact'",
                      (PRIMARY_TEST_UUID,)) == []  # fmt: skip
    rule_side = await _all(
        db, f"SELECT id FROM clinical_records WHERE patient_id = ? AND {not_llm_sql()}",
        (PRIMARY_TEST_UUID,),
    )  # fmt: skip
    assert rule_side == []


async def test_verify_fact_refuses_a_derived_row_through_an_assistant(seeded):
    db = seeded
    await _save(db, [_hgb()])
    fact = (await _facts(db))[0]
    answer = json.loads(await fr.verify_fact(_Ctx(db), fact["fhir_id"]))
    assert answer["error"] == HUMAN_APPROVAL_REQUIRED
    assert (await _facts(db))[0]["verification"] == "unverified"


# ── acceptance: rebuild ─────────────────────────────────────────────────────


async def test_rebuild_is_idempotent_and_keeps_confirmations(seeded):
    db = seeded
    await _save(db, [_hgb(), _hgb(value=HGB_OTHER, day=LATER_DAY)])
    first, second = await _statements(db)
    await chat_store.set_confirmation(
        db, patient_id=PRIMARY_TEST_UUID, statement_id=first["statement_uuid"],
        state="confirmed", channel="dashboard", agent="dashboard:acct-synthetic-1",
    )  # fmt: skip
    await chat_store.set_confirmation(
        db, patient_id=PRIMARY_TEST_UUID, statement_id=second["statement_uuid"],
        state="corrected", channel="dashboard", agent="dashboard:acct-synthetic-1",
        correction={"value_num": HGB_CORRECTED},
    )  # fmt: skip
    before = await _facts(db)
    assert [(f["verification"], f["value_num"]) for f in before] == [
        ("verified", HGB_SAID), ("corrected", HGB_CORRECTED),
    ]  # fmt: skip
    # a correction keeps the fact's id (the id follows what was first said)
    corrected = before[1]
    assert corrected["fhir_id"] == fact_identity.chat_fact_id(
        PRIMARY_TEST_UUID, code="HGB", when=LATER_DAY,
        value_key=chat_store.value_key({"value_num": HGB_OTHER, "unit_canonical": "g/L"}),
    )  # fmt: skip
    one = await chat_store.rebuild(db, patient_id=PRIMARY_TEST_UUID)
    two = await chat_store.rebuild(db, patient_id=PRIMARY_TEST_UUID)
    assert one == two == {"unchanged": 2}
    assert await _facts(db) == before


async def test_rebuild_rederives_lost_facts_and_never_downgrades(seeded):
    db = seeded
    await _save(db, [_hgb()])
    fact = (await _facts(db))[0]
    # a person verified the derived row itself (state on the statement still none)
    await db.db.execute("UPDATE clinical_records SET verification = 'verified' WHERE id = ?",
                        (fact["id"],))  # fmt: skip
    await db.db.commit()
    assert await chat_store.rebuild(db, patient_id=PRIMARY_TEST_UUID) == {"kept_protected": 1}
    assert (await _facts(db))[0]["verification"] == "verified"
    # a lost derived row comes back with the same id
    await db.db.execute("UPDATE clinical_records SET deleted_at = ? "
                        "WHERE id = ?", (LOST_AT, fact["id"]))  # fmt: skip
    await db.db.commit()
    assert await chat_store.rebuild(db, patient_id=PRIMARY_TEST_UUID) == {"inserted": 1}
    again = await _facts(db)
    assert len(again) == 1 and again[0]["fhir_id"] == fact["fhir_id"]
    assert again[0]["version_id"] == 2


async def test_a_dismissed_statement_drops_its_fact(seeded):
    db = seeded
    await _save(db, [_hgb()])
    stmt = (await _statements(db))[0]
    out = await chat_store.set_confirmation(
        db, patient_id=PRIMARY_TEST_UUID, statement_id=stmt["statement_uuid"],
        state="dismissed", channel="dashboard", agent="dashboard:acct-synthetic-1",
    )  # fmt: skip
    assert out["fact"] == "removed"
    assert await _facts(db) == []
    assert await chat_store.rebuild(db, patient_id=PRIMARY_TEST_UUID) == {"none": 1}


# ── acceptance: retract ─────────────────────────────────────────────────────


async def test_retract_is_soft_and_removes_the_derived_fact_with_an_audit_row(seeded):
    db = seeded
    await _save(db, [_hgb()])
    stmt = (await _statements(db))[0]
    fact = (await _facts(db))[0]
    out = await chat_store.retract(
        db, patient_id=PRIMARY_TEST_UUID, statement_id=stmt["statement_uuid"],
        reason="wrong", actor=AGENT_CHATGPT,  # another assistant of the same account
    )  # fmt: skip
    assert out == {"statement_id": stmt["statement_uuid"], "result": "retracted",
                   "fact": "removed"}  # fmt: skip
    row = (await _statements(db))[0]
    assert row["status"] == "retracted" and row["retract_reason"] == "wrong"
    assert row["text_enc"] is not None  # retract is not erasure
    assert await _facts(db) == []
    assert len(await _facts(db, live=False)) == 1  # soft-deleted, still there
    audit = await _all(db, "SELECT action, reason FROM clinical_record_audit WHERE record_id = ?",
                       (fact["id"],))  # fmt: skip
    assert {"action": "delete", "reason": "chat statement retracted"} in audit
    assert await chat_store.rebuild(db, patient_id=PRIMARY_TEST_UUID) == {"none": 1}


async def test_retract_cannot_touch_a_confirmed_statement_or_fact(seeded):
    db = seeded
    await _save(db, [_hgb(), _hgb(value=HGB_OTHER, day=LATER_DAY)])
    first, second = await _statements(db)
    await chat_store.set_confirmation(
        db, patient_id=PRIMARY_TEST_UUID, statement_id=first["statement_uuid"],
        state="confirmed", channel="dashboard", agent="dashboard:acct-synthetic-1",
    )  # fmt: skip
    with pytest.raises(ChatStoreError) as exc:
        await chat_store.retract(db, patient_id=PRIMARY_TEST_UUID,
                                 statement_id=first["statement_uuid"], reason="wrong",
                                 actor=AGENT_CLAUDE)  # fmt: skip
    assert exc.value.code == "not_retractable"
    # a fact a person verified directly is protected too
    await db.db.execute(
        "UPDATE clinical_records SET verification = 'verified' WHERE patient_id = ? "
        "AND json_extract(metadata_json, '$.source_statement_id') = ?",
        (PRIMARY_TEST_UUID, second["id"]),
    )
    await db.db.commit()
    with pytest.raises(ChatStoreError) as exc:
        await chat_store.retract(db, patient_id=PRIMARY_TEST_UUID,
                                 statement_id=second["statement_uuid"], reason="wrong",
                                 actor=AGENT_CLAUDE)  # fmt: skip
    assert exc.value.code == "not_retractable"
    assert [s["status"] for s in await _statements(db)] == ["active", "active"]
    assert len(await _facts(db)) == 2


async def test_retract_needs_the_same_owner(seeded):
    db = seeded
    await _save(db, [_hgb()])
    stmt = (await _statements(db))[0]
    for actor in (AGENT_STRANGER, "assistant:claude:unknown", "assistant:claude"):
        with pytest.raises(ChatStoreError) as exc:
            await chat_store.retract(db, patient_id=PRIMARY_TEST_UUID,
                                     statement_id=stmt["statement_uuid"], reason="wrong",
                                     actor=actor)  # fmt: skip
        assert exc.value.code == "not_retractable"
    assert (await _statements(db))[0]["status"] == "active"


# ── acceptance: sealed text ─────────────────────────────────────────────────


async def test_free_text_is_never_stored_in_plaintext(seeded):
    db = seeded
    await _save(
        db, [_hgb(external_id="k-1"), TidyItem(kind="symptom", symptom="synteticka bolest")]
    )
    rows = await _all(db, "SELECT * FROM chat_statements")
    dump = json.dumps(rows, default=lambda b: b.hex() if isinstance(b, bytes) else str(b))
    for secret in (SECRET_SPAN, SECRET_NAME, "g na liter", "synteticka bolest"):
        assert secret not in dump
        assert secret.encode().hex() not in dump
    hgb = rows[0]
    assert chat_store.unseal(hgb["text_enc"], PRIMARY_TEST_UUID, hgb["row_uuid"]) == {
        "name_as_said": SECRET_NAME, "said_span": SECRET_SPAN, "unit_as_said": "g na liter",
    }  # fmt: skip
    # the associated data binds the blob to its patient and row
    with pytest.raises(Exception):  # noqa: B017 (InvalidTag)
        chat_store.unseal(hgb["text_enc"], OTHER_UUID, hgb["row_uuid"])
    with pytest.raises(Exception):  # noqa: B017
        chat_store.unseal(hgb["text_enc"], PRIMARY_TEST_UUID, rows[1]["row_uuid"])


async def test_no_key_fails_closed_and_writes_nothing(seeded, monkeypatch):
    monkeypatch.delenv("HOLDING_STORE_SECRET")
    with pytest.raises(ChatStoreError) as exc:
        await _save(seeded, [_hgb()])
    assert exc.value.code == "storage_key_missing"
    assert not chat_store.storage_available()
    assert await _statements(seeded) == []


def test_the_store_never_logs_text_or_values():
    tree = ast.parse((SRC / "chat_store.py").read_text())
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "logger"
        ):
            names = {n.id for a in node.args[1:] for n in ast.walk(a) if isinstance(n, ast.Name)}
            assert names <= {"counts", "outcome", "summary"}, names


def test_no_model_call_anywhere_in_the_store():
    for name in ("chat_store.py", "database/_chat_statements.py"):
        text = (SRC / name).read_text()
        for marker in ("llm", "anthropic", "enhance", "openai"):
            assert f"import {marker}" not in text and f"{marker}.chat(" not in text


# ── acceptance: patient scope ───────────────────────────────────────────────


async def test_a_foreign_patient_id_is_not_found(seeded):
    db = seeded
    await _save(db, [_hgb()])
    stmt = (await _statements(db))[0]
    for call in (
        chat_store.retract(db, patient_id=OTHER_UUID, statement_id=stmt["statement_uuid"],
                           reason="wrong", actor=AGENT_CLAUDE),
        chat_store.set_confirmation(db, patient_id=OTHER_UUID,
                                    statement_id=stmt["statement_uuid"], state="confirmed",
                                    channel="dashboard", agent="dashboard:x"),
    ):  # fmt: skip
        with pytest.raises(ChatStoreError) as exc:
            await call
        assert exc.value.code == "not_found"
    with pytest.raises(ChatStoreError) as exc:
        await _save(db, [_hgb()], pid="00000000-0000-4000-8000-00000000dead")
    assert exc.value.code == "not_found"
    await db.db.execute("UPDATE patients SET is_active = 0 WHERE patient_id = ?", (OTHER_UUID,))
    await db.db.commit()
    with pytest.raises(ChatStoreError):
        await _save(db, [_hgb()], pid=OTHER_UUID)
    assert (await _statements(db))[0]["status"] == "active"
    assert await _statements(db, OTHER_UUID) == []


async def test_two_patients_never_share_statements_or_facts(seeded):
    db = seeded
    await _save(db, [_hgb(external_id="k-1")])
    out = await _save(db, [_hgb(external_id="k-1")], pid=OTHER_UUID)
    assert out["results"][0]["result"] == "stored"  # no cross-patient dedupe or replay
    assert len(await _facts(db)) == 1 and len(await _facts(db, OTHER_UUID)) == 1
    assert (await _facts(db))[0]["fhir_id"] != (await _facts(db, OTHER_UUID))[0]["fhir_id"]
    assert await chat_store.rebuild(db, patient_id=OTHER_UUID) == {"unchanged": 1}


@pytest.mark.parametrize("bad", [None, "", "  ", "default", "__no_patient_access__"])
async def test_every_write_goes_through_require_patient_id(seeded, bad):
    with pytest.raises(ValueError):
        await _save(seeded, [_hgb()], pid=bad)
    for method in ("insert_chat_statement", "bump_chat_statement_seen", "update_chat_statement",
                   "insert_chat_fact", "soft_delete_chat_fact"):  # fmt: skip
        src = Path(SRC / "database/_chat_statements.py").read_text()
        body = src.split(f"async def {method}(")[1].split("async def ")[0]
        assert "require_patient_id(patient_id)" in body, method


# ── validation and caps ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"kind": "gossip"}, "kind"),
        ({"kind": "note"}, "kind"),  # #1560: never a whole utterance
        ({"code": "NOT_A_CODE"}, "code"),
        ({"unit_canonical": "mg/dL"}, "unit_canonical"),
        ({"value_num": float("nan")}, "value_num"),
        ({"value_num": 9999.0}, "value_num"),  # outside the code's plausible range
        ({"effective_date": "2099-01-01"}, "effective_date"),
        ({"effective_date": "14.5.2027"}, "effective_date"),
        ({"date_precision": "week"}, "date_precision"),
        ({"date_source": "guessed"}, "date_source"),
        ({"said_span": "x" * 121}, "said_span"),
        ({"symptom": "line\nbreak"}, "symptom"),
        ({"external_id": "bad id with spaces"}, "external_id"),
        ({"value_comparator": "~"}, "value_comparator"),
    ],
)
async def test_invalid_items_refuse_the_whole_call(seeded, change, field):
    with pytest.raises(ChatStoreError) as exc:
        await _save(seeded, [_hgb(day=LATER_DAY), replace(_hgb(), **change)])
    assert exc.value.code == "invalid_item" and exc.value.index == 1
    assert exc.value.field == field
    assert await _statements(seeded) == []


async def test_caps(seeded, monkeypatch):
    db = seeded
    with pytest.raises(ChatStoreError) as exc:
        await _save(db, [_hgb()] * (chat_store.MAX_ITEMS_PER_CALL + 1))
    assert exc.value.code == "too_many_items"
    monkeypatch.setenv(chat_store.LIVE_CAP_ENV, "2")
    await _save(db, [_hgb(), _hgb(value=HGB_OTHER)])
    with pytest.raises(ChatStoreError) as exc:
        await _save(db, [_hgb(value=HGB_CORRECTED)])
    assert exc.value.code == "live_cap_reached"
    assert chat_store.live_cap() == 2
    monkeypatch.setenv(chat_store.LIVE_CAP_ENV, "not-a-number")
    assert chat_store.live_cap() == chat_store.DEFAULT_LIVE_CAP


async def test_the_daily_cap_counts_rows_of_the_utc_day(seeded, monkeypatch):
    db = seeded
    monkeypatch.setattr(chat_store, "MAX_PER_DAY", 3)
    await _save(db, [_hgb(external_id="a"), _hgb(external_id="b")])  # stored + duplicate row
    await _save(db, [_hgb(external_id="a")])  # a replay writes nothing, costs nothing
    with pytest.raises(ChatStoreError) as exc:
        await _save(db, [_hgb(value=HGB_OTHER), _hgb(value=HGB_CORRECTED)])
    assert exc.value.code == "daily_limit"
    monkeypatch.setattr(chat_store, "_now", lambda: NEXT_UTC_DAY)
    await db.db.execute("UPDATE chat_statements SET created_at = ?", (LOST_AT,))
    await db.db.commit()
    out = await _save(db, [_hgb(value=HGB_OTHER), _hgb(value=HGB_CORRECTED)])
    assert [r["result"] for r in out["results"]] == ["stored", "stored"]


async def test_a_correction_is_validated_like_an_item(seeded):
    db = seeded
    await _save(db, [_hgb()])
    stmt = (await _statements(db))[0]
    for correction in ({"value_num": 9999.0}, {"note": "x"}, {}):
        with pytest.raises(ChatStoreError):
            await chat_store.set_confirmation(
                db, patient_id=PRIMARY_TEST_UUID, statement_id=stmt["statement_uuid"],
                state="corrected", channel="dashboard", agent="dashboard:x",
                correction=correction,
            )  # fmt: skip
    assert (await _statements(db))[0]["confirmation_state"] == "none"


# ── data rights, store map, vocabulary, provenance ──────────────────────────


async def test_export_decrypts_text_and_never_exports_hashes(seeded):
    db = seeded
    await _save(db, [_hgb(external_id="k-1")])
    rule = data_rights.rule_for("chat_statements")
    assert rule.export and rule.decoder == "chat_statement"
    buf = b"".join([c async for c in data_rights.export_stream(db, PRIMARY_TEST_UUID)])
    with zipfile.ZipFile(io.BytesIO(buf)) as zf:
        lines = zf.read("tables/chat_statements.jsonl").decode().splitlines()
    assert len(lines) == 1
    exported = json.loads(lines[0])
    assert exported["text"]["said_span"] == SECRET_SPAN
    assert exported["code"] == "HGB" and exported["value_num"] == HGB_SAID
    for column in ("text_enc", "row_uuid", "grant_key_hash", "payload_hash", "content_hash",
                   "created_by"):  # fmt: skip
        assert column not in exported, column


async def test_erasure_through_the_registry(seeded):
    db = seeded
    await _save(db, [_hgb()])
    order = [r.table for r in data_rights.REGISTRY]
    assert order.index("provenance") < order.index("chat_statements")  # FK order
    assert (await data_rights.count_rows(db, PRIMARY_TEST_UUID))["chat_statements"] == 1
    await db.db.execute("PRAGMA defer_foreign_keys = ON")
    for rule in data_rights.REGISTRY:
        if rule.table in ("provenance", "clinical_record_audit", "clinical_records",
                          "chat_statements"):  # fmt: skip
            await db.db.execute(
                f"DELETE FROM {rule.table} WHERE {rule.erase_scope}", {"pid": PRIMARY_TEST_UUID}
            )
    await db.db.commit()
    counts = await data_rights.count_rows(db, PRIMARY_TEST_UUID)
    assert counts["chat_statements"] == 0 and counts["clinical_records"] == 0


def test_there_is_no_note_kind():
    assert "note" not in chat_store.KINDS
    assert "note" not in {c.code for c in vocab.domain("chat_statement_kind").codes}
    sql = (SRC.parent.parent / "migrations" / "148_chat_statements.sql").read_text()
    assert "'note'" not in sql


def test_store_map_and_vocabulary():
    assert store_map.TABLES["chat_statements"][0] == store_map.AUTHORITATIVE_DB
    assert "chat_statements" in store_map.TABLES["clinical_records"][1]
    assert "informant" in PROVENANCE_AGENT_ROLES
    assert vocab.domain("chat_statement_kind").label("lab_result", "en") == "Lab result"
    for name in ("chat_statement_status", "chat_confirmation_state", "chat_document_relation"):
        assert all(c.label_sk and c.label_en for c in vocab.domain(name).codes), name


def test_tidy_item_fields_are_the_contract():
    assert chat_store.item_fields() == (
        "kind", "code", "value_num", "value_text", "value_comparator", "unit_canonical",
        "effective_date", "date_precision", "date_source", "name_as_said", "said_span",
        "unit_as_said", "dose", "symptom", "external_id", "split_of", "unit_source",
    "composite_key", "composite_components",
    )  # fmt: skip
    assert set(chat_store.TEXT_FIELDS) <= set(chat_store.item_fields())
    assert date.fromisoformat(DAY).year >= 2027

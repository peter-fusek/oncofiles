"""#1388: a verify / correct made through MCP is an AI assistant acting for
the signed-in person, never "by a person". Synthetic data only."""

from __future__ import annotations

import json

import pytest

from oncofiles import fact_labels, source_refs
from oncofiles.curated import fact_review_journal as fj
from oncofiles.persistent_oauth import (
    _verified_caller_email,
    _verified_caller_is_admin,
    _verified_client_kind,
    _verified_patient_id,
)
from oncofiles.secrets_keys import caller_email_hash
from oncofiles.tools import clinical_facts
from oncofiles.tools import fact_review as fr
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_fact_review import CARER, COUNT_UNIT, _all, _Ctx, _lab, _row, _seed

PERSON = {"en": "verified by a person", "sk": "overené človekom"}


@pytest.fixture(autouse=True)
def _hash_key(monkeypatch):
    monkeypatch.setenv("AUDIT_EMAIL_HASH_SECRET", "test-audit-key")


@pytest.fixture
def caller():
    """A non-admin OAuth caller bound to the test patient, with an email."""
    tokens = (
        _verified_caller_is_admin.set(False),
        _verified_caller_email.set(CARER),
        _verified_patient_id.set(PRIMARY_TEST_UUID),
    )
    yield
    _verified_caller_is_admin.reset(tokens[0])
    _verified_caller_email.reset(tokens[1])
    _verified_patient_id.reset(tokens[2])


@pytest.fixture
def claude_client():
    token = _verified_client_kind.set("claude")
    yield
    _verified_client_kind.reset(token)


def _person_words(value) -> bool:
    text = json.dumps(value, ensure_ascii=False)
    return "by a person" in text or "človekom" in text


# ── the MCP channel ──


async def test_mcp_verify_records_the_assistant_and_client_kind(db, caller, claude_client):
    ids = await _seed(db)
    out = json.loads(await fr.verify_fact(_Ctx(db), ids["HGB"]))
    assert out["status"] == "verified"
    agent = f"assistant:claude:{caller_email_hash(CARER)}"
    row = await _row(db, ids["HGB"])
    assert row["verification"] == "verified" and row["updated_by"] == agent
    [prov] = await _all(db, "SELECT agent_user FROM provenance WHERE activity = 'verify'")
    assert prov["agent_user"] == agent
    [audit] = await _all(
        db, "SELECT changed_by FROM clinical_record_audit WHERE changed_fields = 'verification'"
    )
    assert audit["changed_by"] == agent
    [log] = await _all(db, "SELECT output_summary FROM activity_log WHERE tool_name='verify_fact'")
    summary = json.loads(log["output_summary"])
    assert summary["actor"] == "via_assistant" and summary["client_kind"] == "claude"
    assert CARER not in json.dumps([row, prov, audit, log])


async def test_mcp_correct_and_unverify_record_the_assistant(db, caller):
    ids = await _seed(db)
    await fr.correct_fact(_Ctx(db), ids["PLT"], reason="r", value_num=239.5)
    await fr.verify_fact(_Ctx(db), ids["HGB"])
    await fr.unverify_fact(_Ctx(db), ids["HGB"])
    agents = {r["updated_by"] for r in await _all(db, "SELECT updated_by FROM clinical_records "
                                                  "WHERE updated_by IS NOT NULL")}  # fmt: skip
    assert agents == {f"assistant:unknown:{caller_email_hash(CARER)}"}
    logs = await _all(db, "SELECT output_summary FROM activity_log")
    assert len(logs) == 3
    assert all(json.loads(r["output_summary"])["actor"] == "via_assistant" for r in logs)


async def test_mcp_review_label_is_never_by_a_person(db, caller, claude_client):
    ids = await _seed(db)
    await fr.verify_fact(_Ctx(db), ids["HGB"])
    await fr.correct_fact(_Ctx(db), ids["PLT"], reason="r", value_num=239.5)
    series = json.loads(await clinical_facts.fact_series(_Ctx(db), codes=["HGB", "PLT"]))
    detail = json.loads(await clinical_facts.document_detail(_Ctx(db), 4101))
    assert not _person_words(series) and not _person_words(detail)
    labels = {
        p["source_ref"]["verification_label"]["en"]
        for s in series["series"].values()
        for p in s["values"]
    }
    assert labels == {"confirmed via an AI assistant", "corrected via an AI assistant"}
    facts = detail["facts"]
    assert {f["source_ref"]["verification_label"]["sk"] for f in facts} == {
        "potvrdené cez AI asistenta", "opravené cez AI asistenta",
    }  # fmt: skip


def test_journal_by_carries_the_assistant_channel():
    hash64 = "0123456789abcdef" * 4
    assert fj.by_of(f"assistant:claude:{hash64}") == "asst-0123456789ab"
    assert fj.by_of("assistant:bearer:operator") == "asst-operator"
    assert fj.by_of("assistant:unknown:patient") == "asst-patient"
    assert fj.by_of("assistant:stdio:local") == "asst-local"
    assert fj.by_of("assistant:other:unkeyed") == "asst-unkeyed"
    assert fj.by_of(f"dashboard:{hash64}") == "dash-0123456789ab"
    # unchanged for the older agent values
    assert fj.by_of(f"user:{hash64}") == "0123456789ab"
    assert fj.by_of("mcp-bearer:operator") == "operator"
    for agent in (f"assistant:chatgpt:{hash64}", "assistant:bearer:operator",
                  f"dashboard:{hash64}"):  # fmt: skip
        entry = fj.make_entry("verified", {"code": "HGB", "value_num": 1.0, "unit": "g/l"},
                              fact_id="fact-uuid-0001", day="2027-03-09",
                              at="2027-03-10T10:00:00Z", by=fj.by_of(agent))  # fmt: skip
        assert entry is not None and fj.clean_entry(entry) == entry


# ── channel rules and labels ──


@pytest.mark.parametrize(
    ("agent", "channel"),
    [
        ("assistant:claude:" + "a" * 64, "assistant"),
        ("user:" + "a" * 64, "assistant"),  # written by the MCP tools before #1388
        ("mcp-bearer:operator", "assistant"),
        ("local", "assistant"),
        ("journal:abcdefabcdef", "assistant"),  # an old journal entry
        ("journal:asst-abcdefabcdef", "assistant"),
        ("journal:operator", "assistant"),
        ("dashboard:abcdefabcdef", "person"),
        ("journal:dash-abcdefabcdef", "person"),
        (None, None),
        ("", None),
        ("rule:test", None),
    ],
)
def test_review_channel(agent, channel):
    assert fact_labels.review_channel(agent) == channel


def test_labels_by_channel():
    vl = fact_labels.verification_label
    assert vl("verified", None, "dashboard:abc") == PERSON
    assert vl("corrected", None, "dashboard:abc")["en"] == "corrected by a person"
    assert vl("verified", "llm-lab-v1/m", "assistant:claude:x")["en"] == (
        "confirmed via an AI assistant"
    )
    assert vl("corrected", None, "user:abc")["sk"] == "opravené cez AI asistenta"
    # unknown channel: neutral, never "by a person"
    assert not _person_words([vl("verified", None), vl("corrected", None, "rule:x")])
    # the other states are unchanged
    assert vl("machine", None, "dashboard:abc")["en"] == "machine-verified"
    assert vl("unverified", None)["en"] == "unverified"


def test_label_row_and_source_ref_read_the_reviewer():
    row = fact_labels.label_row({"verification": "verified", "extracted_by": "rule:x",
                                 "updated_by": "assistant:chatgpt:abc"})  # fmt: skip
    assert row["verification_label"]["en"] == "confirmed via an AI assistant"
    ref = source_refs.build(None, document_id=1, verification="verified",
                            reviewed_by="dashboard:abc")  # fmt: skip
    assert ref["verification_label"] == PERSON


# ── old journal entries still restore ──


async def test_old_and_new_journal_entries_restore(db):
    day = "2031-07-23"
    hgb_value, plt_value = 117.3, 287.4
    ids = await _seed(
        db, facts=[_lab("HGB", hgb_value, day=day), _lab("PLT", plt_value, COUNT_UNIT, day=day)]
    )
    fids = await db.fact_ids_for_rows(patient_id=PRIMARY_TEST_UUID, row_ids=list(ids.values()))
    at = "2098-11-17T06:41:29Z"
    old = {"fact_id": fids[ids["HGB"]], "code": "HGB", "day": day, "action": "verified",
           "value_num": hgb_value, "unit": "g/l", "at": at, "by": "abcdefabcdef"}  # fmt: skip
    new = {"fact_id": fids[ids["PLT"]], "code": "PLT", "day": day, "action": "verified",
           "value_num": plt_value, "unit": COUNT_UNIT, "at": at,
           "by": "asst-abcdefabcdef"}  # fmt: skip
    assert fj.clean_entry(old) and fj.clean_entry(new)
    res = await db.apply_fact_review_journal(
        patient_id=PRIMARY_TEST_UUID, document_id=4101,
        journal=[fj.clean_entry(old), fj.clean_entry(new)],
    )  # fmt: skip
    assert res["verified"] == 2
    hgb, plt = await _row(db, ids["HGB"]), await _row(db, ids["PLT"])
    assert hgb["updated_by"] == "journal:abcdefabcdef"
    assert plt["updated_by"] == "journal:asst-abcdefabcdef"
    for r in (hgb, plt):
        label = fact_labels.verification_label(r["verification"], r["extracted_by"],
                                               r["updated_by"])  # fmt: skip
        assert label["en"] == "confirmed via an AI assistant"


@pytest.mark.parametrize(
    ("given", "stored"),
    [
        ("dashboard:abc", "caller:dashboard:abc"),
        ("journal:dash-abc", "caller:journal:dash-abc"),
        ("assistant:claude:x", "caller:assistant:claude:x"),
        ("local", "caller:local"),
        ("someone@example.test", "someone@example.test"),
        (None, None),
    ],
)
def test_untrusted_actor_cannot_claim_a_channel(given, stored):
    assert fact_labels.untrusted_actor(given) == stored
    if stored is not None and stored.startswith("caller:"):
        assert fact_labels.review_channel(stored) is None


async def test_update_tool_changed_by_cannot_claim_a_person(db, caller):
    from oncofiles.tools import clinical_records as cr

    out = json.loads(
        await cr.add_clinical_record(
            _Ctx(db),
            record_type="lab",
            param="Invented",
            value_num=4.2,
            unit="g/L",
            occurred_at="2027-03-04",
            source="mcp",
            created_by="dashboard:forged",
        )
    )
    rid = out["id"]
    await cr.update_clinical_record(
        _Ctx(db), record_id=rid, value_num=4.3, source="mcp", changed_by="dashboard:forged"
    )
    async with db.db.execute(
        "SELECT created_by, updated_by FROM clinical_records WHERE id = ?", (rid,)
    ) as cur:
        row = dict(await cur.fetchone())
    for value in row.values():
        assert fact_labels.review_channel(value) != fact_labels.CHANNEL_PERSON

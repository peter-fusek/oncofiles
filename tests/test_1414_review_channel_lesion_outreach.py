# ruff: noqa: F811  (pytest fixtures imported from test_1052_fact_review_journal)
"""#1414 (follow-up of #1388): ``confirm_lesion_link`` and the outreach tools
record the MCP channel like the fact review tools (``_review_agent``:
``assistant:<client kind>:<keyed hash | credential>``), and the read side
shows it through ``fact_labels.review_channel``. Older values (``user:…``,
``mcp-bearer:…``, ``local``, a bare journal hash) stay readable, still
restore, and read as ``assistant`` (MCP was the only path).

Synthetic data only: invented labels, institutions, example.test, dates 2027+.
"""

from __future__ import annotations

import json

import pytest

from oncofiles import lesion_links
from oncofiles import outreach as rules
from oncofiles.curated import fact_review_journal as fj
from oncofiles.persistent_oauth import _verified_client_kind
from oncofiles.secrets_keys import caller_email_hash
from oncofiles.tools import curated as tool
from oncofiles.tools import fact_review as fr
from oncofiles.tools import outreach as outreach_tools
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_1052_fact_review_journal import (  # noqa: F401  (fixtures)
    CARER,
    _Ctx,
    _fresh_db,
    _hash_key,
    _no_curated_state,
    caller,
    lab_env,
)
from tests.test_1102_lesion_links import _early, _late, _links
from tests.test_1108_lesion_link_journal import _active_reviews, _curated_doc, _link, _seed_pair
from tests.test_1175_outreach_crm import LEAD, MESSAGE
from tests.test_1175_outreach_crm import _Ctx as _OutreachCtx


@pytest.fixture
def claude_client():
    token = _verified_client_kind.set("claude")
    yield
    _verified_client_kind.reset(token)


def _assistant_agent() -> str:
    return f"assistant:claude:{caller_email_hash(CARER)}"


async def _decided_by(db) -> list[str]:
    async with db.db.execute(
        "SELECT decided_by FROM lesion_link_reviews WHERE patient_id = ? ORDER BY id",
        (PRIMARY_TEST_UUID,),
    ) as cur:
        return [r[0] for r in await cur.fetchall()]


# ── lesion link reviews ──────────────────────────────────────────────────


async def test_confirm_lesion_link_records_the_assistant(db, lab_env, caller, claude_client):
    d, _src, side = lab_env
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    await _seed_pair(db)
    link = await _link(db)
    assert "review_channel" not in link  # undecided: no channel
    out = json.loads(await fr.confirm_lesion_link(_Ctx(db), link["link_id"], True))
    assert out["status"] == "confirmed" and out["drive_journal"] == "written"
    assert out["link"]["review_channel"] == "assistant"
    assert await _decided_by(db) == [_assistant_agent()]
    ((entry,), _) = fj.read_lesion_journal(d.items[side]["content"].decode())
    assert entry["by"] == fj.by_of(_assistant_agent()) and entry["by"].startswith("asst-")
    assert CARER not in json.dumps(entry)
    again = await _link(db)
    assert again["status"] == "confirmed" and again["review_channel"] == "assistant"


async def test_a_rebuild_keeps_the_assistant_channel(db, lab_env, caller, claude_client):
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    await _seed_pair(db)
    link = await _link(db)
    await fr.confirm_lesion_link(_Ctx(db), link["link_id"], True)
    fresh = await _fresh_db()
    try:
        await tool.index_patient(fresh, PRIMARY_TEST_UUID)
        await _seed_pair(fresh)
        res = await fresh.apply_lesion_link_journal(patient_id=PRIMARY_TEST_UUID)
        assert res["restored"] == 1
        (by,) = await _decided_by(fresh)
        assert by.startswith("journal:asst-")
        again = await _link(fresh)
        assert again["status"] == "confirmed" and again["review_channel"] == "assistant"
    finally:
        await fresh.close()


@pytest.mark.parametrize("old_by", ["abcdefabcdef", "operator", "patient", "local", "unkeyed"])
async def test_an_old_journal_entry_still_restores_and_reads_as_assistant(
    db, lab_env, caller, old_by
):
    """An entry written before #1414 (bare hash or credential ``by``)."""
    _d, _src, side = lab_env
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    later_doc = await _seed_pair(db)
    link = await _link(db)
    await fr.confirm_lesion_link(_Ctx(db), link["link_id"], True)
    (row,) = await _active_reviews(db)
    entry = {"link_id": row["link_uuid"], "earlier_key": row["earlier_key"],
             "later_key": row["later_key"], "decision": "confirmed",
             "proposed_as": "candidate", "match_reason": row["match_reason"],
             "at": "2031-02-17T09:41:00Z", "by": old_by}  # fmt: skip
    assert fj.clean_lesion_entry(entry) is not None
    meta = {"curated": {"sidecar_id": side, "lesion_link_review": [entry]}}
    fresh = await _fresh_db()
    try:
        await tool.index_patient(fresh, PRIMARY_TEST_UUID)
        await _seed_pair(fresh)
        doc = await _curated_doc(fresh)
        await fresh.db.execute(
            "UPDATE documents SET structured_metadata = ? WHERE id = ?", (json.dumps(meta), doc)
        )
        await fresh.db.commit()
        res = await fresh.apply_lesion_link_journal(patient_id=PRIMARY_TEST_UUID)
        assert res["restored"] == 1
        assert await _decided_by(fresh) == [f"journal:{old_by}"]
        again = await _link(fresh)
        assert again["status"] == "confirmed" and again["review_channel"] == "assistant"
    finally:
        await fresh.close()
    assert later_doc


@pytest.mark.parametrize(
    ("decided_by", "channel"),
    [
        ("user:0123456789abcdef", "assistant"),  # pre-#1414 MCP rows
        ("mcp-bearer:operator", "assistant"),
        ("local", "assistant"),
        ("assistant:chatgpt:0123456789abcdef", "assistant"),
        ("journal:dash-0123456789ab", "person"),
        ("caller:dashboard:x", None),
        (None, None),
    ],
)
def test_resolve_takes_the_channel_of_the_decision_in_force(decided_by, channel):
    rows = [_early(), _late()]
    (lk,) = _links(rows).links
    review = {"id": 1, "link_uuid": lk.link_id, "decision": lesion_links.CONFIRMED,
              "decided_by": decided_by}  # fmt: skip
    resolved = _links(rows, [review])
    (got,) = resolved.links
    assert got.status == lesion_links.CONFIRMED and got.review_channel == channel
    assert got.view().get("review_channel") == channel
    assert "decided_by" not in json.dumps(got.view())


def test_an_undecided_link_has_no_channel():
    (lk,) = _links([_early(), _late()]).links
    assert lk.review_channel is None and "review_channel" not in lk.view()


# ── outreach ─────────────────────────────────────────────────────────────


async def _events(db) -> list[dict]:
    async with db.db.execute(
        "SELECT actor, actor_hash FROM outreach_events WHERE patient_id = ? ORDER BY id",
        (PRIMARY_TEST_UUID,),
    ) as cur:
        return [dict(r) for r in await cur.fetchall()]


async def test_outreach_records_the_assistant_even_when_labelled_dashboard(
    db, caller, claude_client
):
    ctx = _OutreachCtx(db)
    out = json.loads(await outreach_tools.outreach_upsert_lead(ctx, lead=LEAD, actor="dashboard"))
    assert out["status"] == "created"
    lead = out["lead"]
    assert lead["updated_via"] == "dashboard"  # the caller's own label, kept
    assert lead["updated_channel"] == "assistant"  # the verified channel
    msg = json.loads(await outreach_tools.outreach_add_message(
        ctx, lead_id=lead["id"], actor="chat",
        message=MESSAGE,
    ))  # fmt: skip
    assert msg["status"] == "created", msg
    assert msg["message"]["created_via"] == "chat"
    assert msg["message"]["created_channel"] == "assistant"
    events = await _events(db)
    assert [e["actor"] for e in events] == ["dashboard", "chat"]
    assert {e["actor_hash"] for e in events} == {_assistant_agent()}
    got = json.loads(await outreach_tools.outreach_get(ctx, lead["id"]))
    assert [e["channel"] for e in got["history"]] == ["assistant", "assistant"]
    assert all("actor_hash" not in e for e in got["history"])
    assert CARER not in json.dumps(got)


async def test_old_outreach_rows_read_as_assistant(db, caller):
    ctx = _OutreachCtx(db)
    lead = json.loads(await outreach_tools.outreach_upsert_lead(ctx, lead=LEAD))["lead"]
    # rows written before #1414 carried the old agent values
    await db.db.execute(
        "UPDATE outreach_events SET actor_hash = 'user:0123456789abcdef' WHERE patient_id = ?",
        (PRIMARY_TEST_UUID,),
    )
    await db.db.execute(
        "UPDATE outreach_leads SET updated_by = 'mcp-bearer:patient' WHERE patient_id = ?",
        (PRIMARY_TEST_UUID,),
    )
    await db.db.commit()
    got = json.loads(await outreach_tools.outreach_get(ctx, lead["id"]))
    assert got["lead"]["updated_channel"] == "assistant"
    assert [e["channel"] for e in got["history"]] == ["assistant"]


@pytest.mark.parametrize(
    ("agent", "channel"),
    [("local", "assistant"), ("dashboard:abc", "person"), ("caller:x", None), (None, None)],
)
def test_channel_of_follows_the_1388_rule(agent, channel):
    assert rules.channel_of(agent) == channel

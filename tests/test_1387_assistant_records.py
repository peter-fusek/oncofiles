"""Assistant-entered clinical records are never 'machine' (#1387). Synthetic data only.

``add_clinical_record`` / ``add_treatment_event`` are user tools: the agent
supplies every parameter. A row written through them is stored unverified,
labelled as entered by the assistant (``extracted_by = assistant:<client
kind>``, the kind from the verified token), and no reader shows it as
machine-verified, whatever ``source`` / ``created_by`` / ``metadata_json`` say.
"""

from __future__ import annotations

import json

import pytest

from oncofiles.database import Database
from oncofiles.fact_labels import method_of, verification_label
from oncofiles.models import ClinicalRecord
from oncofiles.persistent_oauth import _verified_client_kind
from oncofiles.tools import clinical_facts as cf
from oncofiles.tools import clinical_records as cr_tools
from oncofiles.tools import treatment as tr_tools
from tests.conftest import PRIMARY_TEST_UUID

MACHINE_LABEL = verification_label("machine", None)


class _Ctx:
    class _Req:
        def __init__(self, db):
            self.lifespan_context = {"db": db}

    def __init__(self, db):
        self.request_context = self._Req(db)


async def _row(db: Database, record_id: int) -> dict:
    async with db.db.execute(
        "SELECT verification, extracted_by, metadata_json, source, created_by "
        "FROM clinical_records WHERE id = ?",
        (record_id,),
    ) as cur:
        return dict(await cur.fetchone())


async def _add(db: Database, **kw) -> dict:
    args = {"record_type": "lab", "source": "manual", "param": "CEA", "value_num": 4.2,
            "unit": "ng/mL", "occurred_at": "2027-05-03"}  # fmt: skip
    args.update(kw)
    return json.loads(await cr_tools.add_clinical_record(_Ctx(db), **args))


def _walk(obj):
    """Every dict nested anywhere in a tool answer."""
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v)


def _never_machine(answer: dict) -> None:
    for d in _walk(answer):
        assert d.get("verification") != "machine", d
        assert d.get("verification_label") != MACHINE_LABEL, d


# ── write path ──


async def test_tool_insert_is_unverified_and_marked_as_assistant(db: Database):
    result = await _add(db)
    assert result["verification"] == "unverified"
    assert result["method"] == "assistant"
    row = await _row(db, result["id"])
    assert row["verification"] == "unverified"
    assert row["extracted_by"] == "assistant:unknown"  # no verified token in this test
    meta = json.loads(row["metadata_json"])
    assert meta == {"authored_by": "assistant", "client_kind": "unknown"}


async def test_client_kind_comes_from_the_verified_token(db: Database):
    token = _verified_client_kind.set("claude")
    try:
        result = await _add(db)
    finally:
        _verified_client_kind.reset(token)
    row = await _row(db, result["id"])
    assert row["extracted_by"] == "assistant:claude"
    assert json.loads(row["metadata_json"])["client_kind"] == "claude"


@pytest.mark.parametrize("source", ["machine", "curated-extract", "rule", "verified"])
async def test_caller_parameters_cannot_claim_machine_or_verified(db: Database, source):
    result = await _add(
        db,
        source=source,
        created_by="system",
        caller_identity="llm-lab-v12/model",
        metadata_json=json.dumps({"authored_by": "document", "client_kind": "rule",
                                  "verification": "machine", "note": "kept"}),
    )  # fmt: skip
    row = await _row(db, result["id"])
    assert row["verification"] == "unverified"
    assert row["extracted_by"] == "assistant:unknown"
    assert row["source"] == source and row["created_by"] == "system"  # kept as given
    meta = json.loads(row["metadata_json"])
    assert meta["authored_by"] == "assistant" and meta["client_kind"] == "unknown"
    assert meta["note"] == "kept"


async def test_non_object_metadata_is_kept_under_caller_metadata(db: Database):
    result = await _add(db, metadata_json="not json")
    meta = json.loads((await _row(db, result["id"]))["metadata_json"])
    assert meta["caller_metadata"] == "not json" and meta["authored_by"] == "assistant"


async def test_insert_helper_defaults_to_unverified(db: Database):
    stored = await db.insert_clinical_record(
        ClinicalRecord(patient_id=PRIMARY_TEST_UUID, record_type="lab", source="manual")
    )
    assert stored.verification == "unverified"
    with pytest.raises(ValueError):
        await db.insert_clinical_record(
            ClinicalRecord(
                patient_id=PRIMARY_TEST_UUID, record_type="lab", source="m", verification="x"
            )
        )


async def test_get_clinical_record_shows_the_state(db: Database):
    result = await _add(db)
    got = json.loads(await cr_tools.get_clinical_record(_Ctx(db), record_id=result["id"]))
    assert got["record"]["verification"] == "unverified"
    assert got["record"]["extracted_by"] == "assistant:unknown"


async def test_treatment_event_metadata_names_the_assistant(db: Database):
    token = _verified_client_kind.set("chatgpt")
    try:
        saved = json.loads(
            await tr_tools.add_treatment_event(
                _Ctx(db), event_date="2027-06-01", event_type="consult", title="Kontrola",
                metadata=json.dumps({"authored_by": "document", "room": "B2"}),
            )
        )  # fmt: skip
    finally:
        _verified_client_kind.reset(token)
    event = await db.get_treatment_event(saved["id"], patient_id=PRIMARY_TEST_UUID)
    meta = json.loads(event.metadata)
    assert meta == {"authored_by": "assistant", "client_kind": "chatgpt", "room": "B2"}


# ── read paths ──


def test_labels_never_say_machine_for_an_assistant_row():
    assert method_of("assistant:claude") == "assistant"
    for state in ("machine", "unverified"):
        label = verification_label(state, "assistant:claude")
        assert label != MACHINE_LABEL
        assert label["en"] == "entered by the assistant, not verified"
    # a review keeps its own label (#1388: neutral without a known channel,
    # "by a person" only for the dashboard channel)
    assert verification_label("verified", "assistant:claude")["en"] == "confirmed in a review"
    assert (
        verification_label("verified", "assistant:claude", "dashboard:abc")["en"]
        == "verified by a person"
    )


async def _coded_row(db: Database, **kw) -> int:
    result = await _add(db, **kw)
    # a code as a later coding step would set it, so the code-keyed readers see it
    await db.db.execute("UPDATE clinical_records SET code = 'CEA' WHERE id = ?", (result["id"],))
    await db.db.commit()
    return result["id"]


async def test_fact_series_and_feed_never_call_it_machine_verified(db: Database):
    await _coded_row(db, source="machine")
    ctx = _Ctx(db)
    series = json.loads(await cf.fact_series(ctx, codes=["CEA"]))
    cea = series["series"]["CEA"]
    assert cea["values"] == []  # an unverified value is never a plain point
    assert cea["stats"] is None
    assert len(cea["unverified"]) == 1
    point = cea["unverified"][0]
    assert point["method"] == "assistant"
    assert point["verification_label"]["en"] == "entered by the assistant, not verified"
    _never_machine(series)

    feed = json.loads(await cf.dashboard_feed(ctx))
    facts = [f for f in feed["facts"] if f.get("code") == "CEA"]
    assert len(facts) == 1
    assert facts[0]["verification"] == "unverified"
    assert facts[0]["method"] == "assistant"
    _never_machine(feed)


async def test_timeline_labels_it_as_assistant(db: Database):
    await _add(db, record_type="biomarker", param="KRAS", value_num=None, value_text="G12S",
               unit=None)  # fmt: skip
    tl = json.loads(await cf.timeline(_Ctx(db)))
    # #1554: never a timeline row; listed apart in entered_by_assistant
    assert not [r for r in tl["rows"] if r.get("entity") == "fact"]
    rows = tl["entered_by_assistant"]["rows"]
    assert rows
    for r in rows:
        assert r["method"] == "assistant"
        assert r["verification"] == "unverified"
    _never_machine(tl)


async def test_rule_machinery_never_sees_assistant_rows(db: Database):
    await _coded_row(db)
    rows = await db.fact_verification_rows(patient_id=PRIMARY_TEST_UUID)
    assert rows == []  # no corroboration, no unverified metric, no re-OCR selection

"""Outreach triggers, phase 2 (#1175): read-time signals, never sent.

Locks: a new document naming the lead's institution flags the lead (after
its anchor only, never for a closed lead, never another place's document);
a ``state`` trigger lead is flagged by a treatment / condition / imaging
change after the anchor; signals carry kind, date and ids only; ``outreach_due``
lists flagged leads apart from due ones; ``outreach_summary`` counts them.
Everything is invented (institutions, dates 2031+)."""

from __future__ import annotations

import json

from oncofiles import outreach_signals as sig
from oncofiles.tools import outreach as tools
from tests.conftest import PRIMARY_TEST_UUID
from tests.helpers import make_doc
from tests.test_1175_outreach_crm import LEAD, _create, admin, env  # noqa: F401

PLACE = LEAD["institution"]
PLACE_TOKEN = "".join(w.capitalize() for w in PLACE.split())
LATER = "2099-01-15T09:30:00Z"  # after any lead created while the test runs


def _lead(**over) -> dict:
    base = {"id": 1, "stage": "sent_waiting", "institution": PLACE,
            "stage_at": "2031-03-01T10:00:00Z", "trigger_type": None}  # fmt: skip
    base.update(over)
    return base


# ── pure rules ──


def test_a_document_after_the_anchor_naming_the_place_is_a_signal():
    docs = [
        {"id": 7, "institution": PLACE_TOKEN, "category": "report",
         "created_at": "2031-03-05 08:00:00"},
        {"id": 8, "institution": PLACE_TOKEN, "category": "labs",
         "created_at": "2031-02-20 08:00:00"},  # before the anchor
        {"id": 9, "institution": "OtherInventedClinic", "category": "report",
         "created_at": "2031-03-06 08:00:00"},  # another place
    ]  # fmt: skip
    found = sig.document_signals(_lead(), docs)
    assert found == [{"type": "document", "document_id": 7, "date": "2031-03-05",
                      "category": "report"}]  # fmt: skip


def test_a_lead_without_an_institution_or_anchor_gets_no_document_signal():
    docs = [{"id": 7, "institution": PLACE_TOKEN, "created_at": "2031-03-05"}]
    assert sig.document_signals(_lead(institution=None), docs) == []
    assert sig.document_signals(_lead(stage_at=None, updated_at=None, created_at=None), docs) == []


def test_state_trigger_needs_a_state_lead_and_a_later_record_change():
    rows = [
        {"kind": "treatment", "at": "2031-03-04", "source_document_id": 11},
        {"kind": "lab", "at": "2031-03-04", "source_document_id": 12},  # not a state kind
        {"kind": "imaging", "at": "2031-02-01", "source_document_id": 13},  # before
    ]
    assert sig.state_signals(_lead(), rows) == []  # not waiting on a state trigger
    found = sig.state_signals(_lead(trigger_type="state"), rows)
    assert found == [{"type": "state", "kind": "treatment", "date": "2031-03-04",
                      "document_id": 11}]  # fmt: skip


def test_signals_never_carry_values_or_text():
    allowed = {"type", "document_id", "date", "category", "kind"}
    docs = [{"id": 7, "institution": PLACE_TOKEN, "category": "report", "title": "x",
             "created_at": "2031-03-05"}]  # fmt: skip
    rows = [{"kind": "imaging", "at": "2031-03-04", "source_document_id": 11,
             "title": "secret", "value": "9"}]  # fmt: skip
    for s in sig.document_signals(_lead(), docs) + sig.state_signals(
        _lead(trigger_type="state"), rows
    ):
        assert set(s) <= allowed


# ── through the tools ──


async def _doc(box, n: int, institution: str) -> int:
    doc = await box.db.insert_document(
        make_doc(file_id=f"t:outreach-sig-{n}", filename=f"d{n}.pdf", institution=institution),
        patient_id=PRIMARY_TEST_UUID,
    )
    await box.db.db.execute("UPDATE documents SET created_at = ? WHERE id = ?", (LATER, doc.id))
    await box.db.db.commit()
    return doc.id


async def test_due_lists_a_flagged_lead_and_summary_counts_it(env):  # noqa: F811
    lead = await _create(env, next_step_date="2099-12-31")  # not due
    mine = await _doc(env, 1, PLACE_TOKEN)
    await _doc(env, 2, "OtherInventedClinic")
    due = json.loads(await tools.outreach_due(env.ctx))
    assert due["count"] == 0 and due["flagged_count"] == 1
    (flagged,) = due["flagged"]
    assert flagged["id"] == lead["id"]
    assert [s["document_id"] for s in flagged["signals"]] == [mine]
    summary = json.loads(await tools.outreach_summary(env.ctx))
    assert summary["flagged"] == 1
    (row,) = summary["leads"]
    assert row["signals"][0]["type"] == "document"


async def test_a_closed_lead_is_never_flagged(env):  # noqa: F811
    lead = await _create(env)
    await tools.outreach_set_stage(
        env.ctx, lead_id=lead["id"], stage="closed", close_reason="Not a fit",
        expected_version=lead["version"],
    )  # fmt: skip
    await _doc(env, 3, PLACE_TOKEN)
    due = json.loads(await tools.outreach_due(env.ctx))
    assert due["flagged_count"] == 0

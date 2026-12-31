"""Care workspace, area one: agent rules (#1496).

Locks: patient scope (an admin must name the patient, a foreign patient is
denied, a foreign rule is never reached), optimistic locking, the all-or-nothing
idempotent import, archive instead of delete, the privacy refusals (birth
number, date of birth), the event trail with field names only, the viewer
surface (read yes, write no) and the user surface. Everything is invented.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from oncofiles import care_workspace as rules
from oncofiles.database import Database
from oncofiles.persistent_oauth import _verified_caller_is_admin
from oncofiles.sharing import VIEWER_TOOLS
from oncofiles.tool_surface import USER_TOOL_TITLES, USER_TOOLS
from oncofiles.tools import care_workspace as tools
from tests.conftest import PRIMARY_TEST_UUID

OTHER_UUID = "00000000-0000-4000-8000-000000000003"
OTHER_SLUG = "other-rules-test"


class _Ctx:
    session_id = None

    class _Req:
        def __init__(self, db):
            self.lifespan_context = {"db": db}

    def __init__(self, db):
        self.request_context = self._Req(db)


@pytest.fixture
async def env(db: Database):
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) "
        "VALUES (?, ?, ?, ?)",
        (OTHER_UUID, OTHER_SLUG, "Other Invented", "other@example.test"),
    )
    await db.db.commit()
    return SimpleNamespace(db=db, ctx=_Ctx(db))


def _j(raw: str) -> dict:
    return json.loads(raw)


RULE = {
    "external_id": "r.tone-01",
    "section": "Tón",
    "order": 1,
    "title": "Krátko a vecne",
    "text": "Odpovedaj stručne, vždy s odkazom na zdrojový dokument.",
    "valid_from": "2028-01-10",
}


async def test_create_read_update_and_conflict(env):
    made = _j(await tools.agent_rules_upsert(env.ctx, item=RULE))
    assert made["created"] and made["rule"]["version"] == 1
    assert made["rule"]["external_id"] == "r.tone-01" and made["rule"]["order"] == 1
    listed = _j(await tools.agent_rules(env.ctx))
    # written by an assistant: proposed until the caregiver confirms it
    assert listed["count"] == 0 and listed["proposed"][0]["text"] == RULE["text"]
    # an update needs the version read
    need = _j(await tools.agent_rules_upsert(env.ctx, item={**RULE, "title": "Nový"}))
    assert need == {"error": "expected_version_required", "current_version": 1}
    stale = _j(await tools.agent_rules_upsert(env.ctx, item={"external_id": "r.tone-01",
                                                              "title": "Nový"},
                                              expected_version=7))  # fmt: skip
    assert stale == {"error": "conflict", "current_version": 1}
    done = _j(await tools.agent_rules_upsert(
        env.ctx, item={"external_id": "r.tone-01", "title": "Nový"}, expected_version=1
    ))  # fmt: skip
    assert done["updated"] and done["rule"]["version"] == 2 and done["rule"]["title"] == "Nový"
    assert done["rule"]["text"] == RULE["text"]  # only the given field changed
    events = await env.db.care_events(
        patient_id=PRIMARY_TEST_UUID, area="agent_rules", item_id=done["rule"]["id"]
    )
    assert [e["action"] for e in events] == ["created", "updated"]
    assert events[-1]["fields"] == ["title"]  # names only, never values
    assert "Nový" not in json.dumps(events)


async def test_archive_needs_a_reason_and_nothing_is_deleted(env):
    _j(await tools.agent_rules_upsert(env.ctx, item=RULE))
    no_reason = _j(await tools.agent_rules_upsert(
        env.ctx, item={"external_id": "r.tone-01", "status": "archived"}, expected_version=1
    ))  # fmt: skip
    assert no_reason == {"error": "missing_field", "field": "archive_reason"}
    gone = _j(await tools.agent_rules_upsert(
        env.ctx, item={"external_id": "r.tone-01", "status": "archived",
                       "archive_reason": "nahradené"}, expected_version=1,
    ))  # fmt: skip
    assert gone["rule"]["status"] == "archived"
    assert _j(await tools.agent_rules(env.ctx))["count"] == 0
    # a rule nobody confirmed is never a rule, archived or not: the caregiver sees it apart
    archived = _j(await tools.agent_rules(env.ctx, include_archived=True))
    assert archived["count"] == 0 and len(archived["dismissed"]) == 1
    events = await env.db.care_events(
        patient_id=PRIMARY_TEST_UUID, area="agent_rules", item_id=gone["rule"]["id"]
    )
    assert events[-1]["action"] == "archived"


async def test_import_is_all_or_nothing_and_idempotent(env):
    items = [RULE, {**RULE, "external_id": "r.src-02", "order": 2, "text": "Uvádzaj stranu."}]
    dry = _j(await tools.agent_rules_import(env.ctx, items=items))
    assert dry == {"dry_run": True, "would_create": len(items), "skipped_existing": 0}
    assert _j(await tools.agent_rules(env.ctx))["count"] == 0  # a dry run writes nothing
    real = _j(await tools.agent_rules_import(env.ctx, items=items, dry_run=False))
    assert real["created"] == len(items)
    again = _j(await tools.agent_rules_import(env.ctx, items=items, dry_run=False))
    assert again == {"dry_run": False, "created": 0, "skipped_existing": len(items)}
    bad = [{**RULE, "external_id": "r.new-03"}, {"external_id": "R UPPER", "text": "x"}]
    refused = _j(await tools.agent_rules_import(env.ctx, items=bad, dry_run=False))
    assert refused["error"] == "invalid_value" and refused["index"] == 1
    assert len(_j(await tools.agent_rules(env.ctx))["proposed"]) == len(items)  # nothing written
    twice = _j(await tools.agent_rules_import(env.ctx, items=[RULE, RULE]))
    assert twice["error"] == "duplicate"
    too_many = [{**RULE, "external_id": f"r.{n}"} for n in range(rules.IMPORT_MAX_ITEMS + 1)]
    assert _j(await tools.agent_rules_import(env.ctx, items=too_many))["error"] == "too_many"


@pytest.mark.parametrize(
    ("item", "code"),
    [
        ({**RULE, "text": "Pacient 650315/1234 má kontrolu."}, "birth_number"),
        ({**RULE, "text": "Dátum narodenia: 15.3.1965"}, "birth_date_text"),
        ({**RULE, "date_of_birth": "1965-03-15"}, "birth_date_field"),
        ({**RULE, "colour": "red"}, "unknown_field"),
        ({**RULE, "text": "x" * (rules.LONG_TEXT_MAX + 1)}, "too_long"),
        ({**RULE, "external_id": "Rule-01"}, "invalid_value"),  # upper case is refused
        ({key: v for key, v in RULE.items() if key != "text"}, "missing_field"),
    ],
)
async def test_privacy_and_shape_refusals(env, item, code):
    out = _j(await tools.agent_rules_upsert(env.ctx, item=item))
    assert out["error"] == code
    assert _j(await tools.agent_rules(env.ctx))["count"] == 0


async def test_patient_scope(env):
    token = _verified_caller_is_admin.set(True)
    try:
        with pytest.raises(ValueError, match="patient_slug"):
            await tools.agent_rules(env.ctx)  # an admin must name the patient
        _j(await tools.agent_rules_upsert(env.ctx, item=RULE, patient_slug=OTHER_SLUG))
    finally:
        _verified_caller_is_admin.reset(token)
    with pytest.raises(ValueError, match="access denied"):
        await tools.agent_rules(env.ctx, patient_slug=OTHER_SLUG)
    # the bound patient never sees the other patient's rule, and its own
    # external id space is separate
    assert _j(await tools.agent_rules(env.ctx))["count"] == 0
    own = _j(await tools.agent_rules_upsert(env.ctx, item=RULE))
    assert own["created"]


def test_surfaces():
    for name in ("agent_rules", "agent_rules_import", "agent_rules_upsert"):
        assert name in USER_TOOLS and USER_TOOL_TITLES[name]
    assert "agent_rules" in VIEWER_TOOLS  # readable by every connection of the patient
    assert not {"agent_rules_import", "agent_rules_upsert"} & VIEWER_TOOLS  # caregiver only
    assert tools.CARE_WRITE_TOOLS.isdisjoint(VIEWER_TOOLS)

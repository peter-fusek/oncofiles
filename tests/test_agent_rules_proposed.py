"""A rule an assistant writes is only proposed until the caregiver confirms it.

Locks: the migration marks earlier rules confirmed; a rule created through
the MCP tools is not among ``rules``; a new text un-confirms, a new order
does not; a viewer never sees proposed rules; the dashboard routes (confirm,
dismiss, conflict, the one 404, read-only callers, cross-origin); the other
care areas answer as before; the card's markup and script. Invented data.
"""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.responses import JSONResponse

from oncofiles import agent_rules_card, data_rights, demo_dashboard, server
from oncofiles import care_workspace as rules
from oncofiles.database import Database
from oncofiles.human_only import HUMAN_ONLY_BY_CODE
from oncofiles.persistent_oauth import _verified_viewer_grants
from oncofiles.tools import care_workspace as tools
from tests.helpers import PRIMARY_TEST_UUID

A_UUID = PRIMARY_TEST_UUID
B_UUID = "00000000-0000-4000-8000-00000000a157"
A_EMAIL = "carer-rules-a@example.test"
B_EMAIL = "carer-rules-b@example.test"
ADMIN_EMAIL = "admin-rules@example.test"
SRC = Path(server.__file__).parent
MIGRATION = SRC.parent.parent / "migrations" / "157_agent_rules_confirmed.sql"
RULE = {
    "external_id": "r.tone-01",
    "section": "Tone",
    "order": 1,
    "title": "Short answers",
    "text": "Answer briefly and name the source document.",
    "valid_from": "2028-01-10",
}


class _Ctx:
    session_id = None

    class _Req:
        def __init__(self, db):
            self.lifespan_context = {"db": db}

    def __init__(self, db):
        self.request_context = self._Req(db)


@pytest.fixture
async def env(db: Database, monkeypatch):
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", "synthetic-bearer-rules")
    await db.db.execute(
        "UPDATE patients SET slug = ?, caregiver_email = ? WHERE patient_id = ?",
        ("rules-a", A_EMAIL, A_UUID),
    )
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) "
        "VALUES (?, ?, ?, ?)",
        (B_UUID, "rules-b", "Bea Invented", B_EMAIL),
    )
    await db.db.commit()
    return SimpleNamespace(db=db, ctx=_Ctx(db))


def _j(raw) -> dict:
    return json.loads(raw)


async def _make(env, **over) -> dict:
    return _j(await tools.agent_rules_upsert(env.ctx, item={**RULE, **over}))["rule"]


async def _row(db, rule_id: int) -> dict:
    return await db.care_by_id(area="agent_rules", patient_id=A_UUID, item_id=rule_id)


# ── migration ────────────────────────────────────────────────────────────


async def test_the_migration_marks_earlier_rules_confirmed(env):
    db = env.db
    await db.db.execute(
        "INSERT INTO agent_rules (patient_id, external_id, rule_text, status, updated_by, "
        "updated_via, updated_at) VALUES (?, 'r.old', 'Old rule.', 'active', 'x', 'agent', "
        "'2027-02-03T04:05:06Z')",
        (A_UUID,),
    )
    statements = [s for s in MIGRATION.read_text().split(";") if "UPDATE agent_rules" in s]
    assert len(statements) == 1
    await db.db.execute(statements[0])
    await db.db.commit()
    (row,) = await db.care_rows(area="agent_rules", patient_id=A_UUID)
    assert row["confirmed_at"] == "2027-02-03T04:05:06Z" and row["confirmed_by"] == "migration-157"
    text = MIGRATION.read_text()
    assert "DROP" not in text and "DELETE" not in text and text.count("ALTER TABLE") == 2


def test_the_confirming_agent_is_never_exported():
    assert data_rights.is_secret_column("confirmed_by")
    assert not data_rights.is_secret_column("confirmed_at")


# ── the MCP tools ────────────────────────────────────────────────────────


async def test_a_rule_written_through_mcp_is_proposed(env):
    made = await _make(env)
    assert made["confirmed"] is False and made["confirmed_at"] is None
    out = _j(await tools.agent_rules(env.ctx))
    assert out["rules"] == [] and out["count"] == 0
    assert [r["id"] for r in out["proposed"]] == [made["id"]]
    assert out["proposed"][0]["confirmed"] is False
    assert out["proposed_note"] == rules.PROPOSED_NOTE


async def test_an_import_is_proposed_too(env):
    await tools.agent_rules_import(env.ctx, items=[RULE], dry_run=False)
    out = _j(await tools.agent_rules(env.ctx))
    assert out["count"] == 0 and len(out["proposed"]) == 1


async def test_no_item_field_can_confirm(env):
    for field in ("confirmed", "confirmed_at", "confirmed_by"):
        out = _j(await tools.agent_rules_upsert(env.ctx, item={**RULE, field: "2027-01-01"}))
        assert out["error"] == "unknown_field", field


async def test_a_confirmed_rule_is_in_force_and_carries_no_note(env):
    made = await _make(env)
    assert await env.db.care_confirm_rule(
        patient_id=A_UUID, item_id=made["id"], expected_version=1, actor_hash="dashboard:abc"
    )
    out = _j(await tools.agent_rules(env.ctx))
    assert out["count"] == 1 and out["rules"][0]["confirmed"] is True
    assert "proposed" not in out and "proposed_note" not in out


@pytest.mark.parametrize(
    ("change", "stays"),
    [
        ({"order": 5}, True),
        ({"text": "Another wording."}, False),
        ({"title": "Another title"}, False),
        ({"section": "Sources"}, False),
        ({"valid_from": "2028-02-01"}, False),
        ({"status": "archived", "archive_reason": "replaced"}, True),
    ],
)
async def test_only_a_new_text_un_confirms(env, change, stays):
    made = await _make(env)
    await env.db.care_confirm_rule(
        patient_id=A_UUID, item_id=made["id"], expected_version=1, actor_hash="dashboard:abc"
    )
    done = _j(await tools.agent_rules_upsert(
        env.ctx, item={"external_id": RULE["external_id"], **change}, expected_version=1
    ))  # fmt: skip
    assert done["updated"] and done["rule"]["confirmed"] is stays
    row = await _row(env.db, made["id"])
    assert bool(row["confirmed_by"]) is stays


async def test_an_unchanged_upsert_keeps_the_confirmation(env):
    made = await _make(env)
    await env.db.care_confirm_rule(
        patient_id=A_UUID, item_id=made["id"], expected_version=1, actor_hash="dashboard:abc"
    )
    same = _j(await tools.agent_rules_upsert(env.ctx, item=RULE, expected_version=1))
    assert same["updated"] is False and same["rule"]["confirmed"] is True


async def test_a_viewer_and_a_read_only_key_see_no_proposed_rule(env):
    await _make(env)
    rows = await env.db.care_rows(area="agent_rules", patient_id=A_UUID, statuses=("active",))
    assert tools._caregiver_view(A_UUID)
    assert "proposed" in tools.rules_answer(rows, caregiver=True)
    token = _verified_viewer_grants.set(((A_UUID, 1),))
    try:
        assert not tools._caregiver_view(A_UUID)
    finally:
        _verified_viewer_grants.reset(token)
    with patch("oncofiles.persistent_oauth.builder_key_for_caller", return_value=object()):
        assert not tools._caregiver_view(A_UUID)
    assert tools.rules_answer(rows, caregiver=False) == {"rules": [], "count": 0}
    source = (SRC / "tools" / "care_workspace.py").read_text()
    assert "rules_answer(rows, caregiver=_caregiver_view(pid))" in source


async def test_the_other_areas_answer_as_before(env):
    made = _j(await tools.doctor_questions_upsert(
        env.ctx, item={"external_id": "q.one", "question": "When is the next scan?"}
    ))  # fmt: skip
    assert made["created"] and "confirmed" not in made["question"]
    out = _j(await tools.doctor_questions_summary(env.ctx))
    assert "proposed" not in out and "proposed_note" not in out
    assert set(rules.AREA_COLUMNS["doctor_questions"]) == set(rules.QUESTION_COLUMNS)


# ── the dashboard routes ─────────────────────────────────────────────────


def _request(db, patient_id=None, *, body=None, headers=None) -> MagicMock:
    request = MagicMock()
    request.query_params = {"patient_id": patient_id} if patient_id is not None else {}
    request.path_params = {}
    request.headers = {"authorization": "Bearer session:synthetic", **(headers or {})}
    request.app.state.fastmcp_server._lifespan_result = {"db": db, "files": None}
    request.json = AsyncMock(return_value=body if body is not None else {})
    return request


@contextmanager
def _caller(email, *, bearer=False, admin=False):
    unauthorized = JSONResponse({"error": "unauthorized"}, status_code=401)
    with (
        patch.object(server, "_get_dashboard_email", return_value=email),
        patch.object(server, "_check_bearer", return_value=None if bearer else unauthorized),
        patch.object(server, "_is_admin_email", return_value=admin),
    ):
        yield


async def _get(db, patient_id, **who):
    with _caller(**who):
        return await server.api_agent_rules(_request(db, patient_id))


async def _post(db, body, *, headers=None, **who):
    with _caller(**who):
        return await server.api_agent_rules_decide(_request(db, body=body, headers=headers))


def _body(rule, action="confirm", **over) -> dict:
    return {"patient_id": "rules-a", "rule_id": rule["id"], "expected_version": rule["version"],
            "action": action, **over}  # fmt: skip


async def _log(db) -> list[dict]:
    async with db.db.execute(
        "SELECT input_summary, output_summary FROM activity_log "
        "WHERE tool_name = 'agent_rule_decide' ORDER BY id"
    ) as cur:
        return [dict(r) for r in await cur.fetchall()]


async def test_the_caregiver_reads_proposed_and_confirmed_apart(env):
    made = await _make(env)
    resp = await _get(env.db, "rules-a", email=A_EMAIL)
    out = _j(resp.body)
    assert resp.status_code == 200 and resp.headers["cache-control"] == "no-store"
    (shown,) = out["proposed"]
    assert out["rules"] == [] and shown["id"] == made["id"]
    assert shown["text"] == RULE["text"] and shown["version"] == made["version"]


async def test_only_the_caregiver_gets_the_card(env):
    await _make(env)
    assert (await _get(env.db, "rules-a", email=None)).status_code == 401
    foreign = await _get(env.db, "rules-a", email=B_EMAIL)
    unknown = await _get(env.db, "no-such-patient", email=B_EMAIL)
    assert foreign.status_code == unknown.status_code == 404 and foreign.body == unknown.body
    admin = await _get(env.db, "rules-a", email=ADMIN_EMAIL, admin=True)
    operator = await _get(env.db, "rules-a", email=None, bearer=True)
    assert admin.status_code == operator.status_code == 403
    assert _j(admin.body)["error"] == "read_only"


def test_a_viewer_never_gets_the_routes():
    from oncofiles import sharing

    assert not any("agent-rules" in r for r in sharing.VIEWER_DASHBOARD_ROUTES)


async def test_confirm_puts_the_rule_in_force(env):
    made = await _make(env)
    resp = await _post(env.db, _body(made), email=A_EMAIL)
    assert resp.status_code == 200 and _j(resp.body) == {"status": "confirmed"}
    row = await _row(env.db, made["id"])
    assert row["confirmed_at"] and row["confirmed_by"].startswith("dashboard:")
    assert "@" not in row["confirmed_by"] and row["version"] == 1  # the text did not change
    events = await env.db.care_events(patient_id=A_UUID, area="agent_rules", item_id=made["id"])
    assert [(e["action"], e["actor"], e["fields"]) for e in events][-1] == (
        "updated", "dashboard", ["confirmed_at"],
    )  # fmt: skip
    assert _j(await tools.agent_rules(env.ctx))["count"] == 1
    again = await _post(env.db, _body(made), email=A_EMAIL)
    assert _j(again.body) == {"status": "already"}
    (first, second) = await _log(env.db)
    assert _j(first["input_summary"]) == {"rule_id": made["id"], "action": "confirm"}
    assert _j(second["output_summary"]) == {"status": "already"}
    assert RULE["text"] not in json.dumps(await _log(env.db))


async def test_dismiss_archives_and_deletes_nothing(env):
    made = await _make(env)
    resp = await _post(env.db, _body(made, "dismiss"), email=A_EMAIL)
    assert _j(resp.body) == {"status": "dismissed"}
    row = await _row(env.db, made["id"])
    assert row["status"] == "archived" and row["archive_reason"] == rules.DISMISS_REASON
    assert row["confirmed_at"] is None and row["rule_text"] == RULE["text"]
    out = _j(await tools.agent_rules(env.ctx))
    assert out == {"rules": [], "count": 0}
    late = await _post(env.db, _body({**made, "version": 2}), email=A_EMAIL)
    assert _j(late.body) == {"status": "already"}  # an archived rule is never confirmed
    assert (await _row(env.db, made["id"]))["confirmed_at"] is None


async def test_another_version_is_a_conflict_and_writes_nothing(env):
    made = await _make(env)
    await tools.agent_rules_upsert(
        env.ctx, item={"external_id": RULE["external_id"], "text": "Changed meanwhile."},
        expected_version=1,
    )  # fmt: skip
    resp = await _post(env.db, _body(made), email=A_EMAIL)
    assert resp.status_code == 409 and _j(resp.body) == {"error": "conflict", "current_version": 2}
    assert (await _row(env.db, made["id"]))["confirmed_at"] is None
    assert await _log(env.db) == []


async def test_foreign_and_unknown_ids_are_the_one_404(env):
    made = await _make(env)
    unknown = await _post(env.db, _body({**made, "id": 999_999}), email=A_EMAIL)
    cross = await _post(env.db, {**_body(made), "patient_id": "rules-b"}, email=B_EMAIL)
    foreign = await _post(env.db, _body(made), email=B_EMAIL)
    assert unknown.status_code == cross.status_code == foreign.status_code == 404
    assert unknown.body == cross.body == foreign.body
    assert (await _row(env.db, made["id"]))["confirmed_at"] is None


async def test_read_only_callers_and_other_origins_are_refused(env):
    made = await _make(env)
    admin = await _post(env.db, _body(made), email=ADMIN_EMAIL, admin=True)
    operator = await _post(env.db, _body(made), email=None, bearer=True,
                           headers={"authorization": "Bearer synthetic-operator"})  # fmt: skip
    assert admin.status_code == operator.status_code == 403
    assert _j(admin.body)["error"] == _j(operator.body)["error"] == "read_only"
    cross = await _post(env.db, _body(made), email=A_EMAIL,
                        headers={"origin": "https://evil.example", "host": "x.test"})  # fmt: skip
    assert cross.status_code == 403
    assert (await _post(env.db, _body(made), email=None)).status_code == 401
    assert (await _row(env.db, made["id"]))["confirmed_at"] is None


@pytest.mark.parametrize(
    "over",
    [{"action": "approve"}, {"action": None}, {"rule_id": "1"}, {"rule_id": True},
     {"expected_version": 0}, {"expected_version": None}],
)  # fmt: skip
async def test_malformed_bodies_are_400(env, over):
    made = await _make(env)
    resp = await _post(env.db, _body(made, **over), email=A_EMAIL)
    assert resp.status_code == 400 and _j(resp.body) == {"error": "bad_request"}


# ── only a person confirms ───────────────────────────────────────────────


def test_no_mcp_tool_can_confirm():
    action = HUMAN_ONLY_BY_CODE["confirm_assistant_rule"]
    assert action.routes == ("POST /api/agent-rules/decide",)
    assert action.completers == (".care_confirm_rule",)
    assert "care_confirm_rule" not in (SRC / "tools" / "care_workspace.py").read_text()
    assert agent_rules_card.ACTIONS == ("confirm", "dismiss")


# ── the card ─────────────────────────────────────────────────────────────


def _js_block() -> str:
    js = (SRC / "dashboard.js").read_text()
    return js[js.index("// ── Assistant rules to confirm") : js.index("function hfItem(")]


def test_the_card_has_both_languages_and_is_hidden_by_default():
    html = (SRC / "dashboard.html").read_text()
    card = html[html.index('id="rules-card"') - 40 : html.index("<!-- #1173: sharing offers")]
    assert 'id="rules-card" hidden' in card
    for tag in re.findall(r"<(?:h3|p)[^>]*>", card):
        if "data-sk" in tag or "role=" not in tag:
            assert "data-sk=" in tag and "data-en=" in tag, tag
    assert "onclick" not in card and "style=" not in card


def test_the_script_writes_text_only_and_arms_both_buttons():
    block = _js_block()
    assert "innerHTML" not in block and "armButton(btn)" in block
    assert "confirmAgentRule|" in block and "dismissAgentRule|" in block
    assert "isAdminMode || isSharedMode" in block
    js = (SRC / "dashboard.js").read_text()
    for name in ("confirmAgentRule", "dismissAgentRule"):
        assert js.count(f"{name}: 1") >= 2, name  # ACTIONS and DEMO_BLOCKED_ACTIONS
    assert "if (path === '/api/agent-rules') return d.agent_rules;" in js


async def test_the_demo_twin_has_the_real_shape(env):
    real = _j((await _get(env.db, "rules-a", email=A_EMAIL)).body)
    assert demo_dashboard.build([], "0.0.0")["agent_rules"] == {"rules": [], "proposed": []}
    assert real == {"rules": [], "proposed": []}


# ── a confirmation covers one wording of a live rule ────────────────────


def test_a_content_change_always_clears_the_confirmation():
    """Also when the row read earlier was not confirmed yet: a confirmation
    can land between that read and the write."""
    stale = {"rule_text": "Old wording.", "status": "active", "confirmed_at": None}
    out = rules.finish_rule(stale, {"rule_text": "New wording."})
    assert out["confirmed_at"] is None and out["confirmed_by"] is None
    assert "confirmed_at" not in rules.finish_rule(stale, {"sort_order": 3})


async def test_a_revived_rule_must_be_confirmed_again(env):
    made = await _make(env)
    await env.db.care_confirm_rule(
        patient_id=A_UUID, item_id=made["id"], expected_version=1, actor_hash="dashboard:abc"
    )
    ident = {"external_id": RULE["external_id"]}
    archived = _j(await tools.agent_rules_upsert(
        env.ctx, item={**ident, "status": "archived", "archive_reason": "replaced"},
        expected_version=1,
    ))  # fmt: skip
    assert archived["rule"]["confirmed"] is True  # archiving alone keeps it
    revived = _j(await tools.agent_rules_upsert(
        env.ctx, item={**ident, "status": "active"}, expected_version=2
    ))  # fmt: skip
    assert revived["rule"]["confirmed"] is False
    out = _j(await tools.agent_rules(env.ctx))
    assert out["count"] == 0 and len(out["proposed"]) == 1


async def test_a_dismissed_rule_is_never_a_rule_for_anyone(env):
    made = await _make(env)
    await _post(env.db, _body(made, "dismiss"), email=A_EMAIL)
    rows = await env.db.care_rows(area="agent_rules", patient_id=A_UUID, statuses=None)
    assert tools.rules_answer(rows, caregiver=False) == {"rules": [], "count": 0}
    mine = tools.rules_answer(rows, caregiver=True)
    assert mine["rules"] == [] and "proposed" not in mine
    assert [r["id"] for r in mine["dismissed"]] == [made["id"]]
    asked = _j(await tools.agent_rules(env.ctx, include_archived=True))
    assert asked["count"] == 0 and len(asked["dismissed"]) == 1

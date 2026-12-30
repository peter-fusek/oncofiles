# ruff: noqa: F811 - pytest fixtures imported from the #1560 / #1582 tests
"""#1562: the dashboard card "Waiting for your confirmation".

Locks: the routes' ACL (owner only: an admin's read-only view and the
operator bearer get 403 ``read_only``, a foreign or unknown patient or
statement the one 404), the feature gate (off / unlisted account = the
unknown-path 404), the step-up (missing, stale, other account, bad or reused
token = 401 ``step_up_required`` and nothing written; the verifier is patched,
no network), one item per request, a correction through the save's own rules,
dismiss, the optimistic version, the composite confirmation count (#1582), the
demo twin's shape and the card's markup / script locks. Synthetic data only.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import textwrap
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from oncofiles import (
    chat_tidy,
    confirmation_card,
    demo_dashboard,
    google_id_token,
    human_only,
    server,
    step_up,
)
from oncofiles import health_facts as hf
from oncofiles.chat_store import ChatStoreError
from tests.test_1582_composite_readings import (  # noqa: F401 - fixtures
    _confirmations,
    bp_item,
    model,
    switch_on,
)
from tests.test_health_facts_tools import (  # noqa: F401 - fixtures
    HGB_PRINTED_OTHER,
    OWNER,
    A,
    B,
    _all,
    _env,
    _printed,
    hdb,
    hgb_item,
    med_item,
    oauth,
    save,
)

SRC = Path(__file__).resolve().parents[1] / "src" / "oncofiles"
JS = (SRC / "dashboard.js").read_text(encoding="utf-8")
HTML = (SRC / "dashboard.html").read_text(encoding="utf-8")
CSS = (SRC / "dashboard.css").read_text(encoding="utf-8")
CLIENT_ID = "synthetic-client-1562.apps.googleusercontent.com"
CLOCK = 1_900_000_000.0  # a fixed "now" (2030), the iat below counts from it
TOKEN = "synthetic.id.token-1562"
OPERATOR = {"authorization": "Bearer synthetic-operator"}
OWNER_GMAIL = "Owner.Person1562@gmail.com"


TID = "tid-1562-synthetic"
_GOOGLE: dict = {}


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", "synthetic-bearer-1562")
    monkeypatch.setattr(server, "GOOGLE_OAUTH_CLIENT_ID", CLIENT_ID)
    step_up.reset_for_tests()
    server._rate_limits.clear()
    _GOOGLE.clear()
    yield
    step_up.reset_for_tests()
    server._rate_limits.clear()


@pytest.fixture
def google(monkeypatch):
    """A fake local verifier: one valid token per test unless changed."""
    state = {"claims": {"email": OWNER, "email_verified": True, "iat": int(CLOCK) - 30},
             "code": "", "calls": 0}  # fmt: skip

    def fake_verify(credential, client_id):
        state["calls"] += 1
        assert client_id == CLIENT_ID
        if state["code"]:
            return google_id_token.Verified(code=state["code"])
        if credential != TOKEN:
            return google_id_token.Verified(code="invalid")
        return google_id_token.Verified(claims=dict(state["claims"]))

    monkeypatch.setattr(google_id_token, "verify", fake_verify)
    monkeypatch.setattr(step_up.time, "time", lambda: CLOCK)
    _GOOGLE["state"] = state
    return state


def _request(db, patient_id=None, *, body=None, headers=None) -> MagicMock:
    request = MagicMock()
    request.query_params = {"patient_id": patient_id} if patient_id is not None else {}
    request.path_params = {}
    request.headers = {"authorization": "Bearer session:synthetic", **(headers or {})}
    request.app.state.fastmcp_server._lifespan_result = {"db": db, "files": None}
    request.json = AsyncMock(return_value=body if body is not None else {})
    request.scope = {"type": "http", "client": ("203.0.113.62", 4000), "headers": []}
    return request


@contextmanager
def _caller(email, *, bearer=False, admin=False, tid=TID, sub=None):
    unauthorized = JSONResponse({"error": "unauthorized"}, status_code=401)
    with (
        patch.object(server, "_get_dashboard_email", return_value=email),
        patch.object(server, "_check_bearer", return_value=None if bearer else unauthorized),
        patch.object(server, "_is_admin_email", return_value=admin),
        patch.object(server, "_dashboard_session_tid", return_value=tid if email else ""),
        patch.object(server, "_get_dashboard_sub_hash", return_value=sub),
    ):
        yield


async def _get(db, patient_id=A, *, headers=None, email=OWNER, **who):
    with _caller(email, **who):
        return await server.api_health_facts_pending(_request(db, patient_id, headers=headers))


async def _step(db, body, *, headers=None, email=OWNER, **who):
    """Step one: the nonce route (the body without the token)."""
    plain = {k: v for k, v in body.items() if k != "id_token"}
    with _caller(email, **who):
        return await server.api_health_facts_step_up(_request(db, body=plain, headers=headers))


async def _post(db, body, *, headers=None, email=OWNER, step=True, **who):
    """Step two. With ``step`` (default) step one runs first for the same body
    and the fake Google token then carries the nonce it issued."""
    if step and "state" in _GOOGLE:
        resp = await _step(db, body, headers=headers, email=email, **who)
        if resp.status_code == 200:
            _GOOGLE["state"]["claims"]["nonce"] = _json(resp)["nonce"]
    with _caller(email, **who):
        return await server.api_health_facts_confirm(_request(db, body=body, headers=headers))


def _json(resp) -> dict:
    return json.loads(resp.body)


async def _saved(db, items) -> list[str]:
    with oauth(OWNER):
        out = await save(db, items)
    return [i["statement_id"] for i in out["data"]["items"]]


async def _stmt(db, sid) -> dict:
    return (await _all(db, "SELECT * FROM chat_statements WHERE statement_uuid = ?", (sid,)))[0]


async def _activity(db) -> list[dict]:
    return await _all(
        db,
        "SELECT input_summary, output_summary, caller_email_hash FROM activity_log "
        "WHERE tool_name = 'health_fact_confirm' ORDER BY id",
    )


def _body(sid, action="confirm", **kw) -> dict:
    return {"patient_id": A, "statement_id": sid, "action": action, "id_token": TOKEN, **kw}


# ── the list ───────────────────────────────────────────────────────────────


async def test_pending_lists_undecided_items_newest_first(hdb):
    await _printed(hdb, HGB_PRINTED_OTHER)
    hgb, med = await _saved(hdb, [hgb_item(), med_item()])
    resp = await _get(hdb)
    assert resp.status_code == 200 and resp.headers["cache-control"] == "no-store"
    data = _json(resp)
    assert data["omitted"] == 0
    by_id = {i["statement_id"]: i for i in data["items"]}
    assert set(by_id) == {hgb, med}
    item = by_id[hgb]
    assert (item["code"], item["value_num"], item["unit"], item["date"]) == (
        "HGB", 132.0, "g/L", "2027-06-20")  # fmt: skip
    assert item["label"]["sk"] and item["label"]["en"]
    assert item["client_kind"] == "claude" and item["saved_day"]
    assert "differs_from_document" in item["flags"] and item["name_as_said"] is None
    conflict = item["conflict"]
    assert conflict["value_num"] == HGB_PRINTED_OTHER and conflict["page"] == 2
    assert conflict["dashboard_url"].endswith(f"#doc={conflict['document_id']}&page=2")
    assert conflict["source_ref"]["document_id"] == conflict["document_id"]
    # an uncoded item has only its name as said; never the sealed quote
    assert by_id[med]["name_as_said"] == "Metformin"
    assert "beriem" not in resp.body.decode()
    assert "said_span" not in item


async def test_pending_acl_owner_only(hdb):
    await _saved(hdb, [hgb_item()])
    admin = await _get(hdb, email="admin-1562@example.test", admin=True)
    assert admin.status_code == 403 and _json(admin)["error"] == "read_only"
    operator = await _get(hdb, email=None, bearer=True, headers=OPERATOR)
    assert operator.status_code == 403 and _json(operator)["error"] == "read_only"
    foreign = await _get(hdb, patient_id=B)
    unknown = await _get(hdb, patient_id="no-such-patient-1562")
    assert foreign.status_code == unknown.status_code == 404
    assert foreign.body == unknown.body


async def test_feature_off_and_unlisted_account_are_unknown_paths(hdb, monkeypatch):
    monkeypatch.setenv(hf.ENABLED_ENV, "false")
    with pytest.raises(HTTPException) as exc:
        await _get(hdb)
    assert exc.value.status_code == 404
    with pytest.raises(HTTPException):
        await _post(hdb, _body("x"))
    monkeypatch.setenv(hf.ENABLED_ENV, "true")
    monkeypatch.setenv(hf.ALLOWLIST_ENV, "someone-else-1562@example.test")
    with pytest.raises(HTTPException):
        await _get(hdb)
    monkeypatch.setenv(hf.ALLOWLIST_ENV, OWNER)
    assert (await _get(hdb)).status_code == 200


def test_the_gate_is_a_feature_off_check():
    from tests.test_unauth_cost_lock import FEATURE_OFF_CHECKS

    assert "_health_facts_hidden" in FEATURE_OFF_CHECKS


# ── a decision ─────────────────────────────────────────────────────────────


async def test_confirm_with_a_fresh_token(hdb, google):
    (sid,) = await _saved(hdb, [hgb_item()])
    version = (await _stmt(hdb, sid))["version"]
    resp = await _post(hdb, _body(sid, expected_version=version))
    assert resp.status_code == 200, resp.body
    assert _json(resp)["result"] == "confirmed"
    stmt = await _stmt(hdb, sid)
    assert (stmt["confirmation_state"], stmt["confirmed_channel"]) == ("confirmed", "dashboard")
    fact = (
        await _all(
            hdb,
            "SELECT verification, updated_by FROM clinical_records "
            "WHERE source = 'chat-statement' AND deleted_at IS NULL",
        )
    )[0]
    assert fact["verification"] == "verified"
    (row,) = await _activity(hdb)
    summary = json.loads(row["input_summary"])
    assert summary["action"] == "confirm" and summary["step_up"] == "google_id_token_nonce"
    assert TOKEN not in json.dumps(row) and OWNER not in json.dumps(row)
    assert (await _get(hdb)).status_code == 200 and not _json(await _get(hdb))["items"]


@pytest.mark.parametrize(
    "case",
    ["missing", "bad", "stale", "future", "unverified_email", "no_iat"],
)
async def test_step_up_refusals_write_nothing(hdb, google, case):
    (sid,) = await _saved(hdb, [hgb_item()])
    body = _body(sid)
    if case == "missing":
        body.pop("id_token")
    elif case == "bad":
        body["id_token"] = "not-the-token"
    elif case == "stale":
        google["claims"]["iat"] = int(CLOCK) - step_up.MAX_AGE_S - 60
    elif case == "future":
        google["claims"]["iat"] = int(CLOCK) + 120
    elif case == "unverified_email":
        google["claims"]["email_verified"] = False
    else:
        google["claims"].pop("iat")
    resp = await _post(hdb, body)
    assert resp.status_code == 401 and _json(resp) == {"error": "step_up_required"}
    assert (await _stmt(hdb, sid))["confirmation_state"] == "none"
    assert await _activity(hdb) == []


OTHER = "someone-else-1562@example.com"


async def test_another_account_has_its_own_code_and_keeps_the_nonce(hdb, google, caplog):
    """A fresh token with THIS decision's nonce, but of another Google account:
    401 ``step_up_other_account``, nothing written, the other address never
    echoed or logged. Nothing is consumed: the same nonce passes with a token
    of the session's own account within its lifetime."""
    (sid,) = await _saved(hdb, [hgb_item()])
    google["claims"]["email"] = OTHER
    with caplog.at_level("INFO"):
        resp = await _post(hdb, _body(sid))
    assert resp.status_code == 401 and _json(resp) == {"error": "step_up_other_account"}
    assert resp.headers["cache-control"] == "no-store"
    assert OTHER not in resp.body.decode() and OTHER not in caplog.text
    assert "step-up refused (other_account)" in caplog.text
    assert (await _stmt(hdb, sid))["confirmation_state"] == "none"
    assert await _activity(hdb) == []
    again = await _post(hdb, _body(sid), step=False)  # the same answer, still nothing consumed
    assert _json(again) == {"error": "step_up_other_account"}
    google["claims"]["email"] = OWNER  # the retry: the right account, the SAME nonce
    ok = await _post(hdb, _body(sid), step=False)
    assert ok.status_code == 200 and _json(ok)["result"] == "confirmed"
    replay = await _post(hdb, _body(sid), step=False)
    assert replay.status_code != 200


@pytest.mark.parametrize("case", ["stale", "no_nonce", "other_decision", "unverified", "no_iat"])
async def test_another_account_that_would_not_pass_anyway_stays_generic(hdb, google, case):
    """The distinct code is only for a token that fails on the account alone."""
    one, two = await _saved(
        hdb, [hgb_item(), hgb_item("e-hgb-2", value=128, when_iso="2027-06-21")]
    )
    google["claims"]["email"] = OTHER
    step = True
    if case == "stale":
        google["claims"]["iat"] = int(CLOCK) - step_up.MAX_AGE_S - 60
    elif case == "no_nonce":
        step = False
    elif case == "other_decision":
        nonce = _json(await _step(hdb, _body(two)))["nonce"]
        google["claims"]["nonce"] = nonce
        step = False
    elif case == "unverified":
        google["claims"]["email_verified"] = False
    else:
        google["claims"].pop("iat")
    resp = await _post(hdb, _body(one), step=step)
    assert resp.status_code == 401 and _json(resp) == {"error": "step_up_required"}
    assert (await _stmt(hdb, one))["confirmation_state"] == "none"


async def test_step_up_names_the_callers_own_account(hdb, google):
    (sid,) = await _saved(hdb, [hgb_item()])
    data = _json(await _step(hdb, _body(sid)))
    assert data["account"] == OWNER
    assert set(data) == {"nonce", "expires_in", "version", "account"}


async def test_a_token_is_one_decision(hdb, google):
    one, two = await _saved(
        hdb, [hgb_item(), hgb_item("e-hgb-2", value=128, when_iso="2027-06-21")]
    )
    assert (await _post(hdb, _body(one))).status_code == 200
    again = await _post(hdb, _body(two))
    assert again.status_code == 401 and _json(again)["error"] == "step_up_required"
    assert (await _stmt(hdb, two))["confirmation_state"] == "none"


async def test_certificates_unavailable_is_503_and_writes_nothing(hdb, google):
    (sid,) = await _saved(hdb, [hgb_item()])
    google["code"] = "unavailable"
    resp = await _post(hdb, _body(sid))
    assert resp.status_code == 503 and _json(resp)["error"] == "step_up_unavailable"
    assert (await _stmt(hdb, sid))["confirmation_state"] == "none"


async def test_gmail_canonical_match(hdb, google):
    (sid,) = await _saved(hdb, [hgb_item()])
    await hdb.db.execute(
        "UPDATE patients SET caregiver_email = ? WHERE patient_id = ?", (OWNER_GMAIL, A)
    )
    await hdb.db.commit()
    google["claims"]["email"] = "ownerperson1562+x@googlemail.com"
    resp = await _post(hdb, _body(sid), email=OWNER_GMAIL.lower())
    assert resp.status_code == 200, resp.body


async def test_write_acl_before_the_step_up(hdb, google):
    (sid,) = await _saved(hdb, [hgb_item()])
    admin = await _post(hdb, _body(sid), email="admin-1562@example.test", admin=True)
    assert admin.status_code == 403 and _json(admin)["error"] == "read_only"
    operator = await _post(hdb, _body(sid), email=None, bearer=True, headers=OPERATOR)
    assert operator.status_code == 403 and _json(operator)["error"] == "read_only"
    foreign = await _post(hdb, {**_body(sid), "patient_id": B})
    assert foreign.status_code == 404
    bad_origin = await _post(hdb, _body(sid), headers={"origin": "https://evil.example",
                                                      "host": "oncofiles.com"})  # fmt: skip
    assert bad_origin.status_code == 403
    assert google["calls"] == 0  # no write ACL, no step-up check
    assert (await _stmt(hdb, sid))["confirmation_state"] == "none"


async def test_foreign_or_unknown_statement_is_the_one_404(hdb, google):
    with oauth("other-1560@example.test"):
        out = await save(hdb, [hgb_item("e-b-1")])
    theirs = out["data"]["items"][0]["statement_id"]
    foreign = await _post(hdb, _body(theirs))
    step_up.reset_for_tests()
    unknown = await _post(hdb, _body("00000000-0000-4000-8000-0000000f1562"))
    assert foreign.status_code == unknown.status_code == 404
    assert foreign.body == unknown.body == server._patient_not_found().body


async def test_one_item_per_request(hdb, google):
    (sid,) = await _saved(hdb, [hgb_item()])
    for bad in ([sid], {"x": sid}, "", None):
        resp = await _post(hdb, {**_body(sid), "statement_id": bad})
        assert resp.status_code == 400, bad
    assert (await _stmt(hdb, sid))["confirmation_state"] == "none"
    assert google["calls"] == 0


async def test_correct_value_unit_and_date(hdb, google):
    (sid,) = await _saved(hdb, [hgb_item()])
    resp = await _post(hdb, _body(sid, "correct", corrections={
        "value": "12,8", "unit": "g/dl", "date": "2027-06-19"}))  # fmt: skip
    assert resp.status_code == 200, resp.body
    assert _json(resp)["fields"] == sorted(
        ["value_num", "value_text", "value_comparator", "unit_canonical",
         "effective_date", "date_precision"])  # fmt: skip
    stmt = await _stmt(hdb, sid)
    assert stmt["confirmation_state"] == "corrected"
    correction = json.loads(stmt["correction_json"])
    assert correction["value_num"] == pytest.approx(128.0)  # g/dl → g/L by the vocabulary
    assert correction["effective_date"] == "2027-06-19"
    fact = (
        await _all(
            hdb,
            "SELECT verification, value_num FROM clinical_records "
            "WHERE source = 'chat-statement' AND deleted_at IS NULL",
        )
    )[0]
    assert (fact["verification"], fact["value_num"]) == ("corrected", pytest.approx(128.0))


@pytest.mark.parametrize(
    ("corrections", "code", "field"),
    [
        ({"value": "9999"}, "unit_missing", "unit"),
        ({"value": "9999", "unit": "g/L"}, "implausible_value", "value"),
        ({"value": "12 13", "unit": "g/L"}, "several_values", "value"),
        ({"date": "2099-01-01"}, "date_ambiguous", "date"),
        ({"unit": "g/L"}, "missing_field", "value"),
    ],
)
async def test_correction_uses_the_save_rules(hdb, google, corrections, code, field):
    (sid,) = await _saved(hdb, [hgb_item()])
    resp = await _post(hdb, _body(sid, "correct", corrections=corrections))
    assert resp.status_code == 400 and _json(resp) == {"error": code, "field": field}
    assert (await _stmt(hdb, sid))["confirmation_state"] == "none"


async def test_correction_fields_are_closed(hdb, google):
    (sid,) = await _saved(hdb, [hgb_item()])
    for bad in ({"code": "PLT"}, {"value_num": 1}, {}, "128", {"value": 128}):
        resp = await _post(hdb, _body(sid, "correct", corrections=bad))
        assert resp.status_code == 400, bad
    resp = await _post(hdb, _body(sid, "confirm", corrections={"value": "120"}))
    assert resp.status_code == 400
    assert google["calls"] == 0


async def test_dismiss_removes_the_derived_fact(hdb, google):
    (sid,) = await _saved(hdb, [hgb_item()])
    resp = await _post(hdb, _body(sid, "dismiss"))
    assert resp.status_code == 200 and _json(resp)["result"] == "dismissed"
    assert await _all(hdb, "SELECT id FROM clinical_records WHERE source = 'chat-statement' "
                           "AND deleted_at IS NULL") == []  # fmt: skip


async def test_version_conflict_and_already_decided(hdb, google):
    (sid,) = await _saved(hdb, [hgb_item()])
    version = (await _stmt(hdb, sid))["version"]
    stale = await _post(hdb, _body(sid, expected_version=version + 5))
    assert stale.status_code == 409
    assert _json(stale) == {"error": "conflict", "current_version": version}
    step_up.reset_for_tests()
    assert (await _post(hdb, _body(sid))).status_code == 200
    step_up.reset_for_tests()
    again = await _post(hdb, _body(sid, "dismiss"))
    assert again.status_code == 409 and _json(again)["error"] == "already_decided"


async def test_store_expected_version_guard(hdb):
    from oncofiles import chat_store

    (sid,) = await _saved(hdb, [hgb_item()])
    with pytest.raises(ChatStoreError) as exc:
        await chat_store.set_confirmation(
            hdb, patient_id=A, statement_id=sid, state="confirmed", channel="dashboard",
            agent="dashboard:synthetic", expected_version=99,
        )  # fmt: skip
    assert exc.value.code == "conflict"


async def test_a_person_confirm_of_a_split_part_counts_once(hdb, model, switch_on, google):
    """#1582: the dashboard route is the person's channel, so confirming one
    part of a learned composite split bumps that row's confirmations once."""
    with oauth(OWNER):
        out = await save(hdb, [bp_item()])
    sys_id, _dia = (i["statement_id"] for i in out["data"]["items"])
    assert await _confirmations(hdb) == 0
    assert (await _post(hdb, _body(sid := sys_id))).status_code == 200
    assert await _confirmations(hdb) == 1
    step_up.reset_for_tests()
    again = await _post(hdb, _body(sid))  # already decided: never a second count
    assert again.status_code == 409 and await _confirmations(hdb) == 1


# ── the nonce binding (security review of #1587) ─────────────────────────────


async def test_a_token_without_a_nonce_is_refused(hdb, google):
    (sid,) = await _saved(hdb, [hgb_item()])
    google["claims"].pop("nonce", None)
    resp = await _post(hdb, _body(sid), step=False)
    assert resp.status_code == 401 and _json(resp)["error"] == "step_up_required"
    assert (await _stmt(hdb, sid))["confirmation_state"] == "none"


@pytest.mark.parametrize("swap", ["statement", "action", "corrections", "session", "patient"])
async def test_a_nonce_binds_one_decision(hdb, google, swap):
    one, two = await _saved(
        hdb, [hgb_item(), hgb_item("e-hgb-2", value=128, when_iso="2027-06-21")]
    )
    asked = _body(one, "correct", corrections={"value": "130", "unit": "g/L"})
    resp = await _step(hdb, asked)
    assert resp.status_code == 200, resp.body
    google["claims"]["nonce"] = _json(resp)["nonce"]
    sent, who = dict(asked), {}
    if swap == "statement":
        sent["statement_id"] = two
    elif swap == "action":
        sent = _body(one, "dismiss")
    elif swap == "corrections":
        sent["corrections"] = {"value": "90", "unit": "g/L"}
    elif swap == "session":
        who = {"tid": "another-session-tid"}
    if swap == "patient":
        # the same nonce, recomputed for another record, never matches
        binding = ("tid-x", B, one, "correct", 1, step_up.corrections_digest(None))
        assert not step_up.nonce_ok(google["claims"]["nonce"], binding, now=CLOCK)
        return
    out = await _post(hdb, sent, step=False, **who)
    assert out.status_code == 401 and _json(out)["error"] == "step_up_required"
    for sid in (one, two):
        assert (await _stmt(hdb, sid))["confirmation_state"] == "none"
    assert await _activity(hdb) == []


async def test_an_expired_nonce_is_refused(hdb, google, monkeypatch):
    (sid,) = await _saved(hdb, [hgb_item()])
    resp = await _step(hdb, _body(sid))
    google["claims"]["nonce"] = _json(resp)["nonce"]
    later = CLOCK + step_up.MAX_AGE_S + 30
    monkeypatch.setattr(step_up.time, "time", lambda: later)
    google["claims"]["iat"] = int(later) - 5  # a fresh token, an old nonce
    out = await _post(hdb, _body(sid), step=False)
    assert out.status_code == 401 and _json(out)["error"] == "step_up_required"
    assert (await _stmt(hdb, sid))["confirmation_state"] == "none"


async def test_a_sub_mismatch_is_refused(hdb, google, monkeypatch):
    from oncofiles import sharing

    monkeypatch.setattr(sharing, "sub_hash", lambda sub: f"h-{sub}" if sub else None)
    (sid,) = await _saved(hdb, [hgb_item()])
    google["claims"]["sub"] = "google-sub-other"
    out = await _post(hdb, _body(sid), sub="h-google-sub-mine")
    assert out.status_code == 401 and _json(out)["error"] == "step_up_required"
    assert (await _stmt(hdb, sid))["confirmation_state"] == "none"
    step_up.reset_for_tests()
    google["claims"]["sub"] = "google-sub-mine"
    ok = await _post(hdb, _body(sid), sub="h-google-sub-mine")
    assert ok.status_code == 200, ok.body


async def test_a_bad_correction_is_refused_before_any_token(hdb, google):
    (sid,) = await _saved(hdb, [hgb_item()])
    body = _body(sid, "correct", corrections={"value": "9999", "unit": "g/L"})
    step = await _step(hdb, body)
    assert step.status_code == 400 and _json(step)["error"] == "implausible_value"
    out = await _post(hdb, body, step=False)
    assert out.status_code == 400 and google["calls"] == 0
    # the token was never consumed: the fixed decision still passes with it
    good = _body(sid, "correct", corrections={"value": "130", "unit": "g/L"})
    assert (await _post(hdb, good)).status_code == 200


async def test_no_key_means_unavailable(hdb, google, monkeypatch):
    (sid,) = await _saved(hdb, [hgb_item()])
    monkeypatch.delenv("HOLDING_STORE_SECRET", raising=False)
    step = await _step(hdb, _body(sid))
    assert step.status_code == 503 and _json(step)["error"] == "step_up_unavailable"


async def test_both_routes_are_rate_limited(hdb, google):
    (sid,) = await _saved(hdb, [hgb_item()])
    limit = server._RATE_LIMITS["health-facts-step-up"]
    codes = [(await _step(hdb, _body(sid))).status_code for _ in range(limit + 1)]
    assert codes[:limit] == [200] * limit and codes[-1] == 429
    limit = server._RATE_LIMITS["health-facts-confirm"]
    codes = [(await _post(hdb, _body(sid), step=False)).status_code for _ in range(limit + 1)]
    assert codes[-1] == 429


async def test_a_malformed_token_never_reaches_the_verifier(hdb, google):
    (sid,) = await _saved(hdb, [hgb_item()])
    for bad in ("no-dots", "a.b", "a.b.c.d", "a.b.c!", "x" * 5000 + ".y.z", 12):
        out = await _post(hdb, {**_body(sid), "id_token": bad})
        assert out.status_code == 401, bad
    assert google["calls"] == 0


async def test_verify_refuses_a_credential_with_a_nonce(hdb, monkeypatch):
    monkeypatch.setattr(server, "MCP_BEARER_TOKEN", "synthetic-bearer-1562")
    claims = {"email": OWNER, "email_verified": True, "sub": "s-1562", "iat": 1}
    monkeypatch.setattr(
        google_id_token, "verify", lambda c, cid: google_id_token.Verified(claims=dict(claims))
    )

    async def verify(extra: dict):
        claims.update(extra)
        req = _request(hdb, body={"credential": TOKEN})
        return await server.dashboard_verify(req)

    with_nonce = await verify({"nonce": "v1.1.abc"})
    assert with_nonce.status_code == 401
    assert "set-cookie" not in {k.lower() for k in with_nonce.headers}
    claims.pop("nonce")
    plain = await verify({})
    assert plain.status_code == 200, plain.body  # a normal sign-in still works


# ── the tidy of a correction ────────────────────────────────────────────────


def test_tidy_correction_refuses_birth_numbers():
    from tests.chat_tidy_fixtures import TODAY, VOCAB_ROWS

    ctx = chat_tidy.TidyContext.from_rows(VOCAB_ROWS, today=TODAY)
    out = chat_tidy.tidy_correction(kind="lab_result", code_row=None, value="855101/1234",
                                    unit=None, when_iso=None, ctx=ctx)  # fmt: skip
    assert out.outcome == chat_tidy.OUTCOME_REFUSED and out.field == "value_as_said"


# ── HUMAN_ONLY ─────────────────────────────────────────────────────────────


def test_confirm_assistant_record_is_the_dashboard_route():
    action = human_only.HUMAN_ONLY_BY_CODE["confirm_assistant_record"]
    assert action.where == human_only.DASHBOARD
    assert action.routes == ("POST /api/health-facts/confirm",)
    assert "oncofiles.chat_store.set_confirmation" in action.completers


# ── the card: markup, script, demo twin ────────────────────────────────────


def _block() -> str:
    start = JS.index("// ── Waiting for your confirmation (#1562)")
    end = JS.index("// #856 data rights: the export ZIP")
    return JS[start:end]


def _card_html() -> str:
    start = HTML.index('<section class="wait-card hf-confirm-card"')
    return HTML[start : HTML.index("</section>", start)]


def test_card_markup_is_bilingual_hidden_and_not_app_only():
    assert re.search(r'<section [^>]*id="hf-confirm-card" hidden[^>]*>', HTML)
    card = _card_html()
    assert (
        'data-sk="Údaje od AI asistenta na potvrdenie" '
        'data-en="Values from your AI assistant to confirm"' in card
    )
    assert 'data-sk="Potvrďte svoju identitu"' in card
    pos = HTML.index('id="hf-confirm-card"')
    before = HTML[:pos]
    assert before.count("<!--app-only-->") == before.count("<!--/app-only-->")
    assert not re.search(r"\son[a-z]+\s*=", card)


def test_card_script_uses_the_dispatcher_and_no_inner_html():
    block = _block()
    assert "innerHTML" not in block
    assert "alert(" not in block and "window.confirm" not in block
    assert "document.createElement" in block and "setI18n(" in block
    for action in ("confirmHealthFact|", "openHealthFactCorrection|", "dismissHealthFact|",
                   "saveHealthFactCorrection|"):  # fmt: skip
        assert f"'{action}'" in block, action
    assert "povedané v rozhovore, potvrdené vami" in block
    assert "said in a conversation, confirmed by you" in block
    # the step-up is a fresh Google credential from a button, sent once as id_token
    assert "google.accounts.id.renderButton(host" in block
    assert "nonce: req.nonce" in block and "'/api/health-facts/step-up'" in block
    assert "id_token: credential" in block
    # one decision at a time; the box says what is authorised (textContent only)
    assert "if (hfStepUpRequest) {" in block and "hfDecisionText(" in block
    assert "hfStepUpTimer = setTimeout(" in block
    assert "if (path === '/api/health-facts/pending') return d.health_facts_pending;" in JS
    assert "await loadHealthFactsCard();" in JS
    demo_block = JS[JS.index("var DEMO_BLOCKED_ACTIONS = {") : JS.index("window._dispatch")]
    for name in ("confirmHealthFact", "dismissHealthFact", "saveHealthFactCorrection"):
        assert f"{name}: 1" in demo_block


def test_hidden_in_admin_view_and_for_a_viewer():
    block = _block()
    assert (
        "if (!data || isAdminMode || isSharedMode || (!items.length && !hfDoneNote && !hfAlert))"
        " { hideHealthFactsCard();" in block
    )
    assert "if (isAdminMode) hideHealthFactsCard();" in JS


def test_every_flag_and_error_code_has_both_languages():
    block = _block()
    for code in (
        "unit_inferred",
        "differs_from_document",
        "date_resolved_by_assistant",
        "no_date",
        "step_up_required",
        "step_up_other_account",
        "step_up_unavailable",
        "conflict",
        "already_decided",
        "unit_missing",
        "implausible_value",
        "date_ambiguous",
    ):
        assert re.search(rf"\b{code}: \['[^']+', '[^']+'\]", block), code


def test_demo_twin_is_invented():
    # #1591: no card in the public demo while the feature is off or limited
    assert demo_dashboard.build([], "0", features={})["health_facts_pending"] is None
    twin = demo_dashboard.build([], "0", features={"health_facts": True})["health_facts_pending"]
    assert [bool(it.get("admin")) for it in twin["items"]] == [True, False, False]  # #1674
    for it in twin["items"]:
        assert (it.get("date") or it["admin"]["event_date"]).startswith("2027") and it[
            "saved_day"
        ].startswith("2027")
        assert "said_span" not in it


async def test_demo_twin_has_the_real_route_shape(hdb):
    await _printed(hdb, HGB_PRINTED_OTHER)
    await _saved(hdb, [hgb_item()])
    real = _json(await _get(hdb))
    twin = demo_dashboard._health_facts_pending_demo()
    assert set(twin) == set(real)
    values = [it for it in twin["items"] if "admin" not in it]
    for it in values:
        assert set(it) == set(real["items"][0])
    assert set(values[0]["conflict"]) == set(real["items"][0]["conflict"])


def test_pending_cap_is_bounded():
    assert 0 < confirmation_card.PENDING_MAX <= 100


async def test_step_up_route_has_the_same_head(hdb, google):
    (sid,) = await _saved(hdb, [hgb_item()])
    admin = await _step(hdb, _body(sid), email="admin-1562@example.test", admin=True)
    assert admin.status_code == 403 and _json(admin)["error"] == "read_only"
    operator = await _step(hdb, _body(sid), email=None, bearer=True, headers=OPERATOR)
    assert operator.status_code == 403
    foreign = await _step(hdb, {**_body(sid), "patient_id": B})
    unknown = await _step(hdb, _body("00000000-0000-4000-8000-0000000f1562"))
    assert foreign.status_code == unknown.status_code == 404
    assert foreign.body == unknown.body
    legacy = await _step(hdb, _body(sid), tid="")
    assert legacy.status_code == 401 and _json(legacy)["error"] == "step_up_required"
    ok = await _step(hdb, _body(sid))
    assert ok.status_code == 200 and _json(ok)["nonce"].startswith("v1.")
    assert ok.headers["cache-control"] == "no-store"


# ── the hidden attribute wins; alerts; the Google options (#1562 click-through) ──


def _rules(css: str) -> list[tuple[str, str]]:
    plain = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    return [(sel.strip(), body) for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", plain)]


def test_hidden_always_wins_inside_the_card():
    """`.hf-stepup` sets `display: flex`, which used to show the identity box
    although it carried `hidden`. One scoped rule makes the attribute win for
    every element of the card, and no other rule may fight it. Since #1645
    U-043 that rule is the page-wide `[hidden]` rule."""
    rules = _rules(CSS)
    winners = [body for sel, body in rules if sel == "[hidden]"]
    assert len(winners) == 1
    assert re.fullmatch(r"\s*display:\s*none\s*!important;?\s*", winners[0])
    card = _card_html()
    hidden_tags = re.findall(r"<[a-z]+ [^>]*\bhidden\b[^>]*>", card)
    assert any('id="hf-stepup"' in t for t in hidden_tags)
    assert any('id="hf-stepup-alert"' in t for t in hidden_tags)
    classes = set()
    for tag in re.findall(r"<[a-z]+ [^>]*>", card):
        for group in re.findall(r'class="([^"]+)"', tag):
            classes.update(group.split())
    block = _block()
    classes.update(re.findall(r"className = '([a-z-]+)", block))
    conflicts = []
    for sel, body in rules:
        used = set(re.findall(r"\.([A-Za-z][\w-]*)", sel))
        if not used & classes or "[hidden]" in sel:
            continue
        m = re.search(r"display:\s*([^;]+)", body)
        # an !important display other than none would beat the hidden rule
        # (a print rule hiding shared buttons with none is no conflict)
        if m and "!important" in m.group(1) and not m.group(1).strip().startswith("none"):
            conflicts.append(sel)
    assert conflicts == [], conflicts
    # the conflict that caused the defect is real (so the rule above is needed)
    assert any(sel == ".hf-stepup" and "display: grid" in body for sel, body in rules)


def test_alerts_are_role_alert_and_the_google_options():
    card = _card_html()
    assert '<p id="hf-confirm-alert" class="hf-alert" role="alert" hidden></p>' in card
    assert '<p id="hf-stepup-alert" class="hf-alert" role="alert" hidden></p>' in card
    block = _block()
    assert "p.setAttribute('role', 'alert');" in block
    assert "if (req.account) gisConfig.login_hint = req.account;" in block
    assert "locale: dashLang === 'sk' ? 'sk' : 'en'" in block
    assert "Potvrdenie platí len z účtu ' + a + '. Skúste to znova a vyberte tento účet." in block
    assert "only counts from the account ' + a + '. Try again and choose that account." in block
    assert "innerHTML" not in block


_FAKE_DOM = r"""
function El(tag, id) {
  this.tagName = tag.toUpperCase(); this.id = id || ''; this.children = [];
  this.attrs = {}; this.className = ''; this._text = ''; this.hidden = false;
  this.disabled = false; this.value = ''; this.type = '';
}
El.prototype.appendChild = function (c) { this.children.push(c); return c; };
El.prototype.removeChild = function (c) { this.children.splice(this.children.indexOf(c), 1); };
Object.defineProperty(El.prototype, 'firstChild', {
  get: function () { return this.children[0] || null; }
});
El.prototype.setAttribute = function (k, v) { this.attrs[k] = String(v); };
El.prototype.getAttribute = function (k) { return k in this.attrs ? this.attrs[k] : null; };
El.prototype.removeAttribute = function (k) { delete this.attrs[k]; };
Object.defineProperty(El.prototype, 'textContent', {
  get: function () {
    return this._text + this.children.map(function (c) { return c.textContent; }).join('');
  },
  set: function (v) { this._text = String(v); this.children = []; }
});
var ids = {};
['hf-confirm-card', 'hf-confirm-list', 'hf-confirm-more', 'hf-confirm-alert', 'hf-stepup',
 'hf-stepup-button', 'hf-stepup-what', 'hf-stepup-alert', 'hf-confirm-status'
].forEach(function (id) { ids[id] = new El('div', id); ids[id].hidden = true; });
ids['hf-confirm-list'].hidden = false; ids['hf-stepup-button'].hidden = false;
ids['hf-stepup-what'].hidden = false;
var document = { createElement: function (t) { return new El(t); },
  getElementById: function (id) { return ids[id] || null; } };
var dashLang = 'sk', isAdminMode = false, isSharedMode = false, DEMO = false;
var currentPatientId = 'pid-a';
var timers = 0, loggedOut = 0;
var setTimeout = function () { timers += 1; return timers; };
var clearTimeout = function () {};
function clearEl(el) { while (el.firstChild) el.removeChild(el.firstChild); }
function dayBoth(v) { return [String(v || ''), String(v || '')]; }
function logout() { loggedOut += 1; }
var gis = { init: [], buttons: [] };
var google = { accounts: { id: {
  initialize: function (c) { gis.init.push(c); },
  renderButton: function (host, o) { gis.buttons.push(o); host.appendChild(new El('button')); }
} } };
var pending = { items: [], omitted: 0 };
var calls = [], answers = {};
async function apiFetch(url) {
  calls.push(['GET', url]);
  return JSON.parse(JSON.stringify(pending));
}
async function fetch(url, opts) {
  var sentBody = opts && opts.body ? JSON.parse(opts.body) : null;
  calls.push([(opts && opts.method) || 'GET', url, sentBody]);
  if (url === '/dashboard/config') {
    return { ok: true, status: 200,
      json: async function () { return { client_id: 'synthetic-client' }; } };
  }
  var a = (answers[url] || []).shift() || { status: 500, body: {} };
  return { ok: a.status < 400, status: a.status, json: async function () { return a.body; } };
}
function dump(e) { return { tag: e.tagName, id: e.id, cls: e.className, text: e.textContent,
  hidden: e.hidden, attrs: e.attrs, children: e.children.map(dump) }; }
function out() {
  var o = { gis: { init: gis.init.map(function (c) {
      return { login_hint: c.login_hint, nonce: c.nonce, ux_mode: c.ux_mode,
        auto_select: c.auto_select,
        client_id: c.client_id, has_callback: typeof c.callback === 'function' }; }),
    buttons: gis.buttons }, calls: calls, loggedOut: loggedOut,
    hfStepUpRequest: !!hfStepUpRequest };
  Object.keys(ids).forEach(function (k) { o[k] = dump(ids[k]); });
  return o;
}
"""

ITEM = {
    "statement_id": "00000000-0000-4000-8000-00000a1562aa",
    "kind": "lab_result",
    "code": "HGB",
    "label": {"sk": "Hemoglobín", "en": "Haemoglobin"},
    "value_num": 131,
    "unit": "g/L",
    "date": "2027-06-20",
    "saved_day": "2027-06-21",
    "client_kind": "claude",
    "version": 1,
    "flags": [],
}
ACCOUNT = "owner-1562@example.com"
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def _run_card(script: str) -> dict:
    start = JS.index("    function setI18n(el, sk, en) {")
    set_i18n = JS[start : JS.index("\n    }\n", start) + 7]
    src = _FAKE_DOM + textwrap.dedent(set_i18n) + textwrap.dedent(_block())
    src += "\n(async function () {\n" + script
    src += "\nprocess.stdout.write(JSON.stringify(out()));\n})();"
    res = subprocess.run(["node", "-e", src], capture_output=True, text=True, timeout=20)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def _start(lang: str = "sk", account: str = ACCOUNT) -> str:
    step = {"status": 200, "body": {"nonce": "v1.1.abc", "expires_in": 300, "account": account}}
    return (
        f"dashLang = {json.dumps(lang)};\n"
        f"pending = {json.dumps({'items': [ITEM], 'omitted': 0})};\n"
        "await loadHealthFactsCard();\n"
        f"answers['/api/health-facts/step-up'] = [{json.dumps(step)}];\n"
    )


def _texts(node: dict, cls: str) -> list[str]:
    found = [node["text"]] if node["cls"] == cls and not node["hidden"] else []
    for c in node["children"]:
        found += _texts(c, cls)
    return found


@needs_node
def test_the_identity_box_is_hidden_until_a_decision():
    tree = _run_card(_start())
    assert tree["hf-confirm-card"]["hidden"] is False
    assert tree["hf-stepup"]["hidden"] is True and tree["gis"]["init"] == []
    row = tree["hf-confirm-list"]["children"][0]
    assert row["attrs"]["data-statement"] == ITEM["statement_id"]


@needs_node
@pytest.mark.parametrize(("lang", "locale"), [("sk", "sk"), ("en", "en")])
def test_step_up_passes_the_session_account_and_the_page_language(lang, locale):
    tree = _run_card(
        _start(lang) + f"await hfAsk({json.dumps(ITEM['statement_id'])}, 'confirm', null);"
    )
    (init,) = tree["gis"]["init"]
    assert init == {
        "login_hint": ACCOUNT,
        "nonce": "v1.1.abc",
        "ux_mode": "popup",
        "auto_select": False,
        "client_id": "synthetic-client",
        "has_callback": True,
    }
    (button,) = tree["gis"]["buttons"]
    assert button["locale"] == locale and button["text"] == "continue_with"
    assert tree["hf-stepup"]["hidden"] is False


@needs_node
def test_no_account_in_the_answer_means_no_login_hint():
    tree = _run_card(
        _start(account="") + f"await hfAsk({json.dumps(ITEM['statement_id'])}, 'confirm', null);"
    )
    assert "login_hint" not in tree["gis"]["init"][0]


@needs_node
def test_another_account_keeps_the_box_open_with_a_named_alert():
    script = (
        _start()
        + f"""
await hfAsk({json.dumps(ITEM["statement_id"])}, 'confirm', null);
answers['/api/health-facts/confirm'] = [{{status: 401, body: {{error: 'step_up_other_account'}}}}];
hfStepUpCredential({{credential: 'synthetic.wrong.token'}});
await new Promise(function (r) {{ setImmediate(r); }});
await new Promise(function (r) {{ setImmediate(r); }});
"""
    )
    tree = _run_card(script)
    alert = tree["hf-stepup-alert"]
    assert alert["hidden"] is False
    assert alert["text"] == (
        "Prihlásili ste sa iným účtom Google. Potvrdenie platí len z účtu "
        f"{ACCOUNT}. Skúste to znova a vyberte tento účet."
    )
    assert alert["attrs"]["data-en"] == (
        "You signed in with another Google account. The confirmation only counts from the "
        f"account {ACCOUNT}. Try again and choose that account."
    )
    # the box, its button and the pending decision stay: a retry needs no new nonce
    assert tree["hf-stepup"]["hidden"] is False and tree["hfStepUpRequest"] is True
    assert len(tree["hf-stepup-button"]["children"]) == 1
    assert [c[1] for c in tree["calls"]].count("/api/health-facts/step-up") == 1
    assert len(tree["hf-confirm-list"]["children"]) == 1


@needs_node
def test_retry_with_the_right_account_confirms_and_the_card_says_so():
    script = (
        _start()
        + f"""
await hfAsk({json.dumps(ITEM["statement_id"])}, 'confirm', null);
answers['/api/health-facts/confirm'] = [
  {{status: 401, body: {{error: 'step_up_other_account'}}}},
  {{status: 200, body: {{result: 'confirmed'}}}}];
hfStepUpCredential({{credential: 'synthetic.wrong.token'}});
await new Promise(function (r) {{ setImmediate(r); }});
await new Promise(function (r) {{ setImmediate(r); }});
pending = {{items: [], omitted: 0}};
hfStepUpCredential({{credential: 'synthetic.right.token'}});
for (var i = 0; i < 6; i++) await new Promise(function (r) {{ setImmediate(r); }});
"""
    )
    tree = _run_card(script)
    sent = [c[2] for c in tree["calls"] if c[1] == "/api/health-facts/confirm"]
    assert [b["id_token"] for b in sent] == ["synthetic.wrong.token", "synthetic.right.token"]
    assert all("nonce" not in b for b in sent)
    # the item left the list; the card stays to say what happened
    assert tree["hf-confirm-list"]["children"] == []
    assert tree["hf-confirm-card"]["hidden"] is False
    status = tree["hf-confirm-status"]
    assert status["hidden"] is False
    assert status["text"] == "Uložené: povedané v rozhovore, potvrdené vami."
    assert status["attrs"]["data-en"] == "Saved: said in a conversation, confirmed by you."
    assert tree["hf-stepup"]["hidden"] is True and tree["hf-stepup-alert"]["hidden"] is True
    assert tree["hfStepUpRequest"] is False


@needs_node
@pytest.mark.parametrize(
    ("code", "status", "text"),
    [
        (
            "step_up_required",
            401,
            "Overenie cez Google neprešlo. Nič sa neuložilo. Skúste to znova.",
        ),
        ("step_up_unavailable", 503, "Google teraz nevieme overiť. Skúste to o chvíľu."),
        ("", 500, "Nepodarilo sa to uložiť."),
    ],
)
def test_a_refusal_is_a_persistent_alert_in_the_items_row(code, status, text):
    script = (
        _start()
        + f"""
await hfAsk({json.dumps(ITEM["statement_id"])}, 'confirm', null);
answers['/api/health-facts/confirm'] = [{{status: {status}, body: {{error: {json.dumps(code)}}}}}];
hfStepUpCredential({{credential: 'synthetic.some.token'}});
for (var i = 0; i < 6; i++) await new Promise(function (r) {{ setImmediate(r); }});
await loadHealthFactsCard();  // the 60 s refresh: the alert survives a re-render
"""
    )
    tree = _run_card(script)
    (row,) = tree["hf-confirm-list"]["children"]
    alerts = [c for c in row["children"] if c["cls"] == "hf-alert"]
    assert len(alerts) == 1 and alerts[0]["text"] == text
    assert alerts[0]["attrs"]["role"] == "alert"
    assert "data-en" in alerts[0]["attrs"] and alerts[0]["tag"] == "P"
    assert tree["hf-stepup"]["hidden"] is True and tree["hf-confirm-status"]["hidden"] is True
    assert tree["hf-confirm-alert"]["hidden"] is True


@needs_node
def test_the_next_action_clears_the_alert():
    sid = json.dumps(ITEM["statement_id"])
    script = (
        _start()
        + f"""
await hfAsk({sid}, 'confirm', null);
answers['/api/health-facts/confirm'] = [{{status: 401, body: {{error: 'step_up_required'}}}}];
hfStepUpCredential({{credential: 'synthetic.some.token'}});
for (var i = 0; i < 6; i++) await new Promise(function (r) {{ setImmediate(r); }});
answers['/api/health-facts/step-up'] = [{{status: 200,
  body: {{nonce: 'v1.2.def', expires_in: 300, account: {json.dumps(ACCOUNT)}}}}}];
await hfAsk({sid}, 'dismiss', null);
"""
    )
    tree = _run_card(script)
    (row,) = tree["hf-confirm-list"]["children"]
    assert [c for c in row["children"] if c["cls"] == "hf-alert"] == []
    assert tree["hf-stepup"]["hidden"] is False and len(tree["gis"]["init"]) == 2


@needs_node
def test_an_alert_for_an_item_that_left_the_list_uses_the_card_alert():
    script = (
        _start()
        + f"""
await hfAsk({json.dumps(ITEM["statement_id"])}, 'confirm', null);
answers['/api/health-facts/confirm'] = [{{status: 409, body: {{error: 'already_decided'}}}}];
pending = {{items: [], omitted: 0}};
hfStepUpCredential({{credential: 'synthetic.some.token'}});
for (var i = 0; i < 6; i++) await new Promise(function (r) {{ setImmediate(r); }});
"""
    )
    tree = _run_card(script)
    assert tree["hf-confirm-card"]["hidden"] is False
    assert tree["hf-confirm-alert"]["hidden"] is False
    assert tree["hf-confirm-alert"]["text"] == "O tejto položke už je rozhodnuté."

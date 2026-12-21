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
    ["missing", "bad", "stale", "future", "other_account", "unverified_email", "no_iat"],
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
    elif case == "other_account":
        google["claims"]["email"] = "someone-else-1562@example.test"
    elif case == "unverified_email":
        google["claims"]["email_verified"] = False
    else:
        google["claims"].pop("iat")
    resp = await _post(hdb, body)
    assert resp.status_code == 401 and _json(resp) == {"error": "step_up_required"}
    assert (await _stmt(hdb, sid))["confirmation_state"] == "none"
    assert await _activity(hdb) == []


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
    start = HTML.index('<section class="panel members-card hf-confirm-card"')
    return HTML[start : HTML.index("</section>", start)]


def test_card_markup_is_bilingual_hidden_and_not_app_only():
    assert re.search(r'<section [^>]*id="hf-confirm-card" hidden[^>]*>', HTML)
    card = _card_html()
    assert 'data-sk="Čaká na vaše potvrdenie" data-en="Waiting for your confirmation"' in card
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
        "if (!data || isAdminMode || isSharedMode || !items.length) { hideHealthFactsCard();"
        in block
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
    assert len(twin["items"]) == 2
    for it in twin["items"]:
        assert it["date"].startswith("2027") and it["saved_day"].startswith("2027")
        assert "said_span" not in it


async def test_demo_twin_has_the_real_route_shape(hdb):
    await _printed(hdb, HGB_PRINTED_OTHER)
    await _saved(hdb, [hgb_item()])
    real = _json(await _get(hdb))
    twin = demo_dashboard._health_facts_pending_demo()
    assert set(twin) == set(real)
    for it in twin["items"]:
        assert set(it) == set(real["items"][0])
    assert set(twin["items"][0]["conflict"]) == set(real["items"][0]["conflict"])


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

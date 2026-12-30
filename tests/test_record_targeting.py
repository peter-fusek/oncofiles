"""#1557 section 2: record targeting for assistant writes.

The write rule (``record_target``): implicit only for an account with exactly
one record that is ``self``; otherwise ``record_ref`` + a matching ``about``;
else ``record_required`` / ``record_mismatch`` / ``subject_unknown``. The
stored ``patient_selection`` is never read, an admin gets no bypass, the
operator bearer and viewers never resolve. Plus migration 147, the owner route
``POST /api/patient-subject`` and the dashboard control.

Invented patients and addresses only (example.test).
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import quote

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Route

from oncofiles import data_rights, mcp_errors, record_target, server, sharing, vocab
from oncofiles.database import Database
from oncofiles.models import Patient
from oncofiles.persistent_oauth import (
    _verified_auth_method,
    _verified_caller_email,
    _verified_caller_is_admin,
    _verified_viewer_grants,
)
from oncofiles.record_target import Caller, Record, Refusal, Target, decide
from tests.helpers import PRIMARY_TEST_UUID

OWNER = "owner-1557@example.test"
OTHER = "other-1557@example.test"
ADMIN = "admin-1557@example.test"
VIEWER = "viewer-1557@example.test"
A = PRIMARY_TEST_UUID
HOST = "oncofiles.example.test"
SRC = Path(__file__).resolve().parent.parent / "src" / "oncofiles"
SAME_ORIGIN = {"sec-fetch-site": "same-origin"}


def _rec(pid: str, kind: str, ref: str) -> Record:
    return Record(patient_id=pid, subject_kind=kind, public_ref=ref, record_label=f"L-{kind}")


REF_A = "rec_aaaaaaaaaa"
REF_B = "rec_bbbbbbbbbb"
PID_A = "pid-alpha"
PID_B = "pid-beta"


# ── pure rule: the write-resolution matrix ───────────────────────────────


def test_one_self_record_resolves_implicitly():
    out = decide([_rec(PID_A, "self", REF_A)])
    assert out == Target(PID_A, REF_A, "L-self")
    assert decide([_rec(PID_A, "self", REF_A)], about="self") == out
    assert decide([_rec(PID_A, "self", REF_A)], record_ref=REF_A, about="self") == out


def test_one_self_record_with_another_about_is_a_mismatch():
    assert decide([_rec(PID_A, "self", REF_A)], about="child") == Refusal("record_mismatch")


def test_one_cared_for_record_needs_an_explicit_about():
    recs = [_rec(PID_A, "cared_for", REF_A)]
    assert decide(recs) == Refusal("record_required")
    # #1560: `about` naming exactly one record of that kind resolves
    assert decide(recs, about="cared_for") == Target(PID_A, REF_A, "L-cared_for")
    assert decide(recs, about="self") == Refusal("record_mismatch")
    assert decide(recs, record_ref=REF_A) == Refusal("record_required")
    assert decide(recs, record_ref=REF_A, about="cared_for") == Target(PID_A, REF_A, "L-cared_for")


def test_two_records_need_record_ref():
    recs = [_rec(PID_A, "self", REF_A), _rec(PID_B, "child", REF_B)]
    assert decide(recs) == Refusal("record_required")
    # #1560: one record of the stated kind resolves without record_ref
    assert decide(recs, about="self") == Target(PID_A, REF_A, "L-self")
    assert decide(recs, about="child") == Target(PID_B, REF_B, "L-child")
    assert decide(recs, about="cared_for") == Refusal("record_required")
    assert decide(recs, record_ref=REF_B, about="child") == Target(PID_B, REF_B, "L-child")
    assert decide(recs, record_ref=REF_A, about="self").patient_id == PID_A


def test_about_mismatch():
    recs = [_rec(PID_A, "self", REF_A), _rec(PID_B, "child", REF_B)]
    assert decide(recs, record_ref=REF_B, about="self") == Refusal("record_mismatch")
    assert decide(recs, record_ref=REF_B, about="cared_for") == Refusal("record_mismatch")


def test_unknown_subject():
    assert decide([_rec(PID_A, "unknown", REF_A)]) == Refusal("subject_unknown")
    recs = [_rec(PID_A, "unknown", REF_A), _rec(PID_B, "self", REF_B)]
    assert decide(recs, record_ref=REF_A, about="self") == Refusal("subject_unknown")


def test_unknown_and_foreign_refs_answer_the_same():
    recs = [_rec(PID_A, "self", REF_A)]
    foreign = decide(recs, record_ref="rec_zzzzzzzzzz", about="self")
    malformed = decide(recs, record_ref="not-a-ref", about="self")
    assert foreign == malformed == Refusal("record_required")


def test_invalid_about_and_no_records():
    assert decide([_rec(PID_A, "self", REF_A)], about="spouse") == Refusal("invalid_input")
    assert decide([]) == Refusal("record_required")


def test_refusal_carries_the_dashboard_link_and_agent_view_hides_ids():
    d = Refusal("record_required").to_dict()
    assert d["error"] == "record_required" and d["dashboard_url"].endswith("/dashboard")
    assert "dashboard_url" not in Refusal("write_not_allowed").to_dict()
    view = Target(PID_A, REF_A, "My records").agent_view()
    assert view == {"record_ref": REF_A, "record_label": "My records"}


def test_every_refusal_code_is_a_known_reason():
    for code in record_target.REFUSAL_CODES:
        assert code in mcp_errors.REASONS, code


def test_public_ref_shape_and_normalisation():
    refs = {record_target.new_public_ref() for _ in range(200)}
    assert len(refs) == 200
    for ref in refs:
        assert re.fullmatch(r"rec_[0-9abcdefghjkmnpqrstvwxyz]{10}", ref)
        assert record_target.normalize_public_ref(ref.upper()) == ref
    assert record_target.normalize_public_ref("rec_ooooooooil") == "rec_0000000011"
    assert record_target.normalize_public_ref("rec_short") is None
    assert record_target.normalize_public_ref(None) is None


def test_labels_and_validation():
    assert record_target.effective_label("self", None, "sk") == "Môj záznam"
    assert record_target.effective_label("child", "", "en") == "Child's record"
    assert record_target.effective_label("cared_for", None, "de") == "Family member's record"
    assert record_target.effective_label("child", " Ema ", "en") == "Ema"
    assert record_target.clean_record_label("x" * 41) == (None, "invalid_input")
    assert record_target.clean_record_label("a\x00b") == (None, "invalid_input")
    assert record_target.clean_record_label("  Mamine   záznamy ") == ("Mamine záznamy", None)
    assert record_target.subject_kind_error("self") is None
    assert record_target.subject_kind_error("spouse") == "invalid_input"


def test_vocab_classifies_subject_kind():
    domains = vocab.registry()
    assert {c.code for c in domains["subject_kind"].codes} == set(record_target.SUBJECT_KINDS)
    assert vocab.COLUMN_DOMAINS[("patients", "subject_kind")] == "subject_kind"


# ── DB: migration 147 + lazy public_ref ──────────────────────────────────


async def _add(db: Database, slug: str, email: str, kind: str = "unknown") -> str:
    p = await db.insert_patient(
        Patient(patient_id=slug, slug=slug, display_name=f"Invented {slug}", caregiver_email=email)
    )
    if kind != "unknown":
        await db.set_patient_subject(p.patient_id, subject_kind=kind)
    return p.patient_id


async def test_migration_defaults_and_lazy_public_ref(db: Database):
    p = await db.get_patient(A)
    assert p.subject_kind == "unknown" and p.public_ref is None and p.record_label is None
    ref = await db.ensure_public_ref(A)
    assert re.fullmatch(r"rec_[0-9a-z]{10}", ref)
    assert await db.ensure_public_ref(A) == ref  # stable
    assert (await db.get_patient(A)).public_ref == ref
    assert await db.ensure_public_ref("no-such-patient") is None
    with pytest.raises(sqlite3.IntegrityError):
        await db.db.execute(
            "UPDATE patients SET subject_kind = 'spouse' WHERE patient_id = ?", (A,)
        )


async def test_public_ref_collision_retries(db: Database, monkeypatch):
    other = await _add(db, "rt-other", OTHER)
    taken = await db.ensure_public_ref(other)
    fresh = "rec_0000000009"
    seq = iter([taken, fresh])
    monkeypatch.setattr(record_target, "new_public_ref", lambda: next(seq))
    assert await db.ensure_public_ref(A) == fresh


async def test_public_ref_is_non_identifying(db: Database):
    await db.db.execute(
        "UPDATE patients SET display_name = ?, slug = ? WHERE patient_id = ?",
        ("Zuzana Vymyslena", "zuzana-vymyslena", A),
    )
    ref = await db.ensure_public_ref(A)
    body = ref[len("rec_") :]
    for part in ("zuz", "vym", A[:6].lower()):
        assert part not in body


async def test_set_patient_subject(db: Database):
    p = await db.set_patient_subject(A, subject_kind="child", record_label="Ema")
    assert (p.subject_kind, p.record_label) == ("child", "Ema")
    p = await db.set_patient_subject(A, subject_kind="self")  # label kept
    assert p.record_label == "Ema"
    p = await db.set_patient_subject(A, subject_kind="self", record_label="")
    assert p.record_label is None
    with pytest.raises(ValueError):
        await db.set_patient_subject(A, subject_kind="spouse")


async def test_data_rights_exports_the_new_columns(db: Database):
    rule = next(r for r in data_rights.REGISTRY if r.table == "patients")
    excluded = getattr(rule, "exclude", frozenset()) or frozenset()
    for col in ("subject_kind", "public_ref", "record_label"):
        assert col not in excluded
        assert not data_rights.is_secret_column(col)


# ── async resolver: who may write ────────────────────────────────────────


@pytest.fixture
async def rdb(db: Database) -> Database:
    await db.db.execute("UPDATE patients SET caregiver_email = ? WHERE patient_id = ?", (OWNER, A))
    await db.db.commit()
    return db


def _oauth(email: str) -> Caller:
    return Caller(auth_method="oauth", email=email)


async def test_resolver_one_self_record_implicit(rdb):
    await rdb.set_patient_subject(A, subject_kind="self")
    out = await record_target.resolve_write_target(rdb, caller=_oauth(OWNER))
    assert isinstance(out, Target) and out.patient_id == A
    assert out.public_ref == (await rdb.get_patient(A)).public_ref
    assert out.record_label == "Môj záznam"  # preferred_lang sk


async def test_resolver_unknown_subject(rdb):
    out = await record_target.resolve_write_target(rdb, caller=_oauth(OWNER))
    assert out == Refusal("subject_unknown")


async def test_resolver_stored_selection_is_ignored(rdb):
    await rdb.set_patient_subject(A, subject_kind="self")
    b = await _add(rdb, "rt-mum", OWNER, "cared_for")
    await rdb.set_patient_selection(OWNER, b)
    out = await record_target.resolve_write_target(rdb, caller=_oauth(OWNER))
    assert out == Refusal("record_required")  # two records: the selection never decides
    ref_b = await rdb.ensure_public_ref(b)
    out = await record_target.resolve_write_target(
        rdb, caller=_oauth(OWNER), record_ref=ref_b, about="cared_for"
    )
    assert out.patient_id == b


async def test_resolver_admin_cannot_target_a_foreign_record(rdb, monkeypatch):
    await rdb.set_patient_subject(A, subject_kind="self")
    monkeypatch.setattr(server, "DASHBOARD_ADMIN_EMAILS", [ADMIN], raising=False)
    ref_a = await rdb.ensure_public_ref(A)
    tok = _verified_caller_is_admin.set(True)
    try:
        out = await record_target.resolve_write_target(
            rdb, caller=_oauth(ADMIN), record_ref=ref_a, about="self"
        )
    finally:
        _verified_caller_is_admin.reset(tok)
    assert out == Refusal("record_required")


@pytest.mark.parametrize("method", ["static_bearer", "patient_bearer", "builder_key", "none"])
async def test_resolver_refuses_non_write_callers(rdb, method):
    await rdb.set_patient_subject(A, subject_kind="self")
    out = await record_target.resolve_write_target(rdb, caller=Caller(auth_method=method))
    assert out == Refusal("write_not_allowed")


async def test_resolver_refuses_unbound_oauth(rdb):
    await rdb.set_patient_subject(A, subject_kind="self")
    out = await record_target.resolve_write_target(rdb, caller=_oauth(""))
    assert out == Refusal("write_not_allowed")


async def test_resolver_reads_the_verified_context(rdb):
    await rdb.set_patient_subject(A, subject_kind="self")
    t1 = _verified_auth_method.set("static_bearer")
    try:
        assert await record_target.resolve_write_target(rdb) == Refusal("write_not_allowed")
    finally:
        _verified_auth_method.reset(t1)
    t1 = _verified_auth_method.set("oauth")
    t2 = _verified_caller_email.set(OWNER)
    try:
        out = await record_target.resolve_write_target(rdb)
    finally:
        _verified_caller_email.reset(t2)
        _verified_auth_method.reset(t1)
    assert isinstance(out, Target) and out.patient_id == A
    # stdio (local single-user server): every active record is the account's
    out = await record_target.resolve_write_target(rdb, transport="stdio")
    assert isinstance(out, Target) and out.patient_id == A


async def test_resolver_viewer_never_resolves(rdb):
    """A read-only grant is never a record of the viewer's account."""
    await rdb.set_patient_subject(A, subject_kind="self")
    ref_a = await rdb.ensure_public_ref(A)
    tok = _verified_viewer_grants.set(((A, 1),))
    try:
        for kw in ({}, {"record_ref": ref_a, "about": "self"}):
            out = await record_target.resolve_write_target(rdb, caller=_oauth(VIEWER), **kw)
            assert out == Refusal("record_required")
    finally:
        _verified_viewer_grants.reset(tok)


def test_resolver_never_reads_patient_selection():
    text = (SRC / "record_target.py").read_text()
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "get_patient_selection" not in code
    assert "_resolve_oauth_patient" not in code


# ── owner route + /api/patients ──────────────────────────────────────────


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("SHARING_ENABLED", "true")
    monkeypatch.setenv("HOLDING_STORE_SECRET", "synthetic-holding-secret-1557")
    monkeypatch.setattr(server, "MCP_TRANSPORT", "streamable-http")
    for mod in ("oncofiles.config", "oncofiles.server"):
        monkeypatch.setattr(f"{mod}.MCP_BEARER_TOKEN", "synthetic-bearer-1557")
    monkeypatch.setattr("oncofiles.mailer.is_configured", lambda: True)
    monkeypatch.setattr("oncofiles.mailer.send_mail", AsyncMock(return_value=True))
    sharing._touched.clear()
    server._rate_limits.clear()
    yield
    server._rate_limits.clear()


def _client(db) -> httpx.AsyncClient:
    app = Starlette(
        routes=[
            Route("/api/patients", server.api_list_patients, methods=["GET"]),
            Route("/api/patient-subject", server.api_patient_subject, methods=["POST"]),
        ]
    )
    app.state.fastmcp_server = type("S", (), {"_lifespan_result": {"db": db, "files": None}})()
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=f"https://{HOST}")


def _sign(client, email: str) -> None:
    client.cookies.clear()
    token = server._make_session_token(email)
    client.cookies.set("__Host-oncofiles_session", quote(token, safe=""), domain=HOST)


async def test_owner_sets_subject_and_patients_lists_the_fields(rdb):
    async with _client(rdb) as client:
        _sign(client, OWNER)
        listed = (await client.get("/api/patients")).json()
        (own,) = listed["own"]
        assert own["subject_kind"] == "unknown" and own["record_label"] == ""
        assert re.fullmatch(r"rec_[0-9a-z]{10}", own["public_ref"])
        first_ref = own["public_ref"]
        resp = await client.post(
            "/api/patient-subject",
            json={"patient_id": A, "subject_kind": "cared_for", "record_label": "Mamine"},
            headers=SAME_ORIGIN,
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["subject_kind"] == "cared_for" and body["record_label"] == "Mamine"
        assert body["public_ref"] == first_ref
        again = (await client.get("/api/patients")).json()["own"][0]
        assert again["public_ref"] == first_ref and again["subject_kind"] == "cared_for"
    rows = await (
        await rdb.db.execute(
            "SELECT input_summary, caller_email_hash FROM activity_log "
            "WHERE tool_name = 'patient_subject_set'"
        )
    ).fetchall()
    assert len(rows) == 1 and OWNER not in rows[0]["input_summary"]


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"subject_kind": "spouse"}, "subject_kind"),
        ({"subject_kind": "self", "record_label": "x" * 41}, "record_label"),
        ({"subject_kind": "self", "record_label": 7}, "record_label"),
    ],
)
async def test_route_validates(rdb, body, field):
    async with _client(rdb) as client:
        _sign(client, OWNER)
        resp = await client.post(
            "/api/patient-subject", json={"patient_id": A} | body, headers=SAME_ORIGIN
        )
    assert resp.status_code == 400 and resp.json() == {"error": "invalid_input", "field": field}
    assert (await rdb.get_patient(A)).subject_kind == "unknown"


async def test_route_refuses_a_stranger_and_an_admin_read_only_view(rdb, monkeypatch):
    async with _client(rdb) as client:
        _sign(client, OTHER)
        resp = await client.post(
            "/api/patient-subject",
            json={"patient_id": A, "subject_kind": "self"},
            headers=SAME_ORIGIN,
        )
        assert resp.status_code == 404
        monkeypatch.setattr(server, "_is_admin_email", lambda e: e == ADMIN)
        _sign(client, ADMIN)
        resp = await client.post(
            "/api/patient-subject",
            json={"patient_id": A, "subject_kind": "self"},
            headers=SAME_ORIGIN,
        )
        assert resp.status_code == 403 and resp.json()["error"] == "read_only"
        # the admin list never carries the owner's record fields
        listed = (await client.get("/api/patients")).json()
        assert all("public_ref" not in p for p in listed["admin"])
    assert (await rdb.get_patient(A)).subject_kind == "unknown"


async def test_route_refuses_a_foreign_origin(rdb):
    async with _client(rdb) as client:
        _sign(client, OWNER)
        resp = await client.post(
            "/api/patient-subject",
            json={"patient_id": A, "subject_kind": "self"},
            headers={"origin": "https://evil.example.test", "host": HOST},
        )
    assert resp.status_code in (401, 403)
    assert (await rdb.get_patient(A)).subject_kind == "unknown"


async def test_route_needs_a_session(rdb):
    async with _client(rdb) as client:
        resp = await client.post(
            "/api/patient-subject", json={"patient_id": A, "subject_kind": "self"}
        )
    assert resp.status_code == 401


def test_subject_is_never_set_over_mcp():
    """No MCP tool writes subject_kind / record_label: only the dashboard route."""
    tools = SRC / "tools"
    for path in tools.rglob("*.py"):
        text = path.read_text()
        assert "set_patient_subject" not in text, path
    assert "set_patient_subject" in (SRC / "server.py").read_text()


# ── dashboard UI ─────────────────────────────────────────────────────────


def test_dashboard_control_and_demo_twin():
    js = (SRC / "dashboard.js").read_text()
    html = (SRC / "dashboard.html").read_text()
    assert 'id="record-card"' in html and 'data-action="saveRecordSubject"' in html
    assert re.search(r"saveRecordSubject:\s*1", js), "blocked in the demo"
    assert "async function saveRecordSubject" in js and "function renderRecordCard" in js
    start = js.index("function renderRecordCard")
    block = js[start : js.index("function switchPatient", start)]
    assert "innerHTML" not in block
    assert "/api/patient-subject" in block
    from oncofiles import demo_dashboard

    own = demo_dashboard.build([], "test")["patients"]["own"][0]
    assert own["subject_kind"] in record_target.SUBJECT_KINDS
    assert record_target.normalize_public_ref(own["public_ref"]) == own["public_ref"]


# ── maintainer decisions 2026-12-21 ──────────────────────────────────────


def test_default_labels_come_from_the_vocab_domain():
    expected = {
        "self": ("Môj záznam", "My record"),
        "cared_for": ("Záznam blízkeho", "Family member's record"),
        "child": ("Záznam dieťaťa", "Child's record"),
        "unknown": ("Záznam", "Record"),
    }
    assert expected == record_target.DEFAULT_LABELS
    for code, (sk, en) in expected.items():
        assert vocab.label("subject_kind", code, "sk") == sk
        assert vocab.label("subject_kind", code, "en") == en
    text = (SRC / "record_target.py").read_text()
    assert "Môj záznam" not in text, "no second copy of the labels"


CREATED_FIRST = "2039-11-17T06:13:41Z"  # invented creation instants, in order
CREATED_SECOND = "2039-12-23T19:47:05Z"
CREATED_THIRD = "2041-04-09T02:31:58Z"


async def test_same_default_labels_are_numbered_by_created_at(rdb):
    await rdb.db.execute(
        "UPDATE patients SET created_at = ?, display_name = ? WHERE patient_id = ?",
        (CREATED_FIRST, "Invented Firstname", A),
    )
    await rdb.db.commit()
    await rdb.set_patient_subject(A, subject_kind="cared_for")
    b = await _add(rdb, "rt-second", OWNER, "cared_for")
    c = await _add(rdb, "rt-third", OWNER, "cared_for")
    d = await _add(rdb, "rt-named", OWNER, "cared_for")
    await rdb.set_patient_subject(d, subject_kind="cared_for", record_label="Babka")
    for pid, ts in ((b, CREATED_SECOND), (c, CREATED_THIRD)):
        await rdb.db.execute("UPDATE patients SET created_at = ? WHERE patient_id = ?", (ts, pid))
    await rdb.db.commit()
    records = await record_target.caller_records(rdb, _oauth(OWNER))
    labels = {r.patient_id: r.record_label for r in records}
    assert labels[A] == "Záznam blízkeho"
    assert labels[b] == "Záznam blízkeho 2"
    assert labels[c] == "Záznam blízkeho 3"
    assert labels[d] == "Babka"  # the owner's label is never changed
    assert all("Invented" not in v for v in labels.values())
    # the dashboard shows the same effective labels
    async with _client(rdb) as client:
        _sign(client, OWNER)
        own = (await client.get("/api/patients")).json()["own"]
    shown = {p["patient_id"]: p["record_label_effective"] for p in own}
    assert shown == labels


async def test_another_accounts_records_are_not_counted(rdb):
    await rdb.set_patient_subject(A, subject_kind="self")
    await _add(rdb, "rt-foreign-self", OTHER, "self")
    records = await record_target.caller_records(rdb, _oauth(OWNER))
    assert [r.record_label for r in records] == ["Môj záznam"]


def test_card_states_the_unknown_rule():
    html = (SRC / "dashboard.html").read_text()
    assert "Kým nenastavíte, komu záznam patrí, asistent doň nič nezapíše." in html
    assert "Until you set whose record this is, no assistant can save into it." in html


def test_needs_info_refusals_list_own_records_without_names_and_slugs():
    recs = [
        Record(PID_A, "cared_for", REF_A, "L-a", slug="alpha-slug"),
        Record(PID_B, "cared_for", REF_B, "L-b", slug="beta-slug"),
    ]
    d = decide(recs, about="cared_for").to_dict()
    assert d["error"] == "record_required" and d["hint"] == record_target.RECORD_HINT
    assert d["records"] == [
        {"record_ref": REF_A, "label": "L-a", "about": "cared_for"},
        {"record_ref": REF_B, "label": "L-b", "about": "cared_for"},
    ]
    raw = str(d)
    assert "slug" not in raw and PID_A not in raw
    # an own slug names the record; a foreign one answers like an unknown one
    assert decide(recs, record_ref="beta-slug", about="cared_for").patient_id == PID_B
    assert (
        decide(recs, record_ref="gamma-slug", about="cared_for").to_dict()
        == decide(recs, record_ref="rec_zzzzzzzzzz", about="cared_for").to_dict()
    )
    assert "records" not in Refusal("write_not_allowed").to_dict()

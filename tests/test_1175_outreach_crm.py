"""Outreach CRM (#1175): leads + communication history through MCP.

Locks: patient scope (caregiver ACL, admin must name the patient, foreign ids
are not found), optimistic locking, idempotent messages and import, the
privacy refusals (birth number, date of birth, private contacts, clinical
values), unverified contacts never returned as an address, the audit trail
(events with field names only; the audit middleware redacts free text),
annotations and the user surface.

Everything is invented: institutions, people, example.test addresses, dates 2031+.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from oncofiles import outreach as rules
from oncofiles.audit_redaction import ENUM_VALUES, summarize_args
from oncofiles.database import Database
from oncofiles.persistent_oauth import _verified_caller_is_admin
from oncofiles.tool_surface import USER_TOOLS
from oncofiles.tools import outreach as tools
from tests.conftest import PRIMARY_TEST_UUID
from tests.helpers import make_doc

OTHER_UUID = "00000000-0000-4000-8000-000000000002"
OTHER_SLUG = "other-outreach-test"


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


@pytest.fixture
def admin():
    token = _verified_caller_is_admin.set(True)
    yield
    _verified_caller_is_admin.reset(token)


LEAD = {
    "external_id": "O-01",
    "institution": "Invented Trial Centre Nordvale",
    "person": "Dr. Ada Quillfeather",
    "person_role": "Principal investigator",
    "lead_type": "trial_site",
    "country": "AT",
    "city": "Nordvale",
    "distance_km": 412.5,
    "match_score": 78,
    "score_diagnosis": 28,
    "score_molecular": 20,
    "score_evidence": 15,
    "score_availability": 10,
    "score_contact": 5,
    "why_fits": "Phase 3 study for the current line; centre within a day's travel.",
    "channel": "email",
    "contact": "trials@nordvale-centre.example.test",
    "waiting_on": "caregiver",
    "next_step": "Caregiver approves the draft",
    "next_step_date": "2031-03-10",
    "draft_subject": "Second opinion request",
    "draft_text": "Dear Dr. Quillfeather, we would like to ask about the study.",
    "draft_lang": "en",
}


def _j(s: str) -> dict:
    return json.loads(s)


async def _create(env, **over) -> dict:
    out = _j(await tools.outreach_upsert_lead(env.ctx, lead={**LEAD, **over}))
    assert out.get("status") == "created", out
    return out["lead"]


# ── create / read ─────────────────────────────────────────────────────────


async def test_create_unverified_contact_is_never_returned_as_address(env):
    lead = await _create(env)
    assert lead["version"] == 1
    assert lead["stage"] == "candidate"
    assert lead["contact_status"] == "needs_verification"
    assert lead["contact"] is None
    assert lead["contact_unverified"] == LEAD["contact"]
    got = _j(await tools.outreach_get(env.ctx, lead_id="O-01"))
    assert got["lead"]["contact"] is None
    assert got["history"][0]["action"] == "lead_created"
    assert got["history"][0]["actor"] == "agent"
    # field names only, never values
    assert "institution" in got["history"][0]["fields"]
    assert LEAD["institution"] not in json.dumps(got["history"])


async def test_verified_contact_needs_source_url_and_date(env):
    lead = await _create(
        env,
        contact_source="Study page",
        contact_source_url="https://nordvale-centre.example.test/trials",
        contact_verified_date="2031-02-01",
    )
    assert lead["contact_status"] == "verified"
    assert lead["contact"] == LEAD["contact"]
    # dropping the verified date demotes it again
    out = _j(
        await tools.outreach_upsert_lead(
            env.ctx, lead={"contact_verified_date": None}, lead_id=lead["id"], expected_version=1
        )
    )
    assert out["lead"]["contact_status"] == "needs_verification"
    assert out["lead"]["contact"] is None


async def test_verified_contact_from_a_received_email(env):
    """Feedback 2026-12-15: a contact taken from a received e-mail counts as
    verified with the Gmail message id as its source (no public URL)."""
    lead = await _create(
        env,
        contact_source="Reply from the clinic",
        contact_source_gmail_message_id="msg0009xyz",
        contact_verified_date="2031-02-01",
    )
    assert lead["contact_status"] == "verified"
    assert lead["contact"] == LEAD["contact"]
    assert lead["contact_source_gmail_message_id"] == "msg0009xyz"
    # the id alone, without a verified date, is not enough
    out = _j(
        await tools.outreach_upsert_lead(
            env.ctx, lead={"contact_verified_date": None}, lead_id=lead["id"], expected_version=1
        )
    )
    assert out["lead"]["contact_status"] == "needs_verification"
    bad = _j(
        await tools.outreach_upsert_lead(
            env.ctx, lead={"contact_source_gmail_message_id": "not a gmail id!"},
            lead_id=lead["id"], expected_version=2,
        )
    )  # fmt: skip
    assert bad == {"error": "invalid_value", "field": "contact_source_gmail_message_id",
                   "detail": "a Gmail id"}  # fmt: skip


async def test_second_opinion_tumor_board_and_linkedin(env):
    for i, kind in enumerate(("second_opinion", "tumor_board"), start=1):
        lead = await _create(env, external_id=f"O-1{i}", lead_type=kind, channel="linkedin")
        assert lead["lead_type"] == kind
        assert lead["channel"] == "linkedin"
    msg = _j(
        await tools.outreach_add_message(
            env.ctx, lead_id="O-11",
            message={"external_id": "K-11", "message_date": "2031-03-02",
                     "direction": "sent", "channel": "linkedin"},
        )
    )  # fmt: skip
    assert msg["message"]["channel"] == "linkedin"


# ── optimistic locking ────────────────────────────────────────────────────


async def test_update_requires_expected_version_and_detects_conflict(env):
    lead = await _create(env)
    no_version = _j(await tools.outreach_upsert_lead(env.ctx, lead={"note": "x"}, lead_id="O-01"))
    assert no_version == {"error": "expected_version_required", "current_version": 1}
    ok = _j(
        await tools.outreach_upsert_lead(
            env.ctx, lead={"note": "Asked about the next slot"}, lead_id=lead["id"],
            expected_version=1, actor="dashboard",
        )
    )  # fmt: skip
    assert ok["status"] == "updated" and ok["lead"]["version"] == 2
    assert ok["changed"] == ["note"]
    assert ok["lead"]["updated_via"] == "dashboard"
    stale = _j(
        await tools.outreach_upsert_lead(
            env.ctx, lead={"note": "stale"}, lead_id=lead["id"], expected_version=1
        )
    )
    assert stale == {"error": "conflict", "current_version": 2}
    # upsert by a stored external_id is an update, too
    by_ext = _j(await tools.outreach_upsert_lead(env.ctx, lead={**LEAD, "city": "Southvale"}))
    assert by_ext["error"] == "expected_version_required"
    unchanged = _j(
        await tools.outreach_upsert_lead(
            env.ctx, lead={"note": "Asked about the next slot"}, lead_id="O-01", expected_version=2
        )
    )
    assert unchanged["status"] == "unchanged"
    async with env.db.db.execute("SELECT COUNT(*) FROM outreach_events") as cur:
        assert (await cur.fetchone())[0] == 2


async def test_set_stage_close_needs_reason_and_moves_stage_at(env):
    lead = await _create(env)
    no_reason = _j(
        await tools.outreach_set_stage(env.ctx, lead_id="O-01", stage="closed", expected_version=1)
    )
    assert no_reason["error"] == "missing_field" and no_reason["field"] == "close_reason"
    sent = _j(
        await tools.outreach_set_stage(
            env.ctx, lead_id="O-01", stage="sent_waiting", expected_version=1,
            waiting_on="response", next_step_date="2031-04-01",
        )
    )  # fmt: skip
    assert sent["lead"]["stage"] == "sent_waiting" and sent["lead"]["version"] == 2
    closed = _j(
        await tools.outreach_set_stage(
            env.ctx, lead_id=lead["id"], stage="closed", expected_version=2,
            close_reason="Study closed for enrolment", waiting_on="nobody",
        )
    )  # fmt: skip
    assert closed["lead"]["stage"] == "closed"
    history = _j(await tools.outreach_get(env.ctx, lead_id="O-01"))["history"]
    assert [h["action"] for h in history] == ["lead_created", "stage_set", "stage_set"]
    versions = [h["version"] for h in history]
    assert versions == list(range(1, len(history) + 1))
    bad = _j(
        await tools.outreach_set_stage(env.ctx, lead_id="O-01", stage="deleted", expected_version=3)
    )
    assert bad["error"] == "invalid_value"


# ── messages ──────────────────────────────────────────────────────────────

MESSAGE = {
    "external_id": "K-01",
    "message_date": "2031-03-12",
    "direction": "sent",
    "channel": "email",
    "sender": "caregiver@example.test",
    "recipient": "trials@nordvale-centre.example.test",
    "subject": "Second opinion request",
    "summary": "Asked whether the study still enrols.",
    "source_account": "work mailbox",
    "thread_id": "thr0001abc",
    "gmail_message_id": "msg0001abc",
}


async def test_add_message_is_idempotent_on_gmail_message_id(env):
    await _create(env)
    first = _j(await tools.outreach_add_message(env.ctx, lead_id="O-01", message=MESSAGE))
    assert first["status"] == "created"
    again = _j(
        await tools.outreach_add_message(
            env.ctx, lead_id="O-01", message={**MESSAGE, "external_id": "K-99"}
        )
    )
    assert again["status"] == "exists"
    assert again["message"]["id"] == first["message"]["id"]
    no_ids = {k: v for k, v in MESSAGE.items() if k not in ("gmail_message_id", "external_id")}
    third = _j(
        await tools.outreach_add_message(env.ctx, lead_id="O-01", message={
            **no_ids, "direction": "internal", "summary": "Called the office"})
    )  # fmt: skip
    assert third["status"] == "created" and third["message"]["direction"] == "internal"
    got = _j(await tools.outreach_get(env.ctx, lead_id="O-01"))
    assert len(got["messages"]) == 2


async def test_message_needs_date_and_direction(env):
    await _create(env)
    out = _j(await tools.outreach_add_message(env.ctx, lead_id="O-01", message={"subject": "x"}))
    assert out == {"error": "missing_field", "field": "message_date"}


# ── privacy refusals ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("over", "code"),
    [
        ({"note": "Patient 755101/1234 asked"}, "birth_number"),
        ({"date_of_birth": "2031-01-01"}, "birth_date_field"),
        ({"patient_dob": "2031-01-01"}, "birth_date_field"),
        ({"note": "Dátum narodenia: 1.2.2031"}, "birth_date_text"),
        ({"why_fits": "CEA 12.5 ng/ml since spring"}, "clinical_value"),
        ({"contact_private": True}, "private_contact"),
        ({"stage": "archived"}, "invalid_value"),
        ({"score_molecular": 26}, "invalid_value"),
        ({"note": "x" * (rules.TEXT_MAX + 1)}, "too_long"),
        ({"favourite_colour": "teal"}, "unknown_field"),
        ({"record_refs": {"document_ids": [1], "values": [3.2]}}, "unknown_field"),
    ],
)
async def test_privacy_and_validation_refusals(env, over, code):
    out = _j(await tools.outreach_upsert_lead(env.ctx, lead={**LEAD, **over}))
    assert out["error"] == code, out
    async with env.db.db.execute("SELECT COUNT(*) FROM outreach_leads") as cur:
        assert (await cur.fetchone())[0] == 0


async def test_webmail_contact_is_accepted_with_a_warning(env):
    """Maintainer decision 2026-12-06: a doctor may use a consumer webmail
    address for work; it is stored, with the warning code in the answer."""
    lead = {**LEAD, "contact": "ada.quillfeather@gmail.com"}
    out = _j(await tools.outreach_upsert_lead(env.ctx, lead=lead))
    assert out["status"] == "created", out
    assert out["warnings"] == ["personal_mail_domain"]


async def test_message_refuses_birth_number_and_clinical_value(env):
    await _create(env)
    for summary, code in (("Sent 755101/1234", "birth_number"), ("Hb 9.1 g/dl", "clinical_value")):
        out = _j(
            await tools.outreach_add_message(
                env.ctx, lead_id="O-01", message={**MESSAGE, "summary": summary}
            )
        )
        assert out["error"] == code


async def test_record_refs_only_the_patients_own_documents(env):
    own = await env.db.insert_document(make_doc(file_id="f-own"), patient_id=PRIMARY_TEST_UUID)
    foreign = await env.db.insert_document(make_doc(file_id="f-foreign"), patient_id=OTHER_UUID)
    bad = _j(
        await tools.outreach_upsert_lead(
            env.ctx, lead={**LEAD, "record_refs": {"document_ids": [foreign.id]}}
        )
    )
    assert bad["error"] == "unknown_document"
    lead = await _create(env, record_refs={"document_ids": [own.id], "fact_codes": ["CEA"]})
    assert lead["record_refs"] == {"document_ids": [own.id], "fact_codes": ["CEA"]}


# ── scope ─────────────────────────────────────────────────────────────────


async def test_foreign_patient_slug_is_denied_and_foreign_lead_not_found(env, admin):
    other = _j(await tools.outreach_upsert_lead(env.ctx, lead=LEAD, patient_slug=OTHER_SLUG))[
        "lead"
    ]
    with pytest.raises(ValueError, match="patient_slug"):
        await tools.outreach_list(env.ctx)  # admin without a slug
    token = _verified_caller_is_admin.set(False)
    try:
        with pytest.raises(ValueError, match="access denied"):
            await tools.outreach_list(env.ctx, patient_slug=OTHER_SLUG)
        # the bound (non-admin) patient cannot reach the other patient's lead by id
        assert _j(await tools.outreach_get(env.ctx, lead_id=other["id"]))["error"] == "not_found"
        assert _j(await tools.outreach_list(env.ctx))["count"] == 0
        operator = _j(await tools.outreach_upsert_lead(env.ctx, lead=LEAD, actor="operator"))
        assert operator["error"] == "invalid_value" and operator["field"] == "actor"
    finally:
        _verified_caller_is_admin.reset(token)


# ── list / due / summary ──────────────────────────────────────────────────


async def test_summary_due_and_list(env):
    a = await _create(env)
    await _create(env, external_id="O-02", institution="Invented Sponsor Ltd",
                  lead_type="sponsor", next_step_date="2031-05-01")  # fmt: skip
    await tools.outreach_add_message(env.ctx, lead_id="O-01", message=MESSAGE)
    await tools.outreach_add_message(
        env.ctx, lead_id="O-01",
        message={**MESSAGE, "external_id": "K-02", "gmail_message_id": "msg0002abc",
                 "direction": "received", "message_date": "2031-03-15"},
    )  # fmt: skip
    await tools.outreach_set_stage(env.ctx, lead_id=a["id"], stage="replied", expected_version=1)
    summary = _j(await tools.outreach_summary(env.ctx))
    assert summary["total"] == 2
    counts = summary["counts_by_stage"]
    assert list(counts) == list(rules.STAGES)
    assert {s for s, n in counts.items() if n} == {"candidate", "replied"}
    assert sum(counts.values()) == 2
    by_ext = {lead["external_id"]: lead for lead in summary["leads"]}
    assert by_ext["O-01"]["last_message"]["external_id"] == "K-02"
    assert by_ext["O-02"]["last_message"] is None
    # one call for the dashboard: the draft and the full message history
    assert [m["external_id"] for m in by_ext["O-01"]["messages"]] == ["K-01", "K-02"]
    assert by_ext["O-01"]["messages_omitted"] == 0
    assert by_ext["O-02"]["messages"] == []
    assert "draft_subject" in by_ext["O-01"] and "draft_text" in by_ext["O-01"]
    due = _j(await tools.outreach_due(env.ctx, until="2031-04-01"))
    assert [d["external_id"] for d in due["due"]] == ["O-01"]
    due_all = _j(await tools.outreach_due(env.ctx, until="2031-06-01"))
    assert [d["external_id"] for d in due_all["due"]] == ["O-01", "O-02"]
    assert _j(await tools.outreach_list(env.ctx, stage="replied"))["count"] == 1
    assert _j(await tools.outreach_list(env.ctx, stage="nope"))["error"] == "invalid_value"


# ── import ────────────────────────────────────────────────────────────────


async def test_import_dry_run_real_and_idempotent(env):
    leads = [LEAD, {**LEAD, "external_id": "O-02", "institution": "Invented Expert Clinic",
                    "lead_type": "expert", "stage_at": "2033-07-19"}]  # fmt: skip
    messages = [{**MESSAGE, "lead_external_id": "O-01"},
                {**MESSAGE, "external_id": "K-02", "gmail_message_id": "msg0002abc",
                 "lead_external_id": "O-02"}]  # fmt: skip
    dry = _j(await tools.outreach_import(env.ctx, leads=leads, messages=messages))
    assert dry["status"] == "dry_run"
    assert dry["leads"]["new"] == ["O-01", "O-02"] and dry["messages"]["new"] == ["K-01", "K-02"]
    async with env.db.db.execute("SELECT COUNT(*) FROM outreach_leads") as cur:
        assert (await cur.fetchone())[0] == 0
    real = _j(await tools.outreach_import(env.ctx, leads=leads, messages=messages, dry_run=False))
    assert real["status"] == "imported" and real["message_count"] == 2
    got = _j(await tools.outreach_get(env.ctx, lead_id="O-02"))
    assert got["lead"]["stage_at"].startswith("2033-07-19T")
    assert got["messages"][0]["external_id"] == "K-02"
    again = _j(await tools.outreach_import(env.ctx, leads=leads, messages=messages, dry_run=False))
    assert again["leads"]["new"] == [] and again["leads"]["skipped_existing"] == ["O-01", "O-02"]
    assert again["messages"]["skipped_existing"] == ["K-01", "K-02"]
    async with env.db.db.execute("SELECT COUNT(*) FROM outreach_messages") as cur:
        assert (await cur.fetchone())[0] == 2


async def test_import_with_an_invalid_item_writes_nothing(env):
    leads = [LEAD, {**LEAD, "external_id": "O-02", "note": "rodné číslo 755101/1234"}]
    out = _j(await tools.outreach_import(env.ctx, leads=leads, messages=[], dry_run=False))
    assert out["status"] == "refused"
    assert out["errors"] == [{"kind": "lead", "index": 1, "error": "birth_number", "field": "note"}]
    orphan = [{**MESSAGE, "lead_external_id": "O-77"}]
    out = _j(await tools.outreach_import(env.ctx, leads=[LEAD], messages=orphan, dry_run=False))
    assert out["errors"][0]["error"] == "unknown_lead"
    async with env.db.db.execute("SELECT COUNT(*) FROM outreach_leads") as cur:
        assert (await cur.fetchone())[0] == 0


# ── audit, surface, annotations, vocab ────────────────────────────────────


def test_audit_summary_keeps_no_free_text():
    args = {
        "lead": LEAD, "message": MESSAGE, "leads": [LEAD], "messages": [MESSAGE],
        "next_step": "Call the invented office", "close_reason": "Invented reason",
        "lead_id": 7, "expected_version": 3, "stage": "closed", "waiting_on": "nobody",
        "actor": "dashboard", "dry_run": False, "patient_slug": "q1b",
    }  # fmt: skip
    for tool in tools.OUTREACH_TOOLS:
        summary = summarize_args(args, tool)
        for key, value in args.items():
            if key in tools.OUTREACH_AUDIT_SAFE_ARGS:
                assert f"{key}={value}" in summary, (tool, key)
            else:
                assert f"{key}=<redacted" in summary, (tool, key)
    assert "Nordvale" not in summarize_args(args, "outreach_import")


def test_audit_enum_mirrors_and_vocab():
    from oncofiles import vocab

    assert ENUM_VALUES["stage"] == frozenset(rules.STAGES)
    assert ENUM_VALUES["waiting_on"] == frozenset(rules.WAITING_ON)
    assert ENUM_VALUES["actor"] == frozenset(rules.ACTORS)
    assert vocab.label("outreach_stage", "sent_waiting", "sk") == "Odoslané, čaká sa"
    assert [vocab.label("outreach_stage", s, "sk") for s in rules.STAGES] == [
        "Kandidát", "Návrh na schválenie", "Odoslané, čaká sa", "Odpovedali",
        "Čaká na spúšťač", "Uzavreté",
    ]  # fmt: skip


def test_tools_on_user_surface_with_annotations():
    from oncofiles.server import mcp

    listed = {t.name: t for t in asyncio.run(mcp.list_tools())}
    assert tools.OUTREACH_TOOLS <= USER_TOOLS
    for name in tools.OUTREACH_READ_TOOLS:
        assert listed[name].annotations.read_only_hint is True
    for name in tools.OUTREACH_WRITE_TOOLS:
        ann = listed[name].annotations
        assert ann.read_only_hint is False and ann.destructive_hint is False


def test_no_cloud_model_or_sending_in_outreach_code():
    from pathlib import Path

    src = Path(rules.__file__).parent
    for path in (src / "outreach.py", src / "tools" / "outreach.py",
                 src / "database" / "_outreach.py"):  # fmt: skip
        text = path.read_text()
        for needle in ("enhance", "_get_client", "anthropic", "send_mail", "mailer", "DELETE "):
            assert needle not in text, (path.name, needle)

"""How much one record can grow through the assistant tools
(``write_limits``): the next row over a limit is refused with a code and
nothing is written. Invented data only."""

from __future__ import annotations

import ast
import json
from dataclasses import replace
from pathlib import Path

import pytest

from oncofiles import write_limits
from oncofiles.audit_middleware import AuditMiddleware, _row_verdict, _write_audit_log
from oncofiles.constants import SYSTEM_NO_PATIENT
from oncofiles.mcp_errors import REASONS
from oncofiles.tools import care_workspace as care
from oncofiles.tools import clinical_records as records
from oncofiles.tools import fact_review, outreach, treatment
from tests.conftest import PRIMARY_TEST_UUID
from tests.test_1175_outreach_crm import LEAD
from tests.test_1496_agent_rules import RULE, _Ctx

SRC = Path(write_limits.__file__).parent


@pytest.fixture(autouse=True)
def _clean():
    write_limits._reset_for_tests()
    yield
    write_limits._reset_for_tests()


@pytest.fixture
def limit(monkeypatch):
    def _set(kind: str, **kw) -> None:
        small = replace(write_limits.LIMITS[kind], **kw)
        monkeypatch.setitem(write_limits.LIMITS, kind, small)

    return _set


async def _rows(db, table: str) -> int:
    async with db.db.execute(f"SELECT COUNT(*) FROM {table}") as cur:
        return (await cur.fetchone())[0]


def _rule(n: int) -> dict:
    return {**RULE, "external_id": f"r.limit-{n}"}


async def _called(db, tool: str, times: int = 1) -> None:
    """What the access log holds after ``times`` calls of a tool."""
    for _ in range(times):
        await _write_audit_log(db, "s", tool, "", 1, "ok", None, PRIMARY_TEST_UUID)


async def _add_record(ctx, **kw) -> dict:
    args = {"record_type": "vital", "source": "mcp-claude", "param": "Weight", "value_num": 61.0}
    return json.loads(await records.add_clinical_record(ctx, **{**args, **kw}))


@pytest.mark.parametrize("kind", sorted(write_limits.LIMITS))
async def test_every_limit_counts_in_the_real_schema(db, kind):
    assert await write_limits.refusal(db, PRIMARY_TEST_UUID, kind) is None
    limit = write_limits.LIMITS[kind]
    adding = limit.day + limit.rows + 1
    over = await write_limits.refusal(db, PRIMARY_TEST_UUID, kind, adding=adding)
    assert over["error"] in ("record_limit", "daily_limit") and over["error"] in REASONS


async def test_care_rows_and_imports(db, limit):
    ctx = _Ctx(db)
    limit("agent_rules", rows=2)
    dry = json.loads(await care.agent_rules_import(ctx, [_rule(n) for n in range(3)]))
    assert dry["error"] == "record_limit"  # already the dry run says so
    real = json.loads(
        await care.agent_rules_import(ctx, [_rule(n) for n in range(3)], dry_run=False)
    )
    assert real["error"] == "record_limit" and await _rows(db, "agent_rules") == 0
    await care.agent_rules_import(ctx, [_rule(0), _rule(1)], dry_run=False)
    assert json.loads(await care.agent_rules_upsert(ctx, item=_rule(2)))["error"] == "record_limit"
    # a stored row can still be changed
    changed = {"external_id": "r.limit-0", "title": "Iný názov"}
    done = json.loads(await care.agent_rules_upsert(ctx, item=changed, expected_version=1))
    assert done["updated"] and await _rows(db, "agent_rules") == 2


async def test_changes_of_one_row_count_toward_the_day(db, limit):
    ctx = _Ctx(db)
    limit("agent_rules", day=2)
    await care.agent_rules_upsert(ctx, item=_rule(0))
    for version, code in ((1, None), (2, "daily_limit")):
        item = {"external_id": "r.limit-0", "title": f"Názov {version}"}
        out = json.loads(await care.agent_rules_upsert(ctx, item=item, expected_version=version))
        assert out.get("error") == code
    await db.db.execute(  # two days later
        "UPDATE care_events SET created_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-2 days')"
    )
    await db.db.commit()
    assert json.loads(await care.agent_rules_upsert(ctx, item=_rule(1)))["created"]


async def test_outreach(db, limit):
    ctx = _Ctx(db)
    limit("outreach_leads", rows=1)
    assert "error" not in json.loads(await outreach.outreach_upsert_lead(ctx, lead=LEAD))
    more = {**LEAD, "external_id": "O-77"}
    assert json.loads(await outreach.outreach_upsert_lead(ctx, lead=more))["error"] == (
        "record_limit"
    )
    out = json.loads(await outreach.outreach_import(ctx, [more], dry_run=False))
    assert out["status"] == "refused" and out["error"] == "record_limit"
    assert await _rows(db, "outreach_leads") == 1


async def _from_document(db) -> int:
    """A value the document pipeline stored, with many audit rows of its own."""
    cur = await db.db.execute(
        "INSERT INTO clinical_records (patient_id, record_type, source, extracted_by, "
        "verification) VALUES (?, 'lab', 'curated', 'rule', 'machine')",
        (PRIMARY_TEST_UUID,),
    )
    for _ in range(5):
        await db.db.execute(
            "INSERT INTO clinical_record_audit (record_id, action, source, changed_by) "
            "VALUES (?, 'update', 'curated', 'assistant:pretended')",
            (cur.lastrowid,),
        )
    await db.db.commit()
    return cur.lastrowid


async def test_record_changes_count_by_the_servers_own_log(db, limit):
    """Whatever ``source`` / ``changed_by`` say, and whoever made the record."""
    ctx = _Ctx(db)
    limit("clinical_records", day=2)
    own = (await _add_record(ctx))["id"]
    read = await _from_document(db)
    await _called(db, "update_clinical_record", 2)
    refused = [
        await _add_record(ctx),
        json.loads(
            await records.update_clinical_record(
                ctx, record_id=read, source="curated", status="active", changed_by="pipeline"
            )
        ),
        json.loads(await fact_review.verify_fact(ctx, fact_id=read)),
        json.loads(await fact_review.unverify_fact(ctx, fact_id=read)),
        json.loads(await fact_review.correct_fact(ctx, fact_id=read, reason="x", value_num=3.0)),
    ]
    assert {o["error"] for o in refused} == {"daily_limit"}
    # deleting is never refused, bringing back is
    gone = json.loads(await records.delete_clinical_record(ctx, record_id=own, source="manual"))
    assert "error" not in gone
    back = json.loads(await records.restore_clinical_record(ctx, record_id=own, source="manual"))
    assert back["error"] == "daily_limit"


async def test_values_read_from_documents_use_up_nothing(db, limit):
    limit("clinical_records", day=1, rows=1)
    await _from_document(db)
    assert (await _add_record(_Ctx(db)))["status"] == "created"


async def test_treatment_event_changes_count_too(db, limit):
    ctx = _Ctx(db)
    limit("treatment_events", day=2)
    event = json.loads(
        await treatment.add_treatment_event(
            ctx, event_date="2028-02-01", event_type="consult", title="Kontrola"
        )
    )["id"]
    await _called(db, "update_treatment_event", 2)
    out = json.loads(await treatment.update_treatment_event(ctx, event, title="Iná"))
    assert out["error"] == "daily_limit"
    assert json.loads(await treatment.delete_treatment_event(ctx, event))["deleted"]
    back = json.loads(await treatment.restore_treatment_event(ctx, event))
    assert back["error"] == "daily_limit"


async def test_notes_and_treatment_events(db, limit):
    ctx = _Ctx(db)
    target = (await _add_record(ctx))["id"]
    limit("clinical_record_notes", rows=1)
    limit("treatment_events", rows=1)
    notes, events = [], []
    for _ in range(2):
        notes.append(
            json.loads(await records.add_clinical_record_note(ctx, target, "text", "mcp-claude"))
        )
        events.append(
            json.loads(
                await treatment.add_treatment_event(
                    ctx, event_date="2028-02-01", event_type="consult", title="Kontrola"
                )
            )
        )
    assert [n.get("error") for n in notes] == [None, "record_limit"]
    assert [e.get("error") for e in events] == [None, "record_limit"]


async def test_one_call_carries_a_bounded_text(db):
    ctx = _Ctx(db)
    big = "á" * write_limits.TEXT_MAX_BYTES  # two bytes each
    target = (await _add_record(ctx))["id"]
    event = json.loads(
        await treatment.add_treatment_event(
            ctx, event_date="2028-02-01", event_type="consult", title="K"
        )
    )["id"]
    value = await _from_document(db)
    outs = [
        await _add_record(ctx, value_text=big),
        *[
            json.loads(raw)
            for raw in (
                await records.add_clinical_record_note(ctx, target, big, "mcp-claude"),
                await records.update_clinical_record(
                    ctx, record_id=target, source="mcp-claude", value_text=big
                ),
                await records.delete_clinical_record(
                    ctx, record_id=target, source="mcp-claude", reason=big
                ),
                await treatment.add_treatment_event(
                    ctx, event_date="2028-02-01", event_type="consult", title="K", notes=big
                ),
                await treatment.update_treatment_event(ctx, event, notes=big),
                await treatment.delete_treatment_event(ctx, event, deleted_by=big),
                await fact_review.verify_fact(ctx, fact_id=value, note=big),
                await fact_review.unverify_fact(ctx, fact_id=value, note=big),
                await fact_review.correct_fact(ctx, fact_id=value, reason=big, value_num=3.0),
            )
        ],
    ]
    assert [o.get("error") for o in outs] == ["too_long"] * len(outs)


async def test_reviews_log_short_ids_and_a_bounded_number_of_refusals(db, monkeypatch):
    ctx = _Ctx(db)

    async def own_rows() -> list[str]:
        async with db.db.execute(
            "SELECT input_summary FROM activity_log WHERE agent_id = 'mcp'"
        ) as cur:
            return [r[0] for r in await cur.fetchall()]

    out = json.loads(await fact_review.verify_fact(ctx, fact_id="f" * 5_000))
    assert out["error"] == "not_found"
    [row] = await own_rows()
    assert len(row) < 200
    huge = "f" * (write_limits.TEXT_MAX_BYTES + 1)
    raw = await fact_review.verify_fact(ctx, fact_id=huge)
    assert json.loads(raw)["error"] == "too_long" and len(raw) < 200
    assert len(await own_rows()) == 1  # a refusal by a limit adds no row of its own
    monkeypatch.setattr(write_limits, "LOG_ROWS_PER_CALLER_DAY", 3)
    for _ in range(8):
        with pytest.raises(ValueError):
            await fact_review.verify_fact(ctx, fact_id=1, patient_slug="nobody-here")
    assert len(await own_rows()) == 1 + 4  # three, then every third one


# ── access log ──────────────────────────────────────────────────────────────


def _stored(n: int, *, auth="oauth", caller="caller-a", status="ok", pid=SYSTEM_NO_PATIENT):
    """Which of ``n`` calls get a row: the row's note, or None."""
    verdicts = [_row_verdict(pid, auth, caller, None, status) for _ in range(n)]
    return [note if keep else None for keep, note in verdicts]


def test_calls_without_a_record_write_a_bounded_number_of_rows(monkeypatch):
    monkeypatch.setattr(write_limits, "LOG_ROWS_PER_CALLER_DAY", 20)
    rows = _stored(200)
    assert rows[:19] == [""] * 19 and "20 calls" in rows[19]
    later = [r for r in rows[20:] if r is not None]
    assert len(later) == 9 and "200 calls" in later[-1]  # a long series stays visible
    assert _stored(1, caller="caller-b") == [""]  # everybody has their own
    assert write_limits.storage_status("/nowhere/x.db")["log_rows_not_written_today"] == 171


def test_ordinary_calls_never_push_out_a_refusal_or_the_operator(monkeypatch, caplog):
    monkeypatch.setattr(write_limits, "LOG_ROWS_PER_CALLER_DAY", 20)
    _stored(200)
    assert _stored(1, status="error") == [""]
    assert set(_stored(50, pid=PRIMARY_TEST_UUID)) == {""}
    for auth in ("static_bearer", "stdio"):
        assert set(_stored(50, auth=auth, caller=None)) == {""}
    with caplog.at_level("WARNING"):
        _stored(100, status="error")
    assert caplog.text.count("failed calls without a record") == 1 and "caller-a" not in caplog.text
    status = write_limits.storage_status("/nowhere/x.db")
    assert status["callers_with_many_failed_calls_today"] == 1


async def test_the_row_at_the_limit_says_how_many_calls_there_were(db, monkeypatch):
    import asyncio

    from oncofiles import audit_middleware
    from tests.test_audit_middleware import _make_context

    monkeypatch.setattr(write_limits, "LOG_ROWS_PER_CALLER_DAY", 2)

    async def call_next(_ctx):
        return "done"

    for _ in range(3):
        await AuditMiddleware().on_call_tool(_make_context("whoami", db=db), call_next)
        await asyncio.gather(*list(audit_middleware._audit_tasks))
    async with db.db.execute("SELECT input_summary FROM activity_log ORDER BY id") as cur:
        stored = [r[0] for r in await cur.fetchall()]
    assert len(stored) == 2
    assert ["calls of this caller today" in s for s in stored] == [False, True]


def test_the_log_count_starts_again_each_day_and_is_bounded(monkeypatch):
    monkeypatch.setattr(write_limits, "LOG_ROWS_PER_CALLER_DAY", 2)
    monkeypatch.setattr(write_limits, "_MAX_CALLERS", 3)
    day = 86_400.0

    def row(caller, now):
        return write_limits.log_row(caller, failed=False, now=now)[0]

    assert [row("a", day) for _ in range(3)] == [True, True, False]
    assert row("a", 2 * day)
    for n in range(50):
        row(f"x{n}", 2 * day)
    assert len(write_limits._log_counts) <= 5


# ── readiness ───────────────────────────────────────────────────────────────


def test_storage_status(tmp_path, monkeypatch):
    path = tmp_path / "x.db"
    path.write_bytes(b"0" * (2 * 1024 * 1024))
    monkeypatch.setattr(write_limits, "FREE_ALERT_BYTES", 0)
    status = write_limits.storage_status(str(path))
    assert status["db_mb"] == 2 and status["free_mb"] > 0 and not status["alerting"]
    monkeypatch.setattr(write_limits, "DB_ALERT_BYTES", 1024)
    assert write_limits.storage_status(str(path))["alerting"]
    assert write_limits.storage_status("/nowhere/x.db")["alerting"]  # unknown is not fine


# ── lock ────────────────────────────────────────────────────────────────────

GROWING = {
    "care_insert", "care_update", "care_import", "outreach_insert_lead", "outreach_update_lead",
    "outreach_insert_message", "outreach_import_rows", "insert_clinical_record",
    "update_clinical_record", "restore_clinical_record", "insert_clinical_record_note",
    "insert_treatment_event", "update_treatment_event", "restore_treatment_event",
    "record_lesion_link_review",
}  # fmt: skip
# not an assistant's call, or with limits of its own
OWN_LIMITS: set[tuple[str, str]] = set()


def test_every_tool_that_adds_rows_asks_first():
    missing = set()
    for path in sorted((SRC / "tools").glob("*.py")):
        for fn in ast.parse(path.read_text(encoding="utf-8")).body:
            if not isinstance(fn, ast.AsyncFunctionDef):
                continue
            called = {
                n.func.attr
                for n in ast.walk(fn)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            }
            if called & GROWING and "refusal" not in called:
                missing.add((path.name, fn.name))
    assert missing == OWN_LIMITS

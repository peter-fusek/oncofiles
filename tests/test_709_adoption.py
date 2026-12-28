"""#709 phase B: the admin adoption view, the weekly digest, the retention loop.

Synthetic values only (invented names, slugs and dates 2031+).
"""

from __future__ import annotations

import asyncio
import inspect
import json
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from oncofiles import (
    adoption,
    adoption_digest,
    adoption_digest_mail,
    adoption_retention,
    adoption_sql,
    job_dryrun,
    scheduled_jobs,
    server,
    usage,
)
from oncofiles.database import Database
from tests.helpers import PRIMARY_TEST_UUID


def ts(day: str, clock: str = "11:00:00") -> str:
    """An ISO UTC instant from a date and a clock (synthetic)."""
    return day + "T" + clock + "Z"


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


NOW = utc("2031-03-10 09:00")  # a Monday morning in Bratislava


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    for env in (
        "ADOPTION_RETENTION_MODE",
        "ADOPTION_DIGEST_ENABLED",
        "ADOPTION_DIGEST_NAMES",
        "NOTIFY_TO_EMAIL",
    ):
        monkeypatch.delenv(env, raising=False)
    adoption_retention._reset_for_tests()
    adoption_digest._reset_for_tests()
    usage._reset_for_tests()
    yield
    adoption_retention._reset_for_tests()
    adoption_digest._reset_for_tests()


async def _log(db: Database, *, at: str, tool="search_documents", agent="auto",
               auth="oauth", kind="claude", result="", channel="", status="ok",
               caller="h1", pid=PRIMARY_TEST_UUID) -> None:  # fmt: skip
    await db.db.execute(
        "INSERT INTO activity_log (session_id, agent_id, tool_name, status, patient_id, "
        "auth_method, caller_email_hash, client_kind, result, channel, created_at) "
        "VALUES ('s', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (agent, tool, status, pid, auth, caller, kind, result, channel, at),
    )
    await db.db.commit()


async def _set_patient(db: Database) -> None:
    await db.db.execute(
        "UPDATE patients SET slug = 'nova-synthetic', display_name = 'Nora Synthetic', "
        "created_at = ? WHERE patient_id = ?",
        (ts("2031-02-20", "08:00:00"), PRIMARY_TEST_UUID),
    )
    await db.db.commit()


# ── sql helpers ──────────────────────────────────────────────────────────


def test_cutoffs():
    assert adoption_sql.activity_cutoff(NOW) == ts("2030-09-11", "09:00:00")
    assert adoption_sql.usage_cutoff(NOW) == "2030-02-10"
    end_of_march = date.fromisoformat("2031-03-31")
    assert adoption_sql.months_back(end_of_march, 1) == date.fromisoformat("2031-02-28")
    mid_january = date.fromisoformat("2031-01-15")
    assert adoption_sql.months_back(mid_january, 13) == date.fromisoformat("2029-12-15")


def test_sql_module_imports_nothing_from_oncofiles():
    src = inspect.getsource(adoption_sql)
    assert "from oncofiles" not in src and "import oncofiles" not in src


def test_people_filter_excludes_operator_and_poll_tools():
    assert "static_bearer" not in adoption_sql.PEOPLE_AUTH_METHODS
    assert set(adoption_sql.POLL_TOOLS) == {"curated_reocr_status", "curated_folder_status"}
    for tool in adoption_sql.POLL_TOOLS:
        assert tool in adoption_sql.PEOPLE_MCP_WHERE


# ── overview ─────────────────────────────────────────────────────────────


async def test_overview_counts_people_only(db: Database):
    await _set_patient(db)
    await _log(db, at=ts("2031-03-09", "10:00:00"), kind="claude")
    await _log(db, at=ts("2031-03-09", "11:00:00"), kind="chatgpt", status="error")
    await _log(db, at=ts("2031-03-08", "11:00:00"), auth="static_bearer", kind="bearer")
    await _log(db, at=ts("2031-03-08", "11:00:00"), tool="curated_folder_status")
    await _log(db, at=ts("2031-03-07", "11:00:00"), tool="chat_turn", agent="chat",
               auth="dashboard_session", kind="", result="answered", channel="dashboard",
               caller="h2")  # fmt: skip
    await _log(db, at=ts("2031-03-07", "11:00:00"), tool="chat_turn", agent="chat-scorecard",
               auth="scorecard", kind="", result="error", channel="scorecard",
               caller=None)  # fmt: skip
    await usage.record(db, PRIMARY_TEST_UUID, "session", day="2031-03-10")
    await usage.record(db, PRIMARY_TEST_UUID, "doc_detail_open", day="2031-03-01")  # week 2
    data = await adoption.overview(db, weeks=2, now=NOW)
    (p,) = [x for x in data["patients"] if x["patient_id"] == PRIMARY_TEST_UUID]
    assert p["display_name"] == "Nora Synthetic" and p["slug"] == "nova-synthetic"
    assert p["mcp_by_client"] == {"chatgpt": 1, "claude": 1}
    assert p["chat_by_result"] == {"answered": 1}
    assert p["usage"] == {"session": 1}
    first_week, this_week = data["weeks"]
    assert first_week == "2031-W10"
    assert this_week == "2031-W11"
    # two active days in the first week (Friday, Sunday), one in the second (Monday)
    assert p["weekly_active_days"] == [2, 1]
    t = data["totals"]
    assert (t["mcp_calls"], t["mcp_errors"]) == (2, 1)
    assert t["error_rate"] == 0.5
    assert t["top_tools"] == [{"tool": "search_documents", "calls": 2}]
    assert t["wau"] == 2 and t["mau"] == 2
    assert t["chat_turns"] == 1
    f = p["funnel"]
    assert f["first_oauth_mcp_at"] == ts("2031-03-08", "11:00:00")
    assert f["first_chat_at"] == ts("2031-03-07", "11:00:00")
    assert f["active_week2"] is True  # the counter in the second week after creation
    json.dumps(data)


async def test_week2_unknown_while_it_is_not_over(db: Database):
    await db.db.execute(
        "UPDATE patients SET created_at = ? WHERE patient_id = ?",
        (ts("2031-03-05", "08:00:00"), PRIMARY_TEST_UUID),
    )
    await db.db.commit()
    data = await adoption.overview(db, weeks=1, now=NOW)
    (p,) = [x for x in data["patients"] if x["patient_id"] == PRIMARY_TEST_UUID]
    assert p["funnel"]["active_week2"] is None


def test_weeks_are_clamped():
    assert adoption.clamp_weeks("x") == adoption.WEEKS_DEFAULT
    assert adoption.clamp_weeks(0) == 1
    assert adoption.clamp_weeks(99) == adoption.WEEKS_MAX


def _req():
    request = MagicMock()
    request.query_params = {"weeks": "4"}
    return request


async def test_route_is_admin_only(db: Database):
    from starlette.responses import JSONResponse

    refusal = JSONResponse({"error": "admin only"}, status_code=403)
    with patch.object(server, "_require_admin", return_value=refusal):
        resp = await server.api_admin_adoption(_req())
    assert resp.status_code == 403


async def test_route_answers_the_overview(db: Database):
    request = _req()
    request.app.state.fastmcp_server._lifespan_result = {"db": db}
    with patch.object(server, "_require_admin", return_value=None):
        resp = await server.api_admin_adoption(request)
    body = json.loads(resp.body)
    assert resp.status_code == 200 and len(body["weeks"]) == 4
    assert resp.headers["cache-control"] == "no-store"


# ── retention ────────────────────────────────────────────────────────────


async def test_retention_off_by_default_touches_nothing(db: Database):
    await _log(db, at=ts("2029-01-01", "00:00:00"))
    out = await adoption_retention.adoption_retention_iteration(db, asyncio.Semaphore(1), now=NOW)
    assert out == {"mode_off": 1}
    async with db.db.execute("SELECT COUNT(*) FROM activity_log") as cur:
        assert (await cur.fetchone())[0] == 1


async def test_retention_report_and_on(db: Database, monkeypatch):
    await _log(db, at=ts("2030-09-01", "00:00:00"))  # older than 180 days
    await _log(db, at=ts("2031-03-01", "00:00:00"))  # kept
    await usage.record(db, PRIMARY_TEST_UUID, "export", day="2030-01-31")  # > 13 months
    await usage.record(db, PRIMARY_TEST_UUID, "export", day="2030-06-01")  # kept
    monkeypatch.setenv("ADOPTION_RETENTION_MODE", "report")
    sem = asyncio.Semaphore(1)
    out = await adoption_retention.adoption_retention_iteration(db, sem, now=NOW)
    assert out["would_delete_activity"] == 1 and out["would_delete_usage"] == 1
    monkeypatch.setenv("ADOPTION_RETENTION_MODE", "on")
    out = await adoption_retention.adoption_retention_iteration(db, sem, now=NOW)
    assert (out["activity_deleted"], out["usage_deleted"]) == (1, 1)
    async with db.db.execute("SELECT COUNT(*) FROM activity_log") as cur:
        assert (await cur.fetchone())[0] == 1
    async with db.db.execute("SELECT usage_date FROM usage_daily") as cur:
        assert [r[0] for r in await cur.fetchall()] == ["2030-06-01"]


def test_unknown_mode_is_off(monkeypatch):
    monkeypatch.setenv("ADOPTION_RETENTION_MODE", "yes")
    assert adoption_retention.retention_mode() == "off"


async def test_retention_deletes_in_chunks(db: Database, monkeypatch):
    monkeypatch.setattr(adoption_sql, "CHUNK_ROWS", 2)
    for i in range(5):
        await _log(db, at=ts(f"2030-01-0{i + 1}"))
    n = await db.delete_expired_activity_log(activity_cutoff=ts("2031-01-01", "00:00:00"))
    assert n == 5


def test_dry_run_counts_the_same_rows(tmp_path):
    import sqlite3

    path = tmp_path / "copy.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE activity_log (id INTEGER PRIMARY KEY, created_at TEXT);"
        "CREATE TABLE usage_daily (id INTEGER PRIMARY KEY, usage_date TEXT);"
        "INSERT INTO usage_daily (usage_date) VALUES ('2029-01-01'), ('2031-03-01');"
    )
    for day in ("2030-01-01", "2031-03-01"):
        conn.execute("INSERT INTO activity_log (created_at) VALUES (?)", (ts(day),))
    conn.commit()
    conn.close()
    report = job_dryrun.run("adoption_retention", path, now=NOW.isoformat())
    assert report["would_delete_activity"] == 1
    assert report["would_delete_usage"] == 1
    assert report["activity_keep_days"] == 180 and report["usage_keep_months"] == 13


def test_loops_are_registered():
    for job_id in (adoption_retention.JOB_ID, adoption_digest.JOB_ID):
        assert job_id in scheduled_jobs.CATALOGUE
        assert job_id in scheduled_jobs.INTERVAL_LOOPS
    src = inspect.getsource(server.lifespan)
    assert 'local_only_task("adoption_retention"' in src
    assert 'local_only_task("adoption_digest"' in src


# ── digest ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("now", "week"),
    [
        (utc("2031-03-10 05:59"), None),  # before seven, Bratislava winter time
        (utc("2031-03-10 06:00"), "2031-W11"),
        (utc("2031-03-12 06:00"), "2031-W11"),  # catch-up mid-week
        (utc("2031-07-07 05:00"), "2031-W28"),  # seven, Bratislava summer time
        (utc("2031-07-07 04:59"), None),
    ],
)
def test_due_week(now, week):
    assert adoption_digest.due_week(now) == week


LAST_DAY = "9. 3."
WEEK = f"3. – {LAST_DAY}"


def _row(name="Nora Synthetic", slug="nova-synthetic", **over):
    return {
        "slug": slug, "display_name": name, "trial": False, "is_new": False,
        "active_days": 6, "ai_calls": 4417,
        "chat_turns": 58, "web_visits": 73,
        "review": 0,
    } | over  # fmt: skip


def _data(*rows, **over):
    return {
        "first": date(2031, 3, 3), "last": date(2031, 3, 9),
        "people": 2,
        "people_before": 1,
        "people_30d": 5,
        "ai_calls": 12760, "ai_calls_before": 12796, "ai_errors": 0,
        "chat_turns": 58, "chat_turns_before": 58,
        "chat_errors": 0, "documents": 1,
        "documents_before": 0, "patients": list(rows) or [_row()],
    } | over  # fmt: skip


def _mail(data, names=True, news=()):
    return adoption_digest_mail.digest_mail(
        data, names=names, news=list(news), admin_url="https://example.test/dashboard/admin"
    )


def test_digest_uses_slugs_unless_names_are_on():
    for part in _mail(_data(), names=False):
        assert "Nora Synthetic" not in part
    _s, text, html = _mail(_data(), names=False)
    assert "nova-synthetic" in text and "nova-synthetic" in html
    _s, text, html = _mail(_data(), names=True)
    assert "Nora Synthetic" in text and "Nora Synthetic" in html
    assert "nova-synthetic" not in text + html
    assert "aktívne dni 6, cez AI asistenta 4 417" in text
    assert "otázky v chate 58, návštevy webu 73" in text


def test_digest_reads_like_a_letter_not_like_a_log():
    subject, text, html = _mail(_data())
    assert subject == f"Oncofiles {WEEK}: 2 ľudia, 12 760 použití cez AI asistenta"
    assert "Minulý týždeň Oncofiles používali 2 ľudia, za posledných 30 dní 5 ľudí." in text
    assert "AI asistenti aj chat odpovedali bez chýb." in text
    assert "Nič nečaká." in text
    assert "Ľudia: 2 (o 1 viac)" in text
    assert "Použitia cez AI asistenta: 12 760 (o 36 menej)" in text
    assert "Otázky v chate: 58 (bez zmeny)" in text
    for part in (subject, text, html):
        assert "MCP" not in part and "2031-W" not in part and "2031-03" not in part
        assert "|" not in part and "border-left" not in part
    assert html.startswith("<!DOCTYPE html>") and "<th " in html and "NBSP" not in html


def test_digest_names_what_needs_a_look():
    held = _data(
        _row(review=2),
        _row("Ivan Synthetic", "ivan-synthetic", review=1),
        ai_errors=3,
        chat_errors=1,
    )
    _s, text, _h = _mail(held)
    assert "AI asistent dostal chybu pri 3 z 12 760 použití." in text
    assert "Chat skončil chybou pri 1 z 58 otázok." in text
    assert "Na kontrolu čakajú 3 dokumenty: " in text
    assert "Nora Synthetic 2, Ivan Synthetic 1." in text
    assert "bez chýb" not in text and "Nič nečaká" not in text
    _s, text, _h = _mail(_data(_row(review=1)))
    assert "Na kontrolu čaká 1 dokument: Nora Synthetic." in text


def test_digest_folds_idle_records_and_zero_cells():
    rows = [_row(web_visits=0), _row("Ivan Synthetic", "ivan", active_days=0),
            _row("Eva Synthetic", "eva", active_days=0, is_new=True)]  # fmt: skip
    _s, text, html = _mail(_data(*rows))
    assert "Bez aktivity: Ivan Synthetic, Eva Synthetic." in text
    assert "návštevy webu" not in text  # a zero is left out of the text part
    assert html.count("<tr><td style=") >= 1 and ">–</td>" in html
    assert "Pribudol 1 nový záznam." in text


def test_digest_of_a_quiet_week():
    zero = {k: 0 for k in _data() if k not in ("first", "last", "patients")}
    subject, text, _h = _mail(_data(_row(active_days=0), **zero))
    assert subject == f"Oncofiles {WEEK}: bez aktivity"
    assert "Minulý týždeň Oncofiles nikto nepoužil." in text
    assert "bez chýb" not in text


def test_digest_escapes_names_and_caps_the_list():
    rows = [_row(f"R{i} <b>", f"r{i}") for i in range(12)]
    news = [(f"Novinka {i}", f"https://example.test/{i}") for i in range(5)]
    _s, text, html = _mail(_data(*rows), news=news)
    assert "<b>" not in html and "&lt;b&gt;" in html
    assert "A ďalšie aktívne záznamy: 2." in text
    assert "Novinka 2" in text and "Novinka 3" not in text


@pytest.mark.parametrize(
    ("first", "last", "text"),
    [
        (date(2031, 3, 3), date(2031, 3, 9), f"{WEEK} 2031"),
        (date(2031, 9, 29), date(2031, 10, 5), "29. 9. – 5. 10. 2031"),
        (date(2031, 12, 29), date(2032, 1, 4), "29. 12. 2031 – 4. 1. 2032"),
    ],
)
def test_period(first, last, text):
    assert adoption_digest_mail.period(first, last).replace("\u00a0", " ") == text


async def test_week_is_the_last_finished_week_next_to_the_one_before(db: Database):
    """NOW is a Monday: its own day never counts, the week before it does."""
    await _set_patient(db)
    await _log(db, at=ts("2031-03-10", "08:00:00"))  # today: next week's mail
    await _log(db, at=ts("2031-03-09", "23:59:59"))
    await _log(db, at=ts("2031-03-03", "00:00:00"), status="error", caller="h2")
    await _log(db, at=ts("2031-03-02", "23:59:59"), caller="h3")  # the week before
    await _log(db, at=ts("2031-02-23", "12:00:00"), caller="h4")  # older: only the 30 days
    await _log(db, at=ts("2031-03-05", "11:00:00"), auth="static_bearer", kind="bearer")
    await _log(db, at=ts("2031-03-05", "11:00:00"), tool="chat_turn", agent="chat",
               auth="dashboard_session", kind="", result="error", channel="dashboard")  # fmt: skip
    await usage.record(db, PRIMARY_TEST_UUID, "session", day="2031-03-04")
    data = await adoption.week(db, now=NOW)
    assert (data["first"], data["last"]) == (date(2031, 3, 3), date(2031, 3, 9))
    assert (data["ai_calls"], data["ai_calls_before"]) == (2, 1)
    assert (data["ai_errors"], data["chat_errors"]) == (1, 1)
    assert data["chat_turns"] == 1
    assert (data["people"], data["people_before"]) == (2, 1)
    assert data["people_30d"] == 4
    (p,) = [x for x in data["patients"] if x["slug"] == "nova-synthetic"]
    assert (p["active_days"], p["ai_calls"]) == (4, 2)
    assert p["web_visits"] == 1
    assert p["review"] == 0 and p["is_new"] is False


async def test_rearm_sends_once_more_tomorrow_then_goes_on_weekly(db: Database, monkeypatch):
    monkeypatch.setenv("ADOPTION_DIGEST_ENABLED", "true")
    monkeypatch.setenv("NOTIFY_TO_EMAIL", "ops.synthetic@example.invalid")
    sem = asyncio.Semaphore(1)
    send = AsyncMock(return_value=True)

    async def run(at):
        return await adoption_digest.adoption_digest_iteration(db, sem, now=utc(at))

    with patch("oncofiles.mailer.send_mail", send):
        assert (await run("2031-03-10 06:00"))["sent"] == 1  # Monday
        dry = await adoption_digest.rearm(db, now=NOW)
        assert dry == {"result": "would_rearm", "resend_on": "2031-03-11"}
        assert await run("2031-03-10 10:00") == {"already_sent": 1}
        out = await adoption_digest.rearm(db, dry_run=False, now=NOW)
        assert out["result"] == "rearmed"
        adoption_digest._state["sent_week"] = None  # a restart the same evening
        assert await run("2031-03-10 21:00") == {"not_due": 1}
        assert (await run("2031-03-11 06:00"))["sent"] == 1  # Tuesday
        assert await run("2031-03-12 06:00") == {"already_sent": 1}
        assert (await run("2031-03-17 06:00"))["sent"] == 1  # the next Monday
    assert send.await_count == 3
    subjects = [c.args[1] for c in send.await_args_list]
    monday, tuesday, next_monday = subjects
    assert monday == tuesday != next_monday


async def test_rearm_is_refused_while_the_digest_is_off(db: Database):
    out = await adoption_digest.rearm(db, dry_run=False, now=NOW)
    assert out == {"result": "refused", "code": "disabled"}


def test_names_switch_needs_the_exact_value(monkeypatch):
    for value, on in (("true", True), ("True", False), ("1", False), ("", False)):
        monkeypatch.setenv("ADOPTION_DIGEST_NAMES", value)
        assert adoption_digest.digest_names() is on


async def test_digest_disabled_by_default(db: Database):
    out = await adoption_digest.adoption_digest_iteration(db, asyncio.Semaphore(1), now=NOW)
    assert out == {"disabled": 1}


async def test_digest_sends_once_per_week_and_survives_a_restart(db: Database, monkeypatch):
    monkeypatch.setenv("ADOPTION_DIGEST_ENABLED", "true")
    monkeypatch.setenv("NOTIFY_TO_EMAIL", "ops.synthetic@example.invalid")
    await _set_patient(db)
    send = AsyncMock(return_value=True)
    sem = asyncio.Semaphore(1)
    with patch("oncofiles.mailer.send_mail", send):
        assert (await adoption_digest.adoption_digest_iteration(db, sem, now=NOW))["sent"] == 1
        adoption_digest._state["sent_week"] = None  # a restart forgets the memory marker
        out = await adoption_digest.adoption_digest_iteration(db, sem, now=NOW)
    assert out == {"already_sent": 1}
    assert send.await_count == 1
    _to, subject, body = send.await_args.args
    assert WEEK in subject and "nova-synthetic" in body and "Nora Synthetic" not in body
    assert "nova-synthetic" in send.await_args.kwargs["html"]
    assert send.await_args.kwargs["tags"] == ["adoption_digest"]


async def test_refused_send_releases_the_claim(db: Database, monkeypatch):
    monkeypatch.setenv("ADOPTION_DIGEST_ENABLED", "true")
    monkeypatch.setenv("NOTIFY_TO_EMAIL", "ops.synthetic@example.invalid")
    sem = asyncio.Semaphore(1)
    with patch("oncofiles.mailer.send_mail", AsyncMock(return_value=False)):
        out = await adoption_digest.adoption_digest_iteration(db, sem, now=NOW)
    assert out == {"send_failed": 1}
    assert await adoption_digest._marker(db) is None
    with patch("oncofiles.mailer.send_mail", AsyncMock(return_value=True)):
        assert (await adoption_digest.adoption_digest_iteration(db, sem, now=NOW))["sent"] == 1


async def test_a_mail_that_cannot_be_built_claims_no_week(db: Database, monkeypatch):
    monkeypatch.setenv("ADOPTION_DIGEST_ENABLED", "true")
    monkeypatch.setenv("NOTIFY_TO_EMAIL", "ops.synthetic@example.invalid")
    with (
        patch("oncofiles.adoption_digest.build_mail", side_effect=ValueError),
        pytest.raises(ValueError),
    ):
        await adoption_digest.adoption_digest_iteration(db, asyncio.Semaphore(1), now=NOW)
    assert await adoption_digest._marker(db) is None


async def test_no_recipient_sends_nothing(db: Database, monkeypatch):
    monkeypatch.setenv("ADOPTION_DIGEST_ENABLED", "true")
    with patch("oncofiles.mailer.send_mail", AsyncMock(return_value=True)) as send:
        out = await adoption_digest.adoption_digest_iteration(db, asyncio.Semaphore(1), now=NOW)
    assert out == {"no_recipient": 1} and send.await_count == 0


async def test_test_send_never_touches_the_weekly_marker(db: Database, monkeypatch):
    """The operator preview (adoption_digest_send) goes out now and leaves the
    once-per-week marker alone, so the scheduled Monday digest still sends."""
    monkeypatch.setenv("ADOPTION_DIGEST_ENABLED", "true")
    monkeypatch.setenv("NOTIFY_TO_EMAIL", "ops.synthetic@example.invalid")
    await _set_patient(db)
    send = AsyncMock(return_value=True)
    with patch("oncofiles.mailer.is_configured", return_value=True), \
            patch("oncofiles.mailer.send_mail", send):  # fmt: skip
        dry = await adoption_digest.send_test(db, dry_run=True, now=NOW)
        assert dry["result"] == "would_send" and send.await_count == 0
        out = await adoption_digest.send_test(db, dry_run=False, now=NOW)
        assert out["result"] == "sent" and send.await_count == 1
        assert send.await_args.args[1].startswith("[test] ")
        assert await adoption_digest._marker(db) is None
        sched = await adoption_digest.adoption_digest_iteration(db, asyncio.Semaphore(1), now=NOW)
    assert sched["sent"] == 1 and send.await_count == 2


async def test_test_send_refuses_without_mail_or_recipient(db: Database, monkeypatch):
    with patch("oncofiles.mailer.is_configured", return_value=False):
        assert (await adoption_digest.send_test(db, dry_run=False))["code"] == "mail_not_configured"
    monkeypatch.delenv("NOTIFY_TO_EMAIL", raising=False)
    with patch("oncofiles.mailer.is_configured", return_value=True):
        assert (await adoption_digest.send_test(db, dry_run=False))["code"] == "no_recipient"


# ── dashboard ────────────────────────────────────────────────────────────


def test_dashboard_panel_and_demo_twin():
    from pathlib import Path

    root = Path(server.__file__).parent
    html = (root / "dashboard.html").read_text(encoding="utf-8")
    js = (root / "dashboard.js").read_text(encoding="utf-8")
    assert 'data-action="toggleAdminPanel|adoption|@this"' in html
    assert 'id="admin-body-adoption"' in html
    assert "/api/admin/adoption" in js and "function renderAdoption" in js
    assert "path === '/api/admin/adoption'" in js  # demo twin
    body = js.partition("function renderAdoption")[2].partition("\n    }\n")[0]
    assert "innerHTML" not in body


def test_demo_payload_has_an_invented_adoption_view():
    from oncofiles import demo_dashboard

    data = demo_dashboard.build([], "0.0.0-test")["adoption"]
    assert data["patients"] and data["weeks"]


# ── privacy ──────────────────────────────────────────────────────────────


def test_privacy_states_the_usage_statistics_in_both_languages():
    from oncofiles import legal_sk
    from oncofiles.patient_consent import CONSENT_VERSION

    en = inspect.getsource(server)
    sk = inspect.getsource(legal_sk)
    assert 'id="usage-statistics"' in en and 'id="usage-statistics"' in sk
    assert "no third-party\ntrackers in the app" in en and "180 days" in en and "13 months" in en
    assert "tretích strán v aplikácii" in sk and "180 dňoch" in sk and "13 mesiacoch" in sk
    assert CONSENT_VERSION >= "2026-12-04.2"  # a later bump (#1173) keeps this sentence

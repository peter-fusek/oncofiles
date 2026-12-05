"""The #709 weekly adoption digest e-mail to the operator (lifespan loop).

Every Monday from 07:00 Europe/Bratislava, at most once per ISO week, one
plain-text Slovak e-mail to ``NOTIFY_TO_EMAIL`` (``mailer.admin_recipients``)
through ``mailer.send_mail``: the counts of ``adoption.overview`` for the
previous week (WAU / MAU, people's MCP calls and errors, chat turns, active
patients) and one line per patient (active days, MCP calls, chat turns,
dashboard sessions, uploaded files). Never a document, a value, a file name or
an address.

Runtime switches (only the exact value ``true`` turns one on):

* ``ADOPTION_DIGEST_ENABLED`` (default false): nothing is built or sent while
  it is off;
* ``ADOPTION_DIGEST_NAMES`` (default false): a patient line names the patient
  by slug; with ``true`` by display name. Maintainer decision 2026-12-04:
  display names in this admin digest are approved and go through the mail
  relay (the one exception to the no-patient-data-in-e-mail rule, for this
  operator digest only; display names only, never documents, values or file
  names).

Schedule: an ``interval_job.DailyJob`` at 06:00 UTC (07:00 Bratislava in
winter, 08:00 in summer), so the Monday run is never before 07:00 local; a
run later in the same ISO week catches up a missed Monday. Once per ISO week:
an in-memory marker plus a DB marker (``agent_state``, system row
``adoption_digest`` / ``last_week``), claimed BEFORE the send and put back
when the relay refuses it, so a restart never sends twice. Telemetry on
operator ``/readiness.jobs.adoption_digest``; logs carry codes and counts.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from oncofiles.interval_job import DailyJob

logger = logging.getLogger(__name__)

JOB_ID = "adoption_digest"
SLOT_HOUR_UTC = 6
SLOT_MINUTE_UTC = 0
TZ = ZoneInfo("Europe/Bratislava")
SEND_HOUR_LOCAL = 7
ENABLED_ENV = "ADOPTION_DIGEST_ENABLED"
NAMES_ENV = "ADOPTION_DIGEST_NAMES"
MARKER_AGENT = "adoption_digest"
MARKER_KEY = "last_week"
MAIL_TAG = "adoption_digest"
LABEL_MAX = 60

_state: dict[str, str | None] = {"sent_week": None}


def digest_enabled() -> bool:
    return os.environ.get(ENABLED_ENV, "").strip() == "true"


def digest_names() -> bool:
    """Display names in the digest only with the exact value ``true``."""
    return os.environ.get(NAMES_ENV, "").strip() == "true"


def iso_week(day) -> str:
    y, w, _ = day.isocalendar()
    return f"{y}-W{w:02d}"


def due_week(now: datetime) -> str | None:
    """The ISO week whose digest is due at ``now`` (local Monday 07:00 or later), else None."""
    local = now.astimezone(TZ)
    monday = (local - timedelta(days=local.weekday())).replace(
        hour=SEND_HOUR_LOCAL, minute=0, second=0, microsecond=0
    )
    if local < monday:
        return None
    return iso_week(local.date())


def _label(patient: dict, names: bool) -> str:
    raw = patient.get("display_name") if names else patient.get("slug")
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(raw or patient.get("slug") or "-")).strip()
    return text[:LABEL_MAX] or "-"


def digest_text(data: dict, week: str, *, names: bool) -> tuple[str, str]:
    """(subject, plain-text body) in Slovak; counts, and names only when ``names``."""
    t = data.get("totals", {})
    rate = t.get("error_rate")
    rows = data.get("patients", [])
    active = sum(1 for p in rows if (p.get("weekly_active_days") or [0])[0])
    lines = [
        "Dobrý deň,",
        "",
        f"týždenný prehľad používania Oncofiles (týždeň {week}, len počty).",
        f"Údaje od {data.get('since', '?')}; aktívne dni za predchádzajúci týždeň.",
        "",
        f"Aktívni používatelia: 7 dní {t.get('wau', 0)}, 30 dní {t.get('mau', 0)}.",
        f"MCP volania ľudí: {t.get('mcp_calls', 0)} "
        f"(chyby: {t.get('mcp_errors', 0)}"
        + (f", {round(rate * 100, 1)} %" if rate is not None else "")
        + ").",
        f"Otázky v chate: {t.get('chat_turns', 0)}.",
        f"Pacienti aktívni v predchádzajúcom týždni: {active} z {len(rows)}.",
        "",
        "Pacienti:",
    ]
    for p in rows:
        usage = p.get("usage") or {}
        lines.append(
            f"- {_label(p, names)}: aktívne dni {(p.get('weekly_active_days') or [0])[0]}, "
            f"MCP {sum((p.get('mcp_by_client') or {}).values())}, "
            f"chat {sum((p.get('chat_by_result') or {}).values())}, "
            f"dashboard {usage.get('session', 0)}, "
            f"nahrané súbory {usage.get('upload_file', 0)}"
            + (", skúšobný účet" if p.get("trial") else "")
        )
    if not rows:
        lines.append("- žiadni aktívni pacienti")
    lines += ["", "Podrobnosti: https://oncofiles.com/dashboard (Správa systému, Adopcia)."]
    return f"Oncofiles: týždenný prehľad používania {week}", "\n".join(lines) + "\n"


async def _marker(db) -> str | None:
    from oncofiles.constants import SYSTEM_NO_PATIENT

    state = await db.get_agent_state(MARKER_KEY, MARKER_AGENT, patient_id=SYSTEM_NO_PATIENT)
    if state is None:
        return None
    try:
        return json.loads(state.value).get("week")
    except (ValueError, AttributeError):
        return None


async def _set_marker(db, week: str | None) -> None:
    from oncofiles.constants import SYSTEM_NO_PATIENT
    from oncofiles.models import AgentState

    await db.set_agent_state(
        AgentState(
            agent_id=MARKER_AGENT,
            key=MARKER_KEY,
            value=json.dumps({"week": week}),
            patient_id=SYSTEM_NO_PATIENT,
        )
    )


def summarize(c: dict[str, int]) -> dict[str, int]:
    return {k: c.get(k, 0) for k in ("sent", "patients", "send_failed")}


class AdoptionDigestJob(DailyJob):
    def status(self) -> dict:
        out = super().status()
        out["enabled"] = digest_enabled()
        out["names"] = digest_names()
        out["last_sent_week"] = _state["sent_week"]
        return out


ADOPTION_DIGEST = AdoptionDigestJob(JOB_ID, SLOT_HOUR_UTC, SLOT_MINUTE_UTC, summarize=summarize)
JOBS = {JOB_ID: ADOPTION_DIGEST}


async def adoption_digest_iteration(
    db, semaphore: asyncio.Semaphore, *, now: datetime | None = None
) -> dict[str, int]:
    """One check: send the week's digest when it is due and not yet sent."""
    from oncofiles import adoption, mailer

    if not digest_enabled():
        return {"disabled": 1}
    now = (now or datetime.now(UTC)).astimezone(UTC)
    week = due_week(now)
    if week is None:
        return {"not_due": 1}
    if _state["sent_week"] == week:
        return {"already_sent": 1}
    recipients = mailer.admin_recipients()
    if not recipients:
        logger.warning("Adoption digest: NOTIFY_TO_EMAIL is not set, nothing sent")
        return {"no_recipient": 1}
    async with semaphore:
        previous = await _marker(db)
        if previous == week:
            _state["sent_week"] = week
            return {"already_sent": 1}
        data = await adoption.overview(db, weeks=2, now=now)
        await _set_marker(db, week)  # claim before the send: a restart never resends
    subject, body = digest_text(data, week, names=digest_names())
    ok = await mailer.send_mail(
        recipients,
        subject,
        body,
        tags=[MAIL_TAG],
        headers={"Auto-Submitted": "auto-generated"},
    )
    if not ok:
        async with semaphore:
            await _set_marker(db, previous)  # released: the next run tries again
        logger.warning("Adoption digest: the relay refused the mail (week %s)", week)
        return {"send_failed": 1}
    _state["sent_week"] = week
    logger.info("Adoption digest sent: week %s, %d patients", week, len(data["patients"]))
    return {"sent": 1, "patients": len(data["patients"])}


async def send_test(db, *, dry_run: bool = True, now: datetime | None = None) -> dict:
    """Operator one-off (``adoption_digest_send``): this week's digest to
    ``NOTIFY_TO_EMAIL`` NOW, so the maintainer can see the mail before the
    first Monday. Never reads or writes the once-per-ISO-week marker, so the
    scheduled Monday send still goes out. Ignores ``ADOPTION_DIGEST_ENABLED``
    (an explicit operator action); ``ADOPTION_DIGEST_NAMES`` still decides
    names vs slugs. The subject is marked as a test. Codes and counts only."""
    from oncofiles import adoption, mailer

    if not mailer.is_configured():
        return {"result": "refused", "code": "mail_not_configured"}
    recipients = mailer.admin_recipients()
    if not recipients:
        return {"result": "refused", "code": "no_recipient"}
    now = (now or datetime.now(UTC)).astimezone(UTC)
    week = iso_week(now.astimezone(ZoneInfo("Europe/Bratislava")).date())
    data = await adoption.overview(db, weeks=2, now=now)
    names = digest_names()
    out = {"week": week, "patients": len(data["patients"]), "names": names,
           "recipients": len(recipients)}  # fmt: skip
    if dry_run:
        return {"result": "would_send", **out}
    subject, body = digest_text(data, week, names=names)
    ok = await mailer.send_mail(
        recipients,
        "[test] " + subject,
        body,
        tags=[MAIL_TAG],
        headers={"Auto-Submitted": "auto-generated"},
    )
    logger.info("Adoption digest test send: %s, %d patients", "sent" if ok else "refused",
                out["patients"])  # fmt: skip
    return {"result": "sent" if ok else "send_failed", **out}


async def adoption_digest_loop(
    db, semaphore: asyncio.Semaphore, *, grace_s: float | None = None
) -> None:
    await ADOPTION_DIGEST.loop(lambda: adoption_digest_iteration(db, semaphore), grace_s=grace_s)


def _reset_for_tests() -> None:
    ADOPTION_DIGEST.reset()
    _state["sent_week"] = None

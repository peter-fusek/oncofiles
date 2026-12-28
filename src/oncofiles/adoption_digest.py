"""The #709 weekly adoption digest e-mail to the operator (lifespan loop).

Every Monday from 07:00 Europe/Bratislava, at most once per ISO week, one
Slovak e-mail (HTML + text) to ``NOTIFY_TO_EMAIL`` (``mailer.admin_recipients``)
through ``mailer.send_mail``: the counts of ``adoption.week`` (the last finished
week next to the one before) laid out by ``adoption_digest_mail``. Never a
document, a value, a file name or an address.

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
when the relay refuses it, so a restart never sends twice. ``rearm`` lets the
loop send the current week once more at tomorrow's slot. Telemetry on
operator ``/readiness.jobs.adoption_digest``; logs carry codes and counts.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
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


def build_mail(data: dict, *, names: bool) -> tuple[str, str, str]:
    """(subject, text, html) of the digest: ``data`` from ``adoption.week`` plus
    the release notes published in that week (patients' ones, from the file)."""
    from oncofiles import mail_assets, releases, site_lang
    from oncofiles.adoption_digest_mail import digest_mail

    news = [
        (e.title["sk"], releases.entry_url(e, "sk"))
        for e in releases.published(audience="patients")
        if data["first"] <= e.day <= data["last"]
    ]
    return digest_mail(
        data,
        names=names,
        news=news,
        admin_url=f"{site_lang.en_base()}/dashboard/admin",
        logo_img=mail_assets.logo("en"),
    )


async def _state_of(db) -> dict:
    """The stored marker: ``week`` (last ISO week sent) and, after
    :func:`rearm`, ``resend_on`` (the first local day it may go out again)."""
    from oncofiles.constants import SYSTEM_NO_PATIENT

    state = await db.get_agent_state(MARKER_KEY, MARKER_AGENT, patient_id=SYSTEM_NO_PATIENT)
    if state is None:
        return {}
    try:
        value = json.loads(state.value)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


async def _marker(db) -> str | None:
    return (await _state_of(db)).get("week")


async def _set_marker(db, week: str | None, *, resend_on: str | None = None) -> None:
    from oncofiles.constants import SYSTEM_NO_PATIENT
    from oncofiles.models import AgentState

    value = {"week": week}
    if resend_on:
        value["resend_on"] = resend_on
    await db.set_agent_state(
        AgentState(
            agent_id=MARKER_AGENT,
            key=MARKER_KEY,
            value=json.dumps(value),
            patient_id=SYSTEM_NO_PATIENT,
        )
    )


async def rearm(db, *, dry_run: bool = True, now: datetime | None = None) -> dict:
    """Operator one-off (``adoption_digest_send(rearm=True)``): this week's
    digest goes out once more at TOMORROW's daily slot, by the normal loop,
    then the weekly rhythm continues. The day is stored with the marker, so a
    restart before the slot neither sends early nor forgets it. Sends nothing
    itself."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    on = (now.astimezone(TZ).date() + timedelta(days=1)).isoformat()
    if not digest_enabled():
        return {"result": "refused", "code": "disabled"}
    if dry_run:
        return {"result": "would_rearm", "resend_on": on}
    await _set_marker(db, None, resend_on=on)
    _state["sent_week"] = None
    logger.info("Adoption digest: goes out again on %s", on)
    return {"result": "rearmed", "resend_on": on}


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
        stored = await _state_of(db)
        previous, resend_on = stored.get("week"), stored.get("resend_on")
        if previous == week:
            _state["sent_week"] = week
            return {"already_sent": 1}
        today = now.astimezone(TZ).date()
        if resend_on and today.isoformat() < resend_on:
            return {"not_due": 1}
        data = await adoption.week(db, now=now, day=today)
        # built before the claim: a mail that cannot be built claims no week
        subject, body, html = build_mail(data, names=digest_names())
        await _set_marker(db, week)  # claim before the send: a restart never resends
    ok = await mailer.send_mail(
        recipients,
        subject,
        body,
        html=html,
        tags=[MAIL_TAG],
        headers={"Auto-Submitted": "auto-generated"},
    )
    if not ok:
        async with semaphore:
            # released: the next run tries again
            await _set_marker(db, previous, resend_on=resend_on)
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
    today = now.astimezone(TZ).date()
    week = iso_week(today)
    data = await adoption.week(db, now=now, day=today)
    names = digest_names()
    out = {"week": week, "patients": len(data["patients"]), "names": names,
           "recipients": len(recipients)}  # fmt: skip
    if dry_run:
        return {"result": "would_send", **out}
    subject, body, html = build_mail(data, names=names)
    ok = await mailer.send_mail(
        recipients,
        "[test] " + subject,
        body,
        html=html,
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


def write_preview(outdir: str) -> list[str]:
    """Two variants (a busy and a quiet week) with invented data as files."""
    from datetime import date
    from pathlib import Path

    names = ("Jana Vzorová", "Ivan Príklad", "Eva Skúšobná", "Karol Testovací")
    use = ((6, 184, 0, 1), (5, 51, 2, 12), (0, 0, 0, 0), (0, 0, 0, 0))
    rows = [
        {
            "slug": f"patient-{i}", "display_name": n, "trial": i == 1, "is_new": False,
            "active_days": u[0], "ai_calls": u[1], "chat_turns": u[2], "web_visits": u[3],
            "review": 3 if i == 0 else 0,
        }
        for i, (n, u) in enumerate(zip(names, use, strict=True))
    ]  # fmt: skip
    busy = {
        "first": date(2027, 9, 20), "last": date(2027, 9, 26), "people": 2, "people_before": 2,
        "people_30d": 5, "ai_calls": 1235, "ai_calls_before": 1271, "ai_errors": 4,
        "chat_turns": 2, "chat_turns_before": 0, "chat_errors": 0, "documents": 7,
        "documents_before": 3, "patients": rows,
    }  # fmt: skip
    quiet = {k: 0 for k in busy} | {
        "first": date(2027, 9, 27),
        "last": date(2027, 10, 3),
        "patients": [r | {"active_days": 0, "review": 0} for r in rows],
    }
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for name, data in (("busy", busy), ("quiet", quiet)):
        subject, text, html = build_mail(data, names=True)
        for ext, body in (("html", html), ("txt", f"Subject: {subject}\n\n{text}")):
            path = out / f"weekly_{name}.{ext}"
            path.write_text(body, encoding="utf-8")
            written.append(str(path))
    return written


if __name__ == "__main__":  # python -m oncofiles.adoption_digest --preview DIR
    import sys

    if len(sys.argv) != 3 or sys.argv[1] != "--preview":
        sys.exit("usage: python -m oncofiles.adoption_digest --preview DIR")
    print("\n".join(write_preview(sys.argv[2])))

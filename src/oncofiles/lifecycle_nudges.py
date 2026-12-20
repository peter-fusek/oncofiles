"""'What's next' nudges: one short e-mail per missing onboarding step
(maintainer request 2026-12-15). OFF by default.

A lifespan loop (``interval_job.IntervalJob`` ``lifecycle_nudges``, hourly,
``local_only_task``) looks at patients created within ``MAX_AGE_DAYS`` and
sends at most one nudge per pass and patient, chosen by ``choose`` from the
#1172 onboarding state (the same "next step" the dashboard's First steps card
shows):

* ``nudge_drive``: no Drive folder ``DRIVE_AFTER_H`` hours after creation;
* ``nudge_documents``: a folder but no document ``DOCUMENTS_AFTER_H`` hours
  after the welcome (else creation);
* ``nudge_ask``: documents ready, but no AI client and no question
  ``ASK_AFTER_H`` hours after the first ready document.

Each kind goes at most once per patient (``lifecycle_mail_log``, one row per
kind), never within ``MIN_GAP_H`` of any lifecycle mail to that patient, never
to a welcome@ trial, never after the step is done. Every lifecycle gate holds
(``LIFECYCLE_MAILS_ENABLED``, ``LIFECYCLE_MAILS_SINCE``, a verified recipient,
mail configured); on top, ``LIFECYCLE_NUDGES_ENABLED`` must be exactly
``true``. Logs: codes and counts only.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import UTC, datetime, timedelta

from oncofiles.interval_job import IntervalJob

logger = logging.getLogger(__name__)

JOB_ID = "lifecycle_nudges"
INTERVAL_S = 60 * 60
ENABLED_ENV = "LIFECYCLE_NUDGES_ENABLED"

DRIVE_AFTER_H = 24
DOCUMENTS_AFTER_H = 48
ASK_AFTER_H = 72
MIN_GAP_H = 72
MAX_AGE_DAYS = 30
MAX_PATIENTS_PER_PASS = 200
# #1136 tips series (opt-in): the first tip a week after the welcome, then at
# most one a week (no lifecycle mail of any kind within the gap), five in all.
TIP_FIRST_AFTER_DAYS = 7
TIP_GAP_DAYS = 7
TIP_ORDER = ("tip_chat", "tip_brief", "tip_email", "tip_verified", "tip_data")

_LIFECYCLE_KINDS = ("welcome", "first_ready", "digest", "attention", "reauth",
                    "nudge_drive", "nudge_documents", "nudge_ask", *TIP_ORDER)  # fmt: skip


def enabled() -> bool:
    return os.environ.get(ENABLED_ENV, "") == "true"


def _instant(value) -> datetime | None:
    if not value:
        return None
    try:
        out = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return out if out.tzinfo else out.replace(tzinfo=UTC)


def choose(
    *,
    next_step: str | None,
    drive_connected: bool,
    created_at: datetime,
    welcome_at: datetime | None,
    first_ready_at: datetime | None,
    last_mail_at: datetime | None,
    sent: frozenset[str] | set[str],
    now: datetime,
) -> str | None:
    """The nudge due now, or None. Pure."""
    if now - created_at > timedelta(days=MAX_AGE_DAYS):
        return None
    if last_mail_at is not None and now - last_mail_at < timedelta(hours=MIN_GAP_H):
        return None
    if next_step == "documents_in":
        if not drive_connected:
            due, anchor, after = "nudge_drive", created_at, DRIVE_AFTER_H
        else:
            due, anchor, after = "nudge_documents", welcome_at or created_at, DOCUMENTS_AFTER_H
    elif next_step in ("ai_connected", "first_question") and first_ready_at is not None:
        due, anchor, after = "nudge_ask", first_ready_at, ASK_AFTER_H
    else:  # signed_in / first_ready (we are still reading) / all done
        return None
    if due in sent or now - anchor < timedelta(hours=after):
        return None
    return due


def choose_tip(
    *,
    welcome_at: datetime | None,
    last_mail_at: datetime | None,
    sent: frozenset[str] | set[str],
    asked: bool,
    chat: bool,
    mailed_documents: bool,
    now: datetime,
) -> str | None:
    """The tip due now, or None. Pure. Only after the welcome (a week later),
    never within ``TIP_GAP_DAYS`` of any lifecycle mail, each kind once (so
    five in all), in ``TIP_ORDER``; a tip about something the person already
    does is skipped: the chat tip once a question was asked or while the chat
    is not available to them, the e-mail tip once a document came by e-mail."""
    if welcome_at is None or now - welcome_at < timedelta(days=TIP_FIRST_AFTER_DAYS):
        return None
    if last_mail_at is not None and now - last_mail_at < timedelta(days=TIP_GAP_DAYS):
        return None
    for kind in TIP_ORDER:
        if kind in sent:
            continue
        if kind == "tip_chat" and (asked or not chat):
            continue
        if kind == "tip_email" and mailed_documents:
            continue
        return kind
    return None


async def _tip_due(db, patient, now: datetime) -> str | None:
    """Read what ``choose_tip`` needs for ONE patient whose first caregiver
    opted in to tips (sequential, event loop)."""
    from oncofiles import account_prefs, chat_dashboard, onboarding
    from oncofiles.holding_sql import first_recipient

    pid = patient.patient_id
    to = first_recipient(getattr(patient, "caregiver_email", "") or "")
    if not to or not await account_prefs.tips_on(db, to):
        return None
    if await db.get_trial(patient_id=pid) is not None:
        return None
    rows = {k: await db.lifecycle_mail_state(patient_id=pid, kind=k) for k in _LIFECYCLE_KINDS}
    sent_at = {k: _instant((r or {}).get("sent_at")) for k, r in rows.items()}
    last = max((t for t in sent_at.values() if t is not None), default=None)
    st = await onboarding.state(db, pid)
    steps = {x["code"]: x for x in st.get("steps", [])}
    usage = await db.usage_daily_rows(since="2000-01-01", patient_id=pid)
    return choose_tip(
        welcome_at=sent_at.get("welcome"),
        last_mail_at=last,
        sent=frozenset(k for k in TIP_ORDER if sent_at[k]),
        asked=bool(steps.get("first_question", {}).get("done")),
        chat=chat_dashboard.available_to(to),
        mailed_documents=any(u.get("signal") == "inbound_mail_filed" for u in usage),
        now=now,
    )


async def _due(db, patient, now: datetime) -> str | None:
    """Read what ``choose`` needs for ONE patient (sequential, event loop)."""
    from oncofiles import onboarding

    pid = patient.patient_id
    created = _instant(getattr(patient, "created_at", None))
    if created is None or now - created > timedelta(days=MAX_AGE_DAYS):
        return None
    if await db.get_trial(patient_id=pid) is not None:
        return None
    rows = {k: await db.lifecycle_mail_state(patient_id=pid, kind=k) for k in _LIFECYCLE_KINDS}
    sent_at = {k: _instant((r or {}).get("sent_at")) for k, r in rows.items()}
    last = max((t for t in sent_at.values() if t is not None), default=None)
    st = await onboarding.state(db, pid)
    steps = {s["code"]: s for s in st.get("steps", [])}
    docs = steps.get("documents_in", {})
    ready = steps.get("first_ready", {})
    return choose(
        next_step=st.get("next"),
        drive_connected=bool(docs.get("drive_connected")),
        created_at=created,
        welcome_at=sent_at.get("welcome"),
        first_ready_at=_instant(ready.get("first_at")) if ready.get("done") else None,
        last_mail_at=last,
        sent=frozenset(k for k in ("nudge_drive", "nudge_documents", "nudge_ask") if sent_at[k]),
        now=now,
    )


async def nudges_iteration(db, semaphore: asyncio.Semaphore) -> dict[str, int]:
    """One pass. Counts only. Nothing is read while lifecycle mails are off;
    the nudges also need ``LIFECYCLE_NUDGES_ENABLED``, the opt-in tips only
    the person's own opt-in (#1136)."""
    from oncofiles import lifecycle_mail

    if not lifecycle_mail.enabled():
        return {"disabled": 1}
    counts: dict[str, int] = {}
    now = datetime.now(UTC)
    patients = await db.list_patients(active_only=True)
    young = (
        [
            p
            for p in patients
            if (c := _instant(getattr(p, "created_at", None))) is not None
            and now - c <= timedelta(days=MAX_AGE_DAYS)
        ][:MAX_PATIENTS_PER_PASS]
        if enabled()
        else []
    )
    nudged_ids: set[str] = set()
    for patient in young:
        async with semaphore:
            try:
                kind = await _due(db, patient, now)
                if kind is None:
                    counts["none"] = counts.get("none", 0) + 1
                    continue
                code = await lifecycle_mail.send_nudge(db, patient.patient_id, kind)
                nudged_ids.add(patient.patient_id)
            except Exception as exc:  # noqa: BLE001 - one patient never stops the pass
                logger.warning("lifecycle nudges: patient failed (%s)", type(exc).__name__)
                code, kind = "error", "any"
        key = f"{kind}_{code}"
        counts[key] = counts.get(key, 0) + 1
    for patient in patients[:MAX_PATIENTS_PER_PASS]:
        if patient.patient_id in nudged_ids:
            continue  # one mail per pass and patient
        async with semaphore:
            try:
                tip = await _tip_due(db, patient, now)
                if tip is None:
                    continue
                code = await lifecycle_mail.send_tip(db, patient.patient_id, tip)
            except Exception as exc:  # noqa: BLE001
                logger.warning("lifecycle tips: patient failed (%s)", type(exc).__name__)
                code, tip = "error", "tip"
        key = f"{tip}_{code}"
        counts[key] = counts.get(key, 0) + 1
    if any(k != "none" for k in counts):
        logger.info("lifecycle nudges: %s", counts)
    return counts


NUDGES = IntervalJob(JOB_ID, INTERVAL_S)
JOBS = {JOB_ID: NUDGES}


async def lifecycle_nudges_loop(db, semaphore: asyncio.Semaphore, *, grace_s: float | None = None):
    await NUDGES.loop(lambda: nudges_iteration(db, semaphore), grace_s=grace_s)

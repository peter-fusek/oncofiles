"""Welcome@ trials: the "ready" e-mail and the time-to-value funnel (#950 phase 3).

"Ready" e-mail
--------------
When a trial patient's first batch of held documents has been read (at least
one ``done`` and nothing left ``pending`` / ``reading`` for the holding
reader), ONE e-mail goes to the trial's address (its caregiver e-mail, the
address that sent the documents): the number of documents ready and the
dashboard link. Never a name, a file name, a token or a signed link (#834).
``Auto-Submitted: auto-generated`` (RFC 3834: it answers no mail).

* Once per trial: ``trial_accounts.ready_mail_sent_at`` is claimed with a
  conditional UPDATE before the send (two runs never both send); a send the
  relay refused clears the claim so a later run tries again, at most once per
  ``READY_RETRY_S`` per trial.
* Rate-limited: at most ``READY_MAILS_PER_HOUR`` ready mails in all per hour
  (in memory, per process); the rest wait for the next run.
* Sent by the holding reader right after a run that read something, and by
  the ``holding_move`` lifespan loop (catch-up, #999).

End-of-trial e-mail (maintainer decision 2026-11-26)
-----------------------------------------------------
When ``trial_ends_at`` has passed for a trial that is not converted and has no
connected Drive folder (``db.trials_awaiting_end_mail``), ONE e-mail goes to
the trial's address: the trial has ended, the account is read-only (sign in,
view, download), and three options: connect Drive (the plain, unsigned
dashboard link; the documents then move and the trial converts as before),
download all data (the dashboard's ZIP export, #856), or reply to the e-mail to
ask for deletion. No name, file name, count, token or signed link (#834).
Nothing is deleted automatically (#734): erasure only on request.

* Once per trial: ``trial_accounts.end_mail_sent_at`` (migration 112) is
  claimed with a conditional UPDATE before the send; a refused send clears the
  claim, retried after ``READY_RETRY_S``; at most ``END_MAILS_PER_HOUR`` per
  hour in all (in memory, per process).
* Sent by the ``holding_move`` scheduler job (every run), no job of its own.
* No ``Auto-Submitted`` header: the person is asked to reply to it.

Funnel
------
:func:`funnel` turns ``db.trial_funnel_rows()`` into counts and medians for the
admin zone: ``received → first_reply → signed_in → first_doc_ready →
first_mcp_call → drive_connected`` (+ ``converted``). Per step: how many
trials reached it, the median seconds from ``received`` and from the previous
step (over the trials that have both). Instants only, never an id, an
address, a name or a file.

Logs: counts, codes and ``patient_id[:4]`` only.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from statistics import median

logger = logging.getLogger(__name__)

READY_MAILS_PER_HOUR = 20
READY_RETRY_S = 3600
END_MAILS_PER_HOUR = 20

FUNNEL_STEPS = (
    "received",
    "first_reply",
    "signed_in",
    "first_doc_ready",
    "first_mcp_call",
    "drive_connected",
)

_sent_times: list[float] = []  # monotonic times of ready mails in the last hour
_last_failed: dict[str, float] = {}  # patient id -> monotonic time of a refused send
_end_sent_times: list[float] = []  # monotonic times of end-of-trial mails in the last hour
_end_last_failed: dict[str, float] = {}


def reset_state() -> None:
    """Tests only."""
    _sent_times.clear()
    _last_failed.clear()
    _end_sent_times.clear()
    _end_last_failed.clear()


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def ready_text(done: int, lang: str = "sk") -> tuple[str, str]:
    """(subject, body) of the ready e-mail in ONE language: one count and the
    dashboard link of that language (``site_lang.mail_dashboard_url``)."""
    from oncofiles import mail_text, site_lang

    lang = mail_text.mail_lang(lang)
    url = site_lang.mail_dashboard_url(lang)
    documents = mail_text.count_phrase(lang, done, mail_text.DOCUMENTS)
    if lang == "sk":
        subject = "Vaše dokumenty sú pripravené"
        lines = [
            "Dobrý deň,",
            "",
            f"prečítali sme {documents}, " + ("ktorý" if done == 1 else "ktoré") + " ste poslali.",
            "",
            "Prihláste sa cez Google adresou, z ktorej ste ich poslali: " + url,
            "",
            "Hodnoty so zdrojovou stranou pribudnú, keď si pripojíte vlastný Google Drive.",
        ]
    else:
        subject = "Your documents are ready"
        lines = [
            "Hello,",
            "",
            f"We have read the {documents} you sent.",
            "",
            "Sign in with Google with the address you sent them from: " + url,
            "",
            "Values with their source page appear once you connect your own Google Drive.",
        ]
    return subject, mail_text.assemble(lang, lines)


def _recipient(patient) -> str:
    from oncofiles.holding_sql import first_recipient

    return first_recipient(getattr(patient, "caregiver_email", "") or "")


async def _sender_of(db, to: str, patient):
    """Zdravomat or Oncofiles sender by the recipient's language (trials
    default to Slovak, maintainer decision)."""
    from oncofiles import account_prefs, mailer

    return mailer.sender_for(await account_prefs.mail_lang(db, to, patient=patient, default="sk"))


def _rate_ok(now: float) -> bool:
    while _sent_times and now - _sent_times[0] > 3600:
        _sent_times.pop(0)
    return len(_sent_times) < READY_MAILS_PER_HOUR


async def send_due_ready_mails(db) -> int:
    """Send the ready e-mail to every trial that is due; returns how many sent.
    Never after the #1136 lifecycle "first documents ready" mail of the same
    patient (and that mail never follows this one)."""
    from oncofiles import lifecycle_mail, mail_kit, mailer

    sent_count = 0
    for due in await db.trials_awaiting_ready_mail():
        pid = due["patient_id"]
        now = time.monotonic()
        failed = _last_failed.get(pid)
        if failed is not None and now - failed < READY_RETRY_S:
            continue
        if not _rate_ok(now):
            logger.info("trial: ready mails rate-limited, the rest wait")
            break
        patient = await db.get_patient(pid)
        to = _recipient(patient) if patient is not None else ""
        if not to:
            continue
        if await lifecycle_mail.first_ready_sent(db, pid):
            continue  # #1136: the lifecycle "first documents ready" mail went already
        at = _now_iso()
        if not await db.note_trial_event("ready_mail_sent_at", patient_id=pid, at=at):
            continue  # claimed by another run
        sender = await _sender_of(db, to, patient)
        subject, body = ready_text(int(due["done"]), sender.lang)  # one language (#1262)
        ok = await mailer.send_mail(
            [to],
            subject,
            body,
            html=mail_kit.plain_mail_html(sender.lang, subject, body),
            tags=["trial_ready"],
            headers={"Auto-Submitted": "auto-generated"},
            sender=sender,
        )
        if not ok:
            await db.clear_trial_event("ready_mail_sent_at", patient_id=pid, at=at)
            _last_failed[pid] = now
            logger.info("trial: ready mail for patient %s not sent, retried later", pid[:4])
            continue
        _sent_times.append(now)
        _last_failed.pop(pid, None)
        sent_count += 1
        logger.info("trial: ready mail sent for patient %s documents=%d", pid[:4], due["done"])
    return sent_count


def end_text(lang: str = "sk") -> tuple[str, str]:
    """(subject, body) of the end-of-trial e-mail in ONE language: fixed text
    and one plain link of that language."""
    from oncofiles import mail_text, site_lang

    lang = mail_text.mail_lang(lang)
    url = site_lang.mail_dashboard_url(lang)
    if lang == "sk":
        subject = "Skúšobné obdobie sa skončilo"
        lines = [
            "Dobrý deň,",
            "",
            "30-dňové skúšobné obdobie Zdravomatu sa skončilo. Nové dokumenty už neprijímame "
            "ani nespracúvame. Dokumenty, ktoré ste poslali, si môžete naďalej prezerať a "
            "stiahnuť. Nič sa nemaže automaticky.",
            "",
            "Máte tri možnosti:",
            "",
            "1. Pripojte vlastný Google Drive: dokumenty sa presunú doň a môžete pokračovať. "
            "Prihláste sa cez Google adresou, z ktorej ste ich poslali: " + url,
            "2. Stiahnite si svoje údaje: po prihlásení tlačidlo „Stiahnuť všetky údaje (ZIP)“.",
            "3. Požiadajte o vymazanie: odpovedzte na tento e-mail. Žiadosť vybavíme do 30 dní.",
        ]
    else:
        subject = "Your trial has ended"
        lines = [
            "Hello,",
            "",
            "Your 30-day Oncofiles trial has ended. New documents are no longer accepted "
            "or processed. You can still view and download the documents you sent. Nothing "
            "is deleted automatically.",
            "",
            "You have three options:",
            "",
            "1. Connect your own Google Drive: the documents move there and you can carry on. "
            "Sign in with Google with the address you sent them from: " + url,
            '2. Download your data: after signing in, the "Download all data (ZIP)" button.',
            "3. Ask for deletion: reply to this e-mail. We handle the request within 30 days.",
        ]
    return subject, mail_text.assemble(lang, lines)


def _end_rate_ok(now: float) -> bool:
    while _end_sent_times and now - _end_sent_times[0] > 3600:
        _end_sent_times.pop(0)
    return len(_end_sent_times) < END_MAILS_PER_HOUR


async def send_due_end_mails(db) -> int:
    """Send the one end-of-trial e-mail to every trial that is due; returns how
    many were sent. Never deletes or changes anything but the claim column."""
    from oncofiles import mail_kit, mailer

    sent_count = 0
    for pid in await db.trials_awaiting_end_mail(now=_now_iso()):
        now = time.monotonic()
        failed = _end_last_failed.get(pid)
        if failed is not None and now - failed < READY_RETRY_S:
            continue
        if not _end_rate_ok(now):
            logger.info("trial: end mails rate-limited, the rest wait")
            break
        patient = await db.get_patient(pid)
        if patient is None or not getattr(patient, "is_active", True):
            continue  # erased or archived: nobody to tell
        to = _recipient(patient)
        if not to:
            continue
        at = _now_iso()
        if not await db.note_trial_event("end_mail_sent_at", patient_id=pid, at=at):
            continue  # claimed by another run
        sender = await _sender_of(db, to, patient)
        subject, body = end_text(sender.lang)  # one language (#1262)
        ok = await mailer.send_mail(
            [to],
            subject,
            body,
            html=mail_kit.plain_mail_html(sender.lang, subject, body),
            tags=["trial_ended"],
            sender=sender,
        )
        if not ok:
            await db.clear_trial_event("end_mail_sent_at", patient_id=pid, at=at)
            _end_last_failed[pid] = now
            logger.info("trial: end mail for patient %s not sent, retried later", pid[:4])
            continue
        _end_sent_times.append(now)
        _end_last_failed.pop(pid, None)
        sent_count += 1
        logger.info("trial: end mail sent for patient %s", pid[:4])
    return sent_count


async def note_sign_in(db, email: str) -> None:
    """First dashboard sign-in with a trial's sending address (never raises)."""
    try:
        from oncofiles.email_identity import canonical_email
        from oncofiles.secrets_keys import caller_email_hash

        key = caller_email_hash(canonical_email(email or ""))
        if not key:
            return
        trial = await db.get_trial_by_sender_hash(key)
        if trial is not None:
            await db.note_trial_event("signed_in_at", patient_id=trial["patient_id"], at=_now_iso())
    except Exception as exc:  # noqa: BLE001 - telemetry never blocks a sign-in
        logger.warning("trial: sign-in not noted (%s)", type(exc).__name__)


async def note_event(db, column: str, patient_id: str) -> None:
    """Set one once-only funnel instant of a trial patient (never raises; a
    patient without a trial is a no-op)."""
    try:
        await db.note_trial_event(column, patient_id=patient_id, at=_now_iso())
    except Exception as exc:  # noqa: BLE001 - telemetry never blocks the caller
        logger.warning("trial: %s not noted (%s)", column, type(exc).__name__)


def _parse(value) -> datetime | None:
    if not value:
        return None
    text = str(value).strip().replace(" ", "T")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _median_s(pairs: list[tuple[datetime, datetime]]) -> int | None:
    deltas = [max(0.0, (b - a).total_seconds()) for a, b in pairs]
    return int(median(deltas)) if deltas else None


def funnel(rows: list[dict]) -> dict:
    """Counts and medians of the trial funnel (instants only in, numbers out)."""
    parsed = [{step: _parse(r.get(f"{step}_at")) for step in FUNNEL_STEPS} for r in rows]
    steps = []
    for i, step in enumerate(FUNNEL_STEPS):
        reached = [p for p in parsed if p[step] is not None]
        entry: dict = {"step": step, "count": len(reached)}
        if i:
            prev = FUNNEL_STEPS[i - 1]
            entry["median_s_from_received"] = _median_s(
                [(p["received"], p[step]) for p in reached if p["received"] is not None]
            )
            entry["median_s_from_previous"] = _median_s(
                [(p[prev], p[step]) for p in reached if p[prev] is not None]
            )
        steps.append(entry)
    return {
        "trials": len(rows),
        "steps": steps,
        "converted": sum(1 for r in rows if r.get("converted_at")),
        "ready_mail_sent": sum(1 for r in rows if r.get("ready_mail_sent_at")),
        "end_mail_sent": sum(1 for r in rows if r.get("end_mail_sent_at")),
    }

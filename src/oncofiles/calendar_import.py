"""Google Calendar as a visit source, local only (#1317, epic #1315).

The caregiver chooses which of the account's calendars to read
(``calendarList.list``; ``POST /api/calendar/selection``, stored per patient in
``calendar_sources``). Nothing is read without a choice. Every event of a chosen
calendar becomes ONE ``encounters`` row (``database._calendar_sources``):

* natural key ``calendar|<event id>`` (patient + event id), updated in place;
* only an event the account took part in: a personal one (no attendees, and
  no organizer or the account as organizer / creator), one it organised, or
  an invitation its own attendee entry ACCEPTED (a stranger can put an
  invitation into any calendar, also with the attendee list left out). An
  unanswered, tentative or declined invitation is never imported; an imported
  one that stops qualifying is marked cancelled (``not_accepted`` /
  ``declined``);
* ``status`` ``planned`` while the event has not ended, ``occurred`` after it
  (past visits are kept), ``cancelled`` when Google says so or the account's own
  attendee declined it: MARKED, never deleted (the read side leaves it out);
* the title and the location exactly as typed (cleaned of control characters,
  capped), start / end as the Calendar API gives them (a timed event with the
  calendar's own UTC offset, an all-day event as its ISO date), ``source`` and
  ``extracted_by`` ``calendar``, ``verification`` ``unverified``. No
  description, attendee or organizer is stored;
* institution / doctor only from an exact folded word match of the title or
  location against the patient's OWN vocabulary (the organisations of the
  patient's documents and visits, i.e. the README §3 Institution tokens the
  curated indexer filed, and the patient's practitioners), exactly one match
  each, else none. No model, no guess.

Sync (``run_pass``, the ``calendar_import`` lifespan loop, every
``INTERVAL_S``): per chosen calendar ``events.list`` with the stored
``syncToken`` (only the changes); without a token, after a ``410`` answer (the
token expired) and every ``FULL_RESYNC_DAYS`` (the window slides) a full
listing of ``WINDOW_DAYS`` back and ahead. A full listing also marks cancelled
the future planned visits of that calendar it no longer returns. Google calls
run in worker threads (one service per thread, #579), every DB call on the
event loop under ``_sync_semaphore`` (single connection).

Inert while ``GMAIL_CALENDAR_ENABLED`` is off: a pass reads nothing (code
``disabled``), the routes answer ``{"enabled": false}``. No cloud model is ever
involved (the loop runs in a ``local_only`` zone and this module imports
none). A WAN / DNS failure is ``network_unavailable`` (#979), a dead grant goes
through ``server._handle_sync_exception`` (#415: ``needs_reauth`` once per
patient, the reconnect e-mail). Logs and telemetry: codes, counts and a
patient id prefix only, never a title, location, calendar id or event id.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import unicodedata
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from oncofiles.database._calendar_sources import (
    CALENDAR_KEY_PREFIX,
    CALENDAR_SOURCE,
    STATUS_CANCELLED,
    STATUS_OCCURRED,
    STATUS_PLANNED,
    encounter_meta,
)
from oncofiles.interval_job import IntervalJob, safe_counts
from oncofiles.network_errors import NETWORK_UNAVAILABLE, is_network_unavailable

logger = logging.getLogger(__name__)

JOB_ID = "calendar_import"
INTERVAL_S = 30 * 60
WINDOW_DAYS = 365  # back and ahead of now
FULL_RESYNC_DAYS = 7  # a full listing at least this often (the window slides)
PAGE_SIZE = 250
MAX_PAGES = 40  # per calendar and listing (10 000 events)
CALENDAR_LIST_MAX_PAGES = 10
MAX_CHOSEN = 20  # calendars per patient
TITLE_MAX = 300
LOCATION_MAX = 300
NAME_MAX = 200
MIN_MATCH_LEN = 3  # a vocabulary token shorter than this never matches
VISIT_EVENT_TYPES = (None, "default")  # not focus time, out of office, birthdays …
ACCESS_ROLES = ("owner", "writer", "reader", "freeBusyReader")

_ID_RE = re.compile(r"^[\x21-\x7e]{1,1024}$")  # printable ASCII, no space
_CALENDAR_ID_RE = re.compile(r"^[\x21-\x7e]{1,512}$")


def enabled() -> bool:
    """``GMAIL_CALENDAR_ENABLED`` (read at call time, patchable)."""
    from oncofiles.config import gmail_calendar_enabled

    return gmail_calendar_enabled()


def valid_calendar_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_CALENDAR_ID_RE.match(value))


def calendar_key(calendar_id: str) -> str:
    """A short digest of a calendar id: what a visit row records about the
    calendars holding it (a calendar id can be an e-mail address)."""
    return hashlib.sha256(calendar_id.encode("utf-8")).hexdigest()[:16]


def _clean(value: Any, limit: int) -> str | None:
    """The text as typed: control characters dropped, whitespace runs to one
    space, capped. None when nothing is left."""
    if not isinstance(value, str):
        return None
    text = "".join(" " if unicodedata.category(c)[0] == "C" else c for c in value)
    text = re.sub(r"\s+", " ", text).strip()
    # the chat wraps tool output between <<<DATA and DATA>>>: a typed title can
    # never close or open that block (#1317 security review)
    text = text.replace("<<<", "‹‹‹").replace(">>>", "›››")
    return text[:limit] or None


def fold(text: Any) -> str:
    """Lower case without diacritics (``Novák`` → ``novak``)."""
    norm = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(c for c in norm if not unicodedata.combining(c)).lower()


# ── one event → one visit ──────────────────────────────────────────────────


@dataclass(frozen=True)
class Mapped:
    event_id: str
    cancelled: bool = False
    cancel_reason: str | None = None
    skip_code: str | None = None  # the count code when no visit exists yet
    start_at: str | None = None
    end_at: str | None = None
    start_dt: datetime | None = None
    end_dt: datetime | None = None
    all_day: bool = False
    title: str | None = None
    location: str | None = None
    google_status: str | None = None


def _parse_when(part: Any) -> tuple[str, datetime, bool] | None:
    """``(stored text, instant, all day)`` of an event start / end."""
    if not isinstance(part, dict):
        return None
    when, day = part.get("dateTime"), part.get("date")
    if isinstance(when, str) and when:
        try:
            value = datetime.fromisoformat(when.replace("Z", "+00:00"))
        except ValueError:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.isoformat(), value, False
    if isinstance(day, str) and day:
        try:
            d = date.fromisoformat(day)
        except ValueError:
            return None
        return d.isoformat(), datetime(d.year, d.month, d.day, tzinfo=UTC), True
    return None


def parse_stored(value: Any) -> datetime | None:
    """A stored ``start_at`` / ``end_at`` as an aware instant (a date = its
    midnight UTC)."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _is_self(value: Any) -> bool:
    return isinstance(value, dict) and value.get("self") is True


def acceptance(event: dict) -> str | None:
    """Did the account take part in this event? None = yes (import it), else a
    code (#1317 security reviews: anyone can put an invitation into a chosen
    calendar, also one with the attendee list left out, and a stranger's title
    must never reach the health record):

    * personal: no attendees AND (no organizer, or ``organizer.self`` or
      ``creator.self``) → None;
    * the account organised it (``organizer.self``) → None;
    * the account's own attendee entry (``self: true``) ``accepted`` → None;
    * its own entry ``declined`` → ``declined``; ``needsAction`` (not answered)
      → ``invite_pending``;
    * ``attendeesOmitted`` with no own entry → ``attendees_omitted``;
    * anything else (``tentative``, no own entry, an external organiser with no
      attendee list) → ``not_accepted``."""
    attendees = [a for a in event.get("attendees") or [] if isinstance(a, dict)]
    organizer = event.get("organizer")
    if _is_self(organizer):
        return None
    personal = not attendees and (organizer is None or _is_self(event.get("creator")))
    if personal and not event.get("attendeesOmitted"):
        return None
    own = next((a for a in attendees if a.get("self") is True), None)
    status = own.get("responseStatus") if own else None
    if status == "accepted":
        return None
    if status == "declined":
        return "declined"
    if status == "needsAction":
        return "invite_pending"
    if own is None and event.get("attendeesOmitted"):
        return "attendees_omitted"
    return "not_accepted"


def map_event(event: Any) -> Mapped | str:
    """The visit of one Calendar API event, or a skip code."""
    if not isinstance(event, dict):
        return "invalid"
    event_id = event.get("id")
    if not isinstance(event_id, str) or not _ID_RE.match(event_id):
        return "invalid"
    status = event.get("status")
    if status == "cancelled":  # incremental answers carry little more than the id
        return Mapped(event_id, cancelled=True, cancel_reason="cancelled")
    if event.get("eventType") not in VISIT_EVENT_TYPES:
        return "not_a_visit"
    refused = acceptance(event)
    if refused == "declined":
        return Mapped(event_id, cancelled=True, cancel_reason="declined")
    if refused is not None:  # not accepted: never imported; an imported one is cancelled
        return Mapped(event_id, cancelled=True, cancel_reason="not_accepted", skip_code=refused)
    start = _parse_when(event.get("start"))
    if start is None:
        return "no_start"
    end = _parse_when(event.get("end"))
    return Mapped(
        event_id,
        start_at=start[0],
        end_at=end[0] if end else None,
        start_dt=start[1],
        end_dt=end[1] if end else None,
        all_day=start[2],
        title=_clean(event.get("summary"), TITLE_MAX),
        location=_clean(event.get("location"), LOCATION_MAX),
        google_status=status if status in ("confirmed", "tentative") else None,
    )


def status_for(m: Mapped, now: datetime) -> str:
    """``occurred`` once the event has ended (its start when it has no end)."""
    until = m.end_dt or m.start_dt
    return STATUS_OCCURRED if until is not None and until <= now else STATUS_PLANNED


def in_window(m: Mapped, now: datetime) -> bool:
    span = timedelta(days=WINDOW_DAYS)
    return m.start_dt is not None and now - span <= m.start_dt <= now + span


def _has_phrase(folded_text: str, phrase: Any) -> bool:
    p = fold(phrase).strip()
    if len(p) < MIN_MATCH_LEN or p == "unknown":
        return False
    return re.search(rf"(?<!\w){re.escape(p)}(?!\w)", folded_text) is not None


def match_vocabulary(text: str, vocab: dict) -> tuple[int | None, int | None]:
    """``(organization_id, practitioner_id)``: each only when exactly ONE entry
    of the patient's own vocabulary is printed as a whole word (case and
    diacritics folded) in ``text`` (the event's title and location)."""
    folded = fold(text)
    if not folded.strip():
        return None, None
    orgs = {
        o["id"]
        for o in vocab.get("organizations") or []
        if _has_phrase(folded, o.get("code")) or _has_phrase(folded, o.get("name"))
    }
    doctors = {
        p["id"]
        for p in vocab.get("practitioners") or []
        if _has_phrase(folded, p.get("surname_token")) or _has_phrase(folded, p.get("display_name"))
    }
    return (
        next(iter(orgs)) if len(orgs) == 1 else None,
        next(iter(doctors)) if len(doctors) == 1 else None,
    )


def _writable(row: dict) -> bool:
    return (
        row.get("source") == CALENDAR_SOURCE
        and not row.get("deleted_at")
        and row.get("verification") not in ("verified", "corrected")
    )


def _keys_of(meta: dict) -> set[str]:
    keys = meta.get("calendar_keys")
    return {k for k in keys if isinstance(k, str)} if isinstance(keys, list) else set()


async def apply_event(db, patient_id: str, key: str, m: Mapped, vocab: dict, now: datetime) -> str:
    """Write one mapped event of the calendar ``key``; returns a count code."""
    existing = await db.calendar_encounter(patient_id=patient_id, event_id=m.event_id)
    if existing is not None and not _writable(existing):
        return "kept_protected"
    meta = encounter_meta(existing)
    keys = _keys_of(meta)
    if m.cancelled:
        if existing is None:
            return m.skip_code or "cancelled_unseen"
        keys.discard(key)
        meta["calendar_keys"] = sorted(keys)
        status = existing.get("status") or STATUS_PLANNED
        if keys:  # still listed in another chosen calendar
            await db.set_calendar_encounter_state(
                patient_id=patient_id, encounter_id=existing["id"], status=status, metadata=meta
            )
            return "detached"
        if status == STATUS_CANCELLED:
            return "unchanged"
        meta["cancel_reason"] = m.cancel_reason
        await db.set_calendar_encounter_state(
            patient_id=patient_id,
            encounter_id=existing["id"],
            status=STATUS_CANCELLED,
            metadata=meta,
        )
        return "cancelled"
    if existing is None and not in_window(m, now):
        return "outside_window"
    keys.add(key)
    org_id, doctor_id = match_vocabulary(" ".join(x for x in (m.title, m.location) if x), vocab)
    written = await db.upsert_calendar_encounter(
        patient_id=patient_id,
        event_id=m.event_id,
        start_at=m.start_at,
        end_at=m.end_at,
        title=m.title,
        status=status_for(m, now),
        organization_id=org_id,
        practitioner_id=doctor_id,
        metadata={
            "calendar_keys": sorted(keys),
            "location": m.location,
            "all_day": m.all_day,
            "google_status": m.google_status,
        },
    )
    if written is None:
        return "kept_protected"
    return "created" if existing is None else "updated"


async def reconcile_full(db, patient_id: str, key: str, seen: set[str], now: datetime) -> int:
    """After a full listing of calendar ``key``: a future planned visit of that
    calendar it no longer returned was deleted there (or moved beyond the
    window); detach the calendar, and mark the visit cancelled when no other
    chosen calendar holds it. Past visits are never touched."""
    cancelled = 0
    horizon = now + timedelta(days=WINDOW_DAYS)
    for row in await db.planned_calendar_encounters(patient_id=patient_id):
        event_id = str(row.get("natural_key") or "")[len(CALENDAR_KEY_PREFIX) :]
        if event_id in seen or not _writable({**row, "source": CALENDAR_SOURCE}):
            continue
        meta = encounter_meta(row)
        keys = _keys_of(meta)
        start = parse_stored(row.get("start_at"))
        if key not in keys or start is None or start <= now or start > horizon:
            continue
        keys.discard(key)
        meta["calendar_keys"] = sorted(keys)
        if keys:
            await db.set_calendar_encounter_state(
                patient_id=patient_id, encounter_id=row["id"], status=STATUS_PLANNED, metadata=meta
            )
            continue
        meta["cancel_reason"] = "missing_in_full_sync"
        if await db.set_calendar_encounter_state(
            patient_id=patient_id, encounter_id=row["id"], status=STATUS_CANCELLED, metadata=meta
        ):
            cancelled += 1
    return cancelled


async def mark_occurred(db, patient_id: str, now: datetime) -> int:
    """Planned calendar visits that have ended since the last pass → occurred."""
    n = 0
    for row in await db.planned_calendar_encounters(patient_id=patient_id):
        until = parse_stored(row.get("end_at")) or parse_stored(row.get("start_at"))
        if until is None or until > now:
            continue
        if await db.set_calendar_encounter_state(
            patient_id=patient_id,
            encounter_id=row["id"],
            status=STATUS_OCCURRED,
            metadata=encounter_meta(row),
        ):
            n += 1
    return n


# ── Google ─────────────────────────────────────────────────────────────────

ClientFor = Callable[[Any, str], Awaitable[tuple[Any, str | None]]]


async def default_client_for(db, patient_id: str) -> tuple[Any, str | None]:
    """``(CalendarClient, None)`` or ``(None, code)`` through the one per-patient
    client chokepoint (``server._create_patient_clients``: the Google kill
    switch, token refresh, #979 network codes, #415 invalid grants, and no
    Calendar client while ``GMAIL_CALENDAR_ENABLED`` is off)."""
    from oncofiles.server import _create_patient_clients, patient_client_unavailable_reason

    clients = await _create_patient_clients(db, patient_id)
    if not clients:
        return None, patient_client_unavailable_reason(patient_id) or "not_connected"
    if clients[2] is None:
        return None, "calendar_not_granted"
    return clients[2], None


def http_status(exc: BaseException) -> int | None:
    status = getattr(getattr(exc, "resp", None), "status", None)
    if status is None:
        status = getattr(exc, "status_code", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def _is_auth_failure(exc: BaseException) -> bool:
    from oncofiles.server import _hard_auth_reason, _is_invalid_grant

    return _is_invalid_grant(exc) or bool(_hard_auth_reason(exc))


class _GoneError(Exception):
    """410: the sync token is no longer valid; list the window again."""


class _TooManyError(Exception):
    """More than ``MAX_PAGES`` pages in one listing."""


def _rfc3339(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


async def fetch_events(
    client, calendar_id: str, *, sync_token: str | None, now: datetime
) -> tuple[list[dict], str | None]:
    """Every page of one listing: ``(events, nextSyncToken)``."""
    time_min = time_max = None
    if not sync_token:
        span = timedelta(days=WINDOW_DAYS)
        time_min, time_max = _rfc3339(now - span), _rfc3339(now + span)
    events: list[dict] = []
    page: str | None = None
    for _ in range(MAX_PAGES):
        try:
            result = await asyncio.to_thread(
                client.list_event_changes,
                calendar_id,
                sync_token=sync_token,
                time_min=time_min,
                time_max=time_max,
                page_token=page,
                max_results=PAGE_SIZE,
            )
        except Exception as exc:
            if sync_token and http_status(exc) == 410:
                raise _GoneError from exc
            raise
        if not isinstance(result, dict):
            raise ValueError("calendar answer is not an object")
        events.extend(e for e in result.get("items") or [] if isinstance(e, dict))
        page = result.get("nextPageToken")
        if not page:
            token = result.get("nextSyncToken")
            return events, token if isinstance(token, str) and token else None
    raise _TooManyError


def _full_due(last_full_sync_at: Any, now: datetime) -> bool:
    last = parse_stored(last_full_sync_at)
    return last is None or now - last >= timedelta(days=FULL_RESYNC_DAYS)


async def sync_calendar(
    db,
    patient_id: str,
    client,
    source: dict,
    vocab: dict,
    semaphore: asyncio.Semaphore,
    now: datetime,
) -> Counter:
    """One chosen calendar. A network or credential failure is raised (it ends
    the patient's pass); every other failure is this calendar's result code."""
    c: Counter = Counter()
    calendar_id = source["google_calendar_id"]
    key = calendar_key(calendar_id)
    token = source.get("sync_token") or None
    if token and _full_due(source.get("last_full_sync_at"), now):
        token = None
        c["periodic_full"] += 1
    full = token is None
    try:
        try:
            events, next_token = await fetch_events(client, calendar_id, sync_token=token, now=now)
        except _GoneError:
            c["resync_410"] += 1
            full = True
            events, next_token = await fetch_events(client, calendar_id, sync_token=None, now=now)
    except Exception as exc:
        too_many = isinstance(exc, _TooManyError)
        if not too_many and (is_network_unavailable(exc) or _is_auth_failure(exc)):
            raise
        status = http_status(exc)
        if too_many:
            result, code = "failed", "too_many_events"
        else:
            result = {404: "not_found", 403: "forbidden"}.get(status, "failed")
            code = result
        c[code] += 1
        # codes only: the patient is in activity_log, never in a log line
        logger.warning(
            "calendar_import: calendar pass %s (%s %s)",
            code,
            type(exc).__name__,
            status if status is not None else "-",
        )
        async with semaphore:
            await db.save_calendar_sync(
                patient_id=patient_id, google_calendar_id=calendar_id, result=result
            )
        return c
    c["full_syncs" if full else "incremental_syncs"] += 1
    c["events"] += len(events)
    seen = {e["id"] for e in events if isinstance(e.get("id"), str)}
    async with semaphore:
        for event in events:
            mapped = map_event(event)
            if isinstance(mapped, str):
                c[f"skipped_{mapped}"] += 1
                continue
            c[await apply_event(db, patient_id, key, mapped, vocab, now)] += 1
        if full:
            c["missing_cancelled"] += await reconcile_full(db, patient_id, key, seen, now)
        await db.save_calendar_sync(
            patient_id=patient_id,
            google_calendar_id=calendar_id,
            result="ok",
            sync_token=next_token,
            full=full,
            at=_rfc3339(now),
        )
    c["calendars_ok"] += 1
    return c


def _patient_failure(db, patient_id: str, exc: BaseException) -> str:
    if is_network_unavailable(exc):
        # codes only: no patient id in a log line
        logger.warning("calendar_import: %s (%s)", NETWORK_UNAVAILABLE, type(exc).__name__)
        return NETWORK_UNAVAILABLE
    if _is_auth_failure(exc):
        from oncofiles.server import _handle_sync_exception

        _handle_sync_exception(patient_id, "calendar", exc, db=db)  # #415: logged once
        return "needs_reauth"
    # codes only: no patient id in a log line
    logger.warning("calendar_import: patient pass failed (%s)", type(exc).__name__)
    return "failed"


def _note_ok(patient_id: str) -> None:
    """A successful Calendar call: the dashboard's per-service sync time, and
    it clears a structural credential flag (#552)."""
    from oncofiles.server import _record_service_sync

    _record_service_sync(patient_id, "calendar")


_inflight: set[str] = set()


async def sync_patient(
    db,
    patient_id: str,
    semaphore: asyncio.Semaphore,
    *,
    client_for: ClientFor | None = None,
    now: datetime | None = None,
) -> Counter:
    """Every chosen calendar of one patient, then planned → occurred."""
    c: Counter = Counter()
    if not enabled():
        c["disabled"] += 1
        return c
    if patient_id in _inflight:
        c["in_flight"] += 1
        return c
    _inflight.add(patient_id)
    try:
        now = now or datetime.now(UTC)
        client, code = await (client_for or default_client_for)(db, patient_id)
        if client is None:
            c[code or "not_connected"] += 1
            return c
        async with semaphore:
            sources = await db.calendar_selection(patient_id=patient_id)
            vocab = await db.calendar_vocabulary(patient_id=patient_id)
        c["calendars"] += len(sources)
        for source in sources:
            try:
                c.update(await sync_calendar(db, patient_id, client, source, vocab, semaphore, now))
            except Exception as exc:  # noqa: BLE001 - one patient never stops the pass
                c[_patient_failure(db, patient_id, exc)] += 1
                break
        async with semaphore:
            c["now_occurred"] += await mark_occurred(db, patient_id, now)
        if c["calendars_ok"]:
            _note_ok(patient_id)
        return c
    finally:
        _inflight.discard(patient_id)


async def run_pass(
    db,
    semaphore: asyncio.Semaphore,
    *,
    client_for: ClientFor | None = None,
    now: datetime | None = None,
) -> Counter:
    """One loop iteration over every active patient with a chosen calendar."""
    c: Counter = Counter()
    if not enabled():
        c["disabled"] += 1
        return c
    async with semaphore:
        patients = await db.calendar_patients()
    for pid in patients:
        c["patients"] += 1
        c.update(await sync_patient(db, pid, semaphore, client_for=client_for, now=now))
    return c


_ERROR_CODES = (
    "not_found",
    "forbidden",
    "failed",
    "too_many_events",
    NETWORK_UNAVAILABLE,
    "needs_reauth",
)


def summarize(c: dict[str, int]) -> dict[str, int]:
    """Named totals of one pass (counts only)."""
    return {
        "patients": c.get("patients", 0),
        "calendars": c.get("calendars", 0),
        "events": c.get("events", 0),
        "written": c.get("created", 0) + c.get("updated", 0),
        "cancelled": c.get("cancelled", 0) + c.get("missing_cancelled", 0),
        "now_occurred": c.get("now_occurred", 0),
        # invitations the account has not accepted: never imported
        "not_accepted": c.get("not_accepted", 0)
        + c.get("invite_pending", 0)
        + c.get("attendees_omitted", 0),
        "errors": sum(c.get(k, 0) for k in _ERROR_CODES),
    }


JOB = IntervalJob(JOB_ID, INTERVAL_S, summarize=summarize)
JOBS = {JOB_ID: JOB}


async def calendar_import_loop(db, semaphore: asyncio.Semaphore, *, grace_s: float | None = None):
    await JOB.loop(lambda: run_pass(db, semaphore), grace_s=grace_s)


# ── after a new choice: sync that patient now (not in 30 minutes) ─────────

_kick_tasks: set[asyncio.Task] = set()


async def _kick_run(db, patient_id: str, semaphore: asyncio.Semaphore) -> None:
    try:
        counts = await sync_patient(db, patient_id, semaphore)
        # counts only: no patient id in a log line
        logger.info("calendar_import: kick synced %s", safe_counts(counts))
    except Exception as exc:  # noqa: BLE001 - a background kick never raises
        logger.error("calendar_import: kick failed (%s)", type(exc).__name__)


def kick(db, patient_id: str, semaphore: asyncio.Semaphore) -> bool:
    """Start one background sync of ``patient_id`` (local-only zone)."""
    if not enabled() or patient_id in _inflight:
        return False
    from oncofiles.cloud_guard import local_only_task

    task = asyncio.get_running_loop().create_task(
        local_only_task(JOB_ID, _kick_run)(db, patient_id, semaphore)
    )
    _kick_tasks.add(task)
    task.add_done_callback(_kick_tasks.discard)
    return True


# ── the dashboard routes (#1318 draws the card) ────────────────────────────


async def list_calendars(client) -> list[dict]:
    """The account's calendars: id, name as shown, primary, access role."""
    out: list[dict] = []
    page: str | None = None
    for _ in range(CALENDAR_LIST_MAX_PAGES):
        result = await asyncio.to_thread(client.list_calendars, page)
        if not isinstance(result, dict):
            raise ValueError("calendar list answer is not an object")
        for item in result.get("items") or []:
            if not isinstance(item, dict) or item.get("deleted"):
                continue
            cid = item.get("id")
            if not valid_calendar_id(cid):
                continue
            role = item.get("accessRole")
            out.append(
                {
                    "id": cid,
                    "name": _clean(item.get("summaryOverride") or item.get("summary"), NAME_MAX),
                    "primary": bool(item.get("primary")),
                    "access_role": role if role in ACCESS_ROLES else None,
                }
            )
        page = result.get("nextPageToken")
        if not page:
            break
    return out


def _google_error(db, patient_id: str, exc: BaseException) -> tuple[int, dict]:
    code = _patient_failure(db, patient_id, exc)
    if code == NETWORK_UNAVAILABLE:
        return 503, {"error": NETWORK_UNAVAILABLE}
    if code == "needs_reauth":
        return 409, {"error": "needs_reauth"}
    return 502, {"error": "google_failed"}


def _chosen_view(rows: list[dict]) -> list[dict]:
    return [
        {
            "id": r["google_calendar_id"],
            "selected_at": r.get("selected_at"),
            "last_sync_at": r.get("last_sync_at"),
            "last_result": r.get("last_result"),
        }
        for r in rows
    ]


async def overview(db, patient_id: str, *, client_for: ClientFor | None = None):
    """``GET /api/calendar/calendars``: ``(status, payload)``."""
    if not enabled():
        return 200, {"enabled": False}
    chosen = await db.calendar_selection(patient_id=patient_id)
    base = {"enabled": True, "max_chosen": MAX_CHOSEN, "chosen": _chosen_view(chosen)}
    client, code = await (client_for or default_client_for)(db, patient_id)
    if client is None:
        return 200, {**base, "connected": False, "code": code or "not_connected"}
    try:
        calendars = await list_calendars(client)
    except Exception as exc:  # noqa: BLE001 - mapped to a code
        return _google_error(db, patient_id, exc)
    chosen_ids = {r["google_calendar_id"] for r in chosen}
    listed = {c["id"] for c in calendars}
    for cal in calendars:
        cal["chosen"] = cal["id"] in chosen_ids
    return 200, {
        **base,
        "connected": True,
        "calendars": calendars,
        "chosen_not_listed": sorted(chosen_ids - listed),
    }


def validate_ids(raw: Any) -> tuple[list[str], str | None]:
    if not isinstance(raw, list):
        return [], "calendar_ids_invalid"
    ids = list(dict.fromkeys(raw))
    if not all(valid_calendar_id(i) for i in ids):
        return [], "calendar_ids_invalid"
    if len(ids) > MAX_CHOSEN:
        return [], "too_many_calendars"
    return ids, None


async def choose(db, patient_id: str, raw_ids: Any, *, client_for: ClientFor | None = None):
    """``POST /api/calendar/selection``: ``(status, payload)``. Every chosen id
    must be listed in the account's calendar list right now; an empty list
    stops reading every calendar (the visits already imported stay)."""
    if not enabled():
        return 409, {"enabled": False}
    ids, err = validate_ids(raw_ids)
    if err:
        return 400, {"error": err}
    if ids:
        client, code = await (client_for or default_client_for)(db, patient_id)
        if client is None:
            return 409, {"error": code or "not_connected"}
        try:
            listed = {c["id"] for c in await list_calendars(client)}
        except Exception as exc:  # noqa: BLE001 - mapped to a code
            return _google_error(db, patient_id, exc)
        unknown = [i for i in ids if i not in listed]
        if unknown:
            return 400, {"error": "unknown_calendar", "unknown": len(unknown)}
    counts = await db.set_calendar_selection(patient_id=patient_id, calendar_ids=ids)
    # counts only: no patient id in a log line
    logger.info("calendar_import: choice %s", safe_counts(counts))
    return 200, {
        "enabled": True,
        **counts,
        "chosen": _chosen_view(await db.calendar_selection(patient_id=patient_id)),
    }


def _reset_for_tests() -> None:
    JOB.reset()
    _inflight.clear()

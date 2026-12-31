"""Did every received mail reach us? A check against the provider's own list (#1689).

``/inbound/brevo`` answers 500 / 503 when a mail cannot be queued and used to
count on the provider sending it again. The provider documents no such promise
for inbound mail, so a refused mail could be lost without a trace. Its API
keeps 30 days of received mails with a log per mail (``webhookDelivered`` |
``webhookFailed``). Once an hour this check lists the last ``WINDOW_H`` hours
and asks for the log of every mail to an address of ours: a mail without
``webhookDelivered`` after ``SETTLE_MIN`` minutes was not handed over, and one
whose log stays unreadable for ``MAX_ATTEMPTS`` passes counts as such.

Read only: nothing is written here or at the provider, and nothing is fetched
again by itself. An undelivered mail raises the alert ``inbound_undelivered``
and a check that failed or left something out ``inbound_compare_incomplete``
(operator ``/readiness``, admin inbound panel). How far the check got is kept
in memory, so a restart checks the last ``WINDOW_H`` hours again.

Off unless ``INBOUND_COMPARE_ENABLED`` is exactly ``true``; it reuses
``BREVO_API_KEY``. The provider's answers hold addresses and a subject: they
are read for the check only, never logged, stored or returned. Counts and
codes only leave this module.
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections import Counter
from datetime import UTC, datetime, timedelta

from oncofiles import inbound_email, inbound_welcome

logger = logging.getLogger(__name__)

ENABLED_ENV = "INBOUND_COMPARE_ENABLED"
EVENTS_URL = "https://api.brevo.com/v3/inbound/events"
ALERT = "inbound_undelivered"
ALERT_INCOMPLETE = "inbound_compare_incomplete"
INCOMPLETE = ("list_cut", "waiting", "unread", "unreadable")

INTERVAL_S = 3600
WINDOW_H = 48
MAX_BACK_DAYS = 29  # the provider keeps and serves 30
OVERLAP = timedelta(hours=1)
SETTLE_MIN = 30
MAX_ATTEMPTS = 3
PAGE_SIZE = 100
MAX_PAGES = 5
MAX_DETAILS = 100  # logs asked for in one pass; the rest waits for the next one
TIMEOUT_S = 20.0
# One pass asks for at most this long (plus the request under way): it runs inside
# the inbound loop, whose own work a slow provider must not hold back.
BUDGET_S = 120.0
MAX_ANSWER_BYTES = 1024 * 1024

_UUID_RE = re.compile(r"[A-Za-z0-9-]{8,64}")

# an answer about one mail; anything else (401, 429, 5xx, network) is the provider
_ONE_MAIL_CODES = frozenset({"http_400", "http_404", "too_large", "not_json", "shape"})

_checked: dict[str, datetime] = {}  # settled uuid -> the date of its mail
_failed: Counter = Counter()  # uuid -> passes that could not read its log
_cursor: datetime | None = None  # everything before it is settled
_last_run = 0.0


class ProviderError(Exception):
    """The provider could not be asked; ``code`` is safe to log."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def enabled() -> bool:
    return os.environ.get(ENABLED_ENV, "").strip() == "true" and bool(
        os.environ.get(inbound_email.BREVO_API_KEY_ENV, "")
    )


async def _get(client, url: str, params: dict | None = None) -> dict:
    import httpx

    try:
        resp = await client.get(url, params=params)
    except httpx.TransportError as exc:
        raise ProviderError("network") from exc
    if resp.status_code != 200:
        raise ProviderError(f"http_{resp.status_code}")
    if len(resp.content) > MAX_ANSWER_BYTES:
        raise ProviderError("too_large")
    try:
        body = resp.json()
    except ValueError as exc:
        raise ProviderError("not_json") from exc
    if not isinstance(body, dict):
        raise ProviderError("shape")
    return body


def _instant(value) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _stamp(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


async def _ours(db, recipient: str) -> bool:
    """An address that routes today: welcome@ or a live document address. Mail
    to any other address is dropped by the route on purpose."""
    if inbound_welcome.is_welcome_address(recipient):
        return True
    token = inbound_email.token_from_address(recipient)
    if token is None:
        return False
    row, _reason = await inbound_email.lookup_address(db, token, count=False)
    return row is not None


async def _listed(
    client, start: datetime, end: datetime, counts: Counter, deadline: float
) -> list[tuple]:
    """``(date, uuid, recipient)`` of the received mails, oldest first."""
    out: list[tuple[datetime, str, str]] = []
    for page in range(MAX_PAGES):
        if page and time.monotonic() >= deadline:
            break
        body = await _get(
            client,
            EVENTS_URL,
            {"startDate": _stamp(start), "endDate": _stamp(end), "sort": "asc",
             "limit": PAGE_SIZE, "offset": page * PAGE_SIZE},
        )  # fmt: skip
        events = body.get("events") or []
        if not isinstance(events, list):
            raise ProviderError("shape")
        for event in events:
            event = event if isinstance(event, dict) else {}
            at, uid = _instant(event.get("date")), str(event.get("uuid") or "")
            if at is None or not _UUID_RE.fullmatch(uid):
                counts["unreadable"] += 1
            else:
                out.append((at, uid, str(event.get("recipient") or "")))
        if len(events) < PAGE_SIZE:
            return sorted(out)
    counts["list_cut"] += 1
    return sorted(out)


async def _delivered(client, uid: str) -> bool | None:
    """The provider's verdict on one mail; None = its log could not be read now."""
    try:
        body = await _get(client, f"{EVENTS_URL}/{uid}")
        logs = body.get("logs")
        if not isinstance(logs, list):
            raise ProviderError("shape")
    except ProviderError as exc:
        if exc.code not in _ONE_MAIL_CODES:
            raise  # the provider as a whole: the pass stops, the next one goes on
        _failed[uid] += 1
        return False if _failed[uid] >= MAX_ATTEMPTS else None
    return "webhookDelivered" in {e.get("type") for e in logs if isinstance(e, dict)}


async def compare(db, semaphore, *, now: datetime | None = None) -> Counter:
    """One pass, oldest mail first; counts only. Raises :class:`ProviderError`.

    ``semaphore`` (the single DB connection) is held for the address lookups
    only, never while the provider is asked. The next pass starts at the first
    mail this one left open, so a flood delays the check and skips nothing. A
    pass that left anything out raises ``inbound_compare_incomplete``."""
    import httpx

    global _cursor
    now = now or datetime.now(UTC)
    start = _cursor if _cursor else now - timedelta(hours=WINDOW_H)
    start = max(start, now - timedelta(days=MAX_BACK_DAYS))
    counts: Counter = Counter()
    deadline = time.monotonic() + BUDGET_S
    headers = {"api-key": os.environ[inbound_email.BREVO_API_KEY_ENV], "accept": "application/json"}
    async with httpx.AsyncClient(
        timeout=TIMEOUT_S, follow_redirects=False, headers=headers
    ) as client:
        settled_by = now - timedelta(minutes=SETTLE_MIN)
        found = await _listed(client, start, now, counts, deadline)
        listed = [e for e in found if e[0] <= settled_by]
        due = [e for e in listed if e[1] not in _checked]
        async with semaphore:
            ours = [e for e in due if await _ours(db, e[2])]
        known = {uid for _at, uid, _to in ours}
        for at, uid, _to in due:
            if uid not in known:
                counts["other_address"] += 1
                _checked[uid] = at
        # a record's own address first: a flood to the public one never delays it
        ours.sort(key=lambda e: (inbound_welcome.is_welcome_address(e[2]), e[0]))
        for n, (at, uid, _to) in enumerate(ours):
            if n >= MAX_DETAILS or time.monotonic() >= deadline:
                counts["waiting"] = len(ours) - n
                break
            verdict = await _delivered(client, uid)
            if verdict is None:
                counts["unread"] += 1
                continue
            counts["delivered" if verdict else "undelivered"] += 1
            if not verdict:
                inbound_email.note_alert(ALERT)
            _failed.pop(uid, None)
            _checked[uid] = at
    left = [at for at, uid, _to in listed if uid not in _checked]
    if left:
        _cursor = left[0]
    elif counts["list_cut"]:
        _cursor = max(at for at, _uid, _to in listed) if listed else start
    else:
        _cursor = settled_by - OVERLAP  # a mail may be listed a little late
    for uid in [u for u, at in _checked.items() if at < _cursor - OVERLAP]:
        del _checked[uid]
    if counts["undelivered"]:
        logger.warning(
            "inbound: %d received mails were not handed over by the provider alert=%s",
            counts["undelivered"],
            ALERT,
        )
    if any(counts[k] for k in INCOMPLETE):
        _note_incomplete({k: counts[k] for k in INCOMPLETE if counts[k]})
    return +counts


def _note_incomplete(why: dict) -> None:
    """A check that did not see everything never looks like a clean one."""
    inbound_email.note_alert(ALERT_INCOMPLETE)
    logger.warning("inbound: provider list check incomplete %s alert=%s", why, ALERT_INCOMPLETE)


async def run_if_due(db, semaphore) -> dict[str, int]:
    """The hourly check inside the ``inbound_queue`` loop; never raises."""
    global _last_run
    if not enabled() or (_last_run and time.monotonic() - _last_run < INTERVAL_S):
        return {}
    _last_run = time.monotonic()
    try:
        counts = await compare(db, semaphore)
    except ProviderError as exc:
        logger.warning("inbound: provider list not read code=%s", exc.code)
        _note_incomplete({"failed": 1})
        return {"failed": 1}
    except Exception as exc:  # noqa: BLE001 - a check never stops the queue
        logger.error("inbound: provider list check failed (%s)", type(exc).__name__)
        _note_incomplete({"failed": 1})
        return {"failed": 1}
    return {"checked": 1, **counts}


def _reset_for_tests() -> None:
    global _last_run, _cursor
    _checked.clear()
    _failed.clear()
    _cursor = None
    _last_run = 0.0

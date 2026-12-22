"""The chat core's one notion of "today" (#1052).

The server runs in UTC, the patients live in Central Europe: between local
midnight and 01:00 / 02:00 the UTC date is still yesterday. Every "today" of
the chat core (the system prompt's date, relative-date normalisation, the
date-question fallback of the scorecard) comes from :func:`today`, the ISO
date in the patient zone.

The zone is the runtime env ``CHAT_TIMEZONE`` (an IANA name), default
``Europe/Bratislava``; an unknown value falls back to the default with one
warning. The env is read at call time, so a test or an env change needs no
reload. Quota windows keyed on the UTC day are not "today" and stay UTC.
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

DEFAULT_TIMEZONE = "Europe/Bratislava"
ENV = "CHAT_TIMEZONE"

_warned: set[str] = set()
# #1588: the play cell's invented patient is dated 2027; its lifespan pins
# "today" shortly after the last seeded event. Production never pins.
_pinned: str | None = None


def pin_today(iso: str | None) -> None:
    """Process-wide fixed "today" (``YYYY-MM-DD``), or None to follow the clock
    again. Only ``play_server.play_lifespan`` calls it."""
    global _pinned
    _pinned = date.fromisoformat(iso).isoformat() if iso else None


def pinned_today() -> str | None:
    return _pinned


def zone() -> ZoneInfo:
    """The patient zone: ``CHAT_TIMEZONE`` if valid, else the default."""
    name = (os.environ.get(ENV) or "").strip()
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            if name not in _warned:
                _warned.add(name)
                logger.warning("chat: %s is not a known time zone, using %s", ENV, DEFAULT_TIMEZONE)
    return ZoneInfo(DEFAULT_TIMEZONE)


def today(now: datetime | None = None) -> str:
    """ISO date (``YYYY-MM-DD``) of ``now`` (default: the current instant) in
    the patient zone. A naive ``now`` is taken as UTC."""
    if now is None and _pinned:
        return _pinned
    instant = now or datetime.now(UTC)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=UTC)
    return instant.astimezone(zone()).date().isoformat()

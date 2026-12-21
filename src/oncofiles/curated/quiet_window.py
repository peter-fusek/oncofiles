"""Quiet window for background local-model work (runtime env ``LOCAL_LLM_QUIET_WINDOW``).

Infra sometimes needs the shared local model for itself (a night model test, a
model swap). Inside the window the background paths that would start NEW model
work leave it alone, and none of them counts that as a failed attempt:

* the curated continuous loop still probes (read-only) but starts no turn;
* the nightly sweep and its same-night retries wait: a sweep whose slot falls
  inside the window runs once the window has ended;
* the automatic post-filing extraction (#1137) makes no pass (no state row is
  written, so no attempt and no backoff);
* the trial holding reader waits (``holding_extract.lm_busy``).

Work already running is never interrupted, and nothing a person starts (the
dashboard chat, an operator tool) is held back.

Format ``HH:MM-HH:MM`` in the patient zone (``chat.clock.zone``, default
Europe/Bratislava); a window may cross midnight (``23:30-05:30``). Unset or
empty = off (the default). An unreadable value is off too, with one warning.
Read at call time.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, time

logger = logging.getLogger(__name__)

ENV = "LOCAL_LLM_QUIET_WINDOW"
REASON = "quiet_window"

_SPEC = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")
_warned: set[str] = set()


def parse(raw: str | None) -> tuple[time, time] | None:
    """``(start, end)`` of a ``HH:MM-HH:MM`` value, or None (off / unreadable)."""
    if not raw or not raw.strip():
        return None
    m = _SPEC.match(raw)
    if m is not None:
        h1, m1, h2, m2 = (int(g) for g in m.groups())
        if h1 < 24 and h2 < 24 and m1 < 60 and m2 < 60 and (h1, m1) != (h2, m2):
            return time(h1, m1), time(h2, m2)
    if raw not in _warned:
        _warned.add(raw)
        logger.warning("%s is not HH:MM-HH:MM: no quiet window", ENV)
    return None


def window() -> tuple[time, time] | None:
    """The configured window, or None."""
    return parse(os.environ.get(ENV))


def active(now: datetime | None = None) -> bool:
    """Is ``now`` (default: the current time) inside the quiet window?"""
    span = window()
    if span is None:
        return False
    from oncofiles.chat import clock

    zone = clock.zone()
    local = (now or datetime.now(zone)).astimezone(zone)
    t = local.time().replace(second=0, microsecond=0)
    start, end = span
    if start < end:
        return start <= t < end
    return t >= start or t < end  # crosses midnight


def state(now: datetime | None = None) -> dict:
    """Operator view: whether a window is set and whether it is active."""
    span = window()
    return {
        "configured": span is not None,
        "window": f"{span[0]:%H:%M}-{span[1]:%H:%M}" if span else None,
        "active": active(now) if span else False,
    }


def _reset_for_tests() -> None:
    _warned.clear()

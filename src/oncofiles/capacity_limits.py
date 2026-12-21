"""Discovery caps before the directory listing goes live (#1555).

Two global daily budgets, both counted in the DB over a rolling 24 hours (so
they hold across the two containers of a rolling deploy), both OFF while
their env is unset:

``DCR_REGISTRATION_DAILY_MAX``
    New Dynamic Client Registration rows (``mcp_oauth_clients``). Over it
    ``POST /register`` answers ``429`` with ``error: registration_capacity``
    (``persistent_oauth.RegistrationCapacityError``, mapped by
    ``register_guard``). A deduped identical registration
    (``DCR_DEDUPE_ENABLED=true``) creates no row and is never refused.

``MAX_NEW_PATIENTS_PER_DAY`` (+ ``INVITE_SIGNUP_RESERVE``)
    New ``patients`` rows from every creation path (``Database.insert_patient``
    takes the limit; the dashboard wizard and the welcome@ trial pass it).
    Ordinary sign-ups may use ``max - reserve``; onboarding-gate invitees and
    admins may use the whole budget. Over it the path answers the reason
    ``signup_capacity`` (dashboard: 429 JSON with ``message_sk`` /
    ``message_en`` "try later"; welcome@: listed, not answered). Never a 5xx.

Alerts: each check records the window's count; at or above
:data:`ALERT_RATIO` of the cap ``alerting`` is true. Counters, counts and
booleans only, on operator ``/readiness.capacity`` (never ``/health``).
The existing per-account caps stay as they are.

Env values are read at call time; an unreadable or non-positive value is
"off" (one warning per value).
"""

from __future__ import annotations

import logging
import os
import time

logger = logging.getLogger(__name__)

ALERT_RATIO = 0.8

DCR_ENV = "DCR_REGISTRATION_DAILY_MAX"
DCR_DEDUPE_ENV = "DCR_DEDUPE_ENABLED"
SIGNUP_ENV = "MAX_NEW_PATIENTS_PER_DAY"
RESERVE_ENV = "INVITE_SIGNUP_RESERVE"

REGISTRATION_CAPACITY = "registration_capacity"
SIGNUP_CAPACITY = "signup_capacity"

SIGNUP_MESSAGE_SK = (
    "Dnes sa už registrovalo veľa nových používateľov. Skúste to prosím neskôr, najlepšie zajtra."
)
SIGNUP_MESSAGE_EN = "Many new people signed up today. Please try again later, preferably tomorrow."

_warned: set[tuple[str, str]] = set()


def _env_cap(name: str) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value <= 0:
        if (name, raw) not in _warned:
            _warned.add((name, raw))
            logger.warning("%s is not a positive integer; the cap is off", name)
        return None
    return value


def dcr_daily_max() -> int | None:
    return _env_cap(DCR_ENV)


def dcr_dedupe_enabled() -> bool:
    return os.environ.get(DCR_DEDUPE_ENV, "").strip().lower() == "true"


def signup_daily_max() -> int | None:
    return _env_cap(SIGNUP_ENV)


def invite_reserve() -> int:
    """The reserved slice, clamped to the cap (0 while the cap is off)."""
    cap = signup_daily_max()
    if cap is None:
        return 0
    raw = os.environ.get(RESERVE_ENV, "").strip()
    try:
        reserve = int(raw) if raw else 0
    except ValueError:
        reserve = 0
    return max(0, min(reserve, cap))


def signup_limit(*, reserved: bool) -> int | None:
    """The patient-row limit for one creation: None = no cap.

    ``reserved`` (an onboarding-gate invitee or an admin) may use the whole
    budget; everyone else the budget minus the reserve."""
    cap = signup_daily_max()
    if cap is None:
        return None
    return cap if reserved else cap - invite_reserve()


class SignupCapacityError(Exception):
    """The daily new-patient budget is spent (reason ``signup_capacity``)."""

    reason = SIGNUP_CAPACITY


def signup_refusal_payload() -> dict:
    return {
        "error": SIGNUP_CAPACITY,
        "message_sk": SIGNUP_MESSAGE_SK,
        "message_en": SIGNUP_MESSAGE_EN,
    }


# ── counters (in memory, counts only) ────────────────────────────────────


def _blank() -> dict:
    return {
        "checks": 0,
        "refused": 0,
        "count_failed": 0,
        "last_count": None,
        "last_checked_at": None,
        "alert_events": 0,
    }


_state: dict[str, dict] = {"dcr": _blank(), "signup": _blank()}
_dcr_deduped = 0


def note_count(kind: str, count: int, cap: int | None) -> None:
    s = _state[kind]
    s["checks"] += 1
    s["last_count"] = int(count)
    s["last_checked_at"] = int(time.time())
    if cap and count >= ALERT_RATIO * cap:
        s["alert_events"] += 1


def note_refused(kind: str) -> None:
    _state[kind]["refused"] += 1


def note_count_failed(kind: str) -> None:
    _state[kind]["count_failed"] += 1


def note_dcr_deduped() -> None:
    global _dcr_deduped
    _dcr_deduped += 1


def _view(kind: str, cap: int | None) -> dict:
    s = dict(_state[kind])
    count = s["last_count"]
    s["cap"] = cap
    s["alerting"] = bool(cap and count is not None and count >= ALERT_RATIO * cap)
    return s


def status() -> dict:
    """Operator ``/readiness.capacity``: caps, counts and counters only."""
    dcr = _view("dcr", dcr_daily_max())
    dcr["dedupe_enabled"] = dcr_dedupe_enabled()
    dcr["deduped"] = _dcr_deduped
    signup = _view("signup", signup_daily_max())
    signup["invite_reserve"] = invite_reserve()
    return {"alert_ratio": ALERT_RATIO, "dcr": dcr, "signup": signup}


def reset_for_tests() -> None:
    global _dcr_deduped
    _state["dcr"] = _blank()
    _state["signup"] = _blank()
    _dcr_deduped = 0
    _warned.clear()


# ── the rolling window of the sign-up budget ─────────────────────────────

WINDOW_S = 24 * 3600
_TS = "%Y-%m-%dT%H:%M:%SZ"  # the text ``patients.created_at`` DEFAULT writes


def window_start(now: float | None = None) -> str:
    """Start of the rolling 24-hour window, as ``patients.created_at`` text."""
    from datetime import UTC, datetime

    t = time.time() if now is None else now
    return datetime.fromtimestamp(t - WINDOW_S, UTC).strftime(_TS)

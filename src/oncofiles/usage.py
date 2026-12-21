"""Daily usage counters per patient (#709, maintainer decisions 2026-12-04).

``record(db, patient_id, signal)`` adds one to ``usage_daily`` (patient, UTC
day, signal) with an upsert. Counts only: never an id, a filename, a text or
an address. It never raises (a failed write logs one line with the exception
class and counts ``write_failures``), so a counter can never change what a
route answers.

Signals (``SIGNALS``, vocab domain ``usage_signal``):

* ``session``: one per dashboard session (token tid) per patient per UTC day;
  the in-memory dedupe ``note_session`` decides, bounded by
  ``SESSION_KEYS_MAX`` (oldest evicted: at worst a session counts twice);
* ``doc_detail_open``: ``/api/doc-detail`` opened;
* ``quicklook_open``: the quick look's large preview asked for
  (``/api/doc-thumbnails?size=l``, one id per call; no client beacon);
* ``upload_file``: one file stored by ``/api/upload``;
* ``export``: one ZIP export started (``/api/patient-export``);
* ``chat_turn``: one dashboard chat turn accepted (``/api/chat``);
* ``inbound_mail_filed``: one e-mail whose files were filed for the patient;
* ``health_facts_save`` / ``health_facts_summary``: one MCP save / summary of
  health facts by the record's owner (#1560).

The dashboard signals are counted only for the patient's own caregiver
signed in to the dashboard (``server._note_dashboard_usage``): an admin's
read-only view and the operator bearer are not adoption.

Also the code lists of the #709 ``activity_log`` columns (``client_kind``,
``result``, ``channel``), so ``vocab`` reads them from one place. This module
imports nothing from ``oncofiles`` at import time.
"""

from __future__ import annotations

import logging
from collections import Counter, OrderedDict
from datetime import UTC, datetime

logger = logging.getLogger(__name__)

SIGNALS = (
    "session",
    "doc_detail_open",
    "quicklook_open",
    "upload_file",
    "export",
    "chat_turn",
    "inbound_mail_filed",
    "health_facts_save",
    "health_facts_summary",
)
DASHBOARD_SIGNALS = SIGNALS[:6]

# activity_log.client_kind: which MCP client made the call (persistent_oauth)
CLIENT_KINDS = ("claude", "chatgpt", "loopback", "bearer", "stdio", "other")
# activity_log.result / .channel on chat_turn rows (chat.core._audit)
CHAT_TURN_RESULTS = ("answered", "not_found", "refused", "error")
CHAT_TURN_CHANNELS = ("dashboard", "signal", "scorecard")

SESSION_KEYS_MAX = 20_000

_counters: Counter = Counter()
_sessions: OrderedDict[tuple[str, str, str], None] = OrderedDict()


def today(now: datetime | None = None) -> str:
    """The UTC day (ISO date) a count goes to."""
    return (now or datetime.now(UTC)).astimezone(UTC).date().isoformat()


def note_session(session_key: str, patient_id: str, day: str | None = None) -> bool:
    """True the first time this session sees this patient on this UTC day."""
    key = (session_key, patient_id, day or today())
    if key in _sessions:
        return False
    _sessions[key] = None
    while len(_sessions) > SESSION_KEYS_MAX:
        _sessions.popitem(last=False)
    return True


async def record(db, patient_id: str, signal: str, *, n: int = 1, day: str | None = None) -> bool:
    """Add ``n`` to the patient's counter of ``signal`` today; never raises."""
    if signal not in SIGNALS:
        _counters["unknown_signal"] += 1
        return False
    try:
        await db.bump_usage_daily(patient_id=patient_id, day=day or today(), signal=signal, n=n)
    except Exception as exc:  # noqa: BLE001 - a counter never changes an answer
        _counters["write_failures"] += 1
        logger.warning("usage: counter write failed (%s)", type(exc).__name__)
        return False
    _counters["recorded"] += 1
    return True


def counters() -> dict[str, int]:
    """In-memory counts (recorded, write_failures, unknown_signal); no ids."""
    return {k: int(_counters.get(k, 0)) for k in ("recorded", "write_failures", "unknown_signal")}


def _reset_for_tests() -> None:
    _counters.clear()
    _sessions.clear()

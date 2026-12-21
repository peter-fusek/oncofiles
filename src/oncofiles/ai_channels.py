"""AI-channel funnel counters, from "seen" to "granted" (#1556, first part).

Counts and codes only: never a patient id, slug, address, client name,
redirect URI, User-Agent string or any free text.

Signals (``SIGNALS``), each counted by a class code (``CLASSES``):

* ``anon_tools_list``: a served anonymous ``tools/list`` on ``/mcp``, by
  User-Agent class (``mcp_anon.UA_CLASSES``). Counted inside ``mcp_anon``
  (stdlib only, its import lock) and taken over here at every read / flush.
* ``dcr_registered`` / ``dcr_refused``: an OAuth dynamic client registration
  accepted / refused (redirect URI off the allowlist, reserved or invalid
  name), by client kind from the REGISTERED redirect URIs
  (``persistent_oauth.client_kind_for_redirects``), never ``client_name``.
* ``consent_shown`` / ``consent_accepted``: the server-rendered consent page
  shown, and its form accepted (nonce valid, the flow forwarded), by client
  kind. Abandoned = shown minus accepted of the same day (read time only).
* ``grant_issued``: an authorization code exchanged for a token pair, by
  client kind.
* ``health_fact_stored`` / ``health_fact_needs_info`` / ``health_fact_refused``:
  one item of a ``health_facts_save`` call by its outcome (stored, duplicate
  or replayed / a needs_info question / refused or invalid), by client kind
  (#1560).

Aggregation in memory keyed by (UTC day, signal, class). :func:`record` never
raises. The lifespan loop ``discovery_flush`` (every ``FLUSH_INTERVAL_S``) and
the lifespan's shutdown upsert the drained counters into ``discovery_daily``
(operational, not patient data), on the event loop, one commit per flush; a
failed flush puts the counters back. Retention: the #709 adoption rule (13
months, ``adoption_sql.DISCOVERY_TABLES``). Operator ``/readiness.ai_channels``
shows today's counts since process start (:func:`today_status`), never
``/health``.
"""

from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime

from oncofiles import mcp_anon
from oncofiles.interval_job import IntervalJob

logger = logging.getLogger(__name__)

JOB_ID = "discovery_flush"
FLUSH_INTERVAL_S = 300

SIGNALS: tuple[str, ...] = (
    "anon_tools_list",
    "dcr_registered",
    "dcr_refused",
    "consent_shown",
    "consent_accepted",
    "grant_issued",
    "health_fact_stored",
    "health_fact_needs_info",
    "health_fact_refused",
)
# ``persistent_oauth.client_kind_for_redirects`` answers one of these.
CLIENT_KINDS: tuple[str, ...] = ("claude", "chatgpt", "loopback", "other")
UA_CLASSES: tuple[str, ...] = mcp_anon.UA_CLASSES
CLASSES: tuple[str, ...] = tuple(dict.fromkeys((*UA_CLASSES, *CLIENT_KINDS)))
# Which classes a signal may carry (anything else is counted as ``other``).
_SIGNAL_CLASSES: dict[str, tuple[str, ...]] = {
    s: (UA_CLASSES if s == "anon_tools_list" else CLIENT_KINDS) for s in SIGNALS
}

# key = (usage_date, signal, class_code)
_Key = tuple[str, str, str]
_lock = threading.Lock()
_counts: dict[_Key, int] = {}
_today: dict = {}
_stats: dict[str, int] = {}


def _reset_stats() -> None:
    _stats.clear()
    _stats.update(
        {"recorded": 0, "record_errors": 0, "flushes": 0, "flush_errors": 0, "rows_written": 0}
    )


_reset_stats()


def _day() -> str:
    return datetime.now(UTC).date().isoformat()


def _clean(signal, cls) -> tuple[str, str] | None:
    if signal not in SIGNALS:
        return None
    allowed = _SIGNAL_CLASSES[signal]
    return signal, (cls if cls in allowed else "other")


def _add(day: str, signal: str, cls: str, n: int) -> None:
    """Under ``_lock``."""
    key = (day, signal, cls)
    _counts[key] = _counts.get(key, 0) + n
    if _today.get("day") != day:
        _today.clear()
        _today.update({"day": day, "counts": {}})
    per = _today["counts"].setdefault(signal, {})
    per[cls] = per.get(cls, 0) + n


def _pull_anon() -> None:
    """Move the pending anonymous catalogue hits of ``mcp_anon`` in, dated
    today (the flush runs every few minutes, so a hit is never misdated by
    more than that across midnight)."""
    hits = mcp_anon.take_anon_hits()
    if not hits:
        return
    day = _day()
    with _lock:
        for cls, n in hits.items():
            if isinstance(n, int) and n > 0:
                clean = _clean("anon_tools_list", cls)
                if clean:
                    _add(day, *clean, n)
                    _stats["recorded"] += n


def record(signal: str, cls: str | None) -> None:
    """Count one event. Never raises (a failure is only counted)."""
    try:
        clean = _clean(signal, cls)
        if clean is None:
            _stats["record_errors"] += 1
            return
        with _lock:
            _add(_day(), *clean, 1)
            _stats["recorded"] += 1
    except Exception:  # noqa: BLE001 - telemetry never breaks a request
        _stats["record_errors"] = _stats.get("record_errors", 0) + 1


def record_client(signal: str, redirect_uris) -> None:
    """Count one event of an OAuth client, classed by its redirect URIs."""
    try:
        from oncofiles.persistent_oauth import client_kind_for_redirects

        kind = client_kind_for_redirects(redirect_uris)
    except Exception:  # noqa: BLE001
        kind = "other"
    record(signal, kind)


def drain() -> list[dict]:
    """Take every aggregated row out of memory (the flush)."""
    _pull_anon()
    with _lock:
        snapshot = dict(_counts)
        _counts.clear()
    return [
        {"usage_date": k[0], "signal": k[1], "class_code": k[2], "event_count": v}
        for k, v in sorted(snapshot.items())
    ]


def _restore(rows: list[dict]) -> None:
    with _lock:
        for r in rows:
            key = (r["usage_date"], r["signal"], r["class_code"])
            _counts[key] = _counts.get(key, 0) + r["event_count"]


async def flush(db) -> dict[str, int]:
    """Upsert the drained counters (event loop only: the single DB
    connection). A failed write puts every drained row back and re-raises."""
    rows = drain()
    if not rows:
        return {"rows_written": 0}
    try:
        n = await db.flush_discovery_daily(rows)
    except Exception:
        _restore(rows)
        _stats["flush_errors"] += 1
        raise
    _stats["flushes"] += 1
    _stats["rows_written"] += n
    logger.info("ai channels flush: %d rows", n)
    return {"rows_written": n}


def today_status() -> dict:
    """Operator ``/readiness.ai_channels``: today's counts since process
    start by signal and class, consent abandoned (shown minus accepted, per
    class), the aggregation counters and the flush loop state."""
    _pull_anon()
    day = _day()
    with _lock:
        counts = (
            {s: dict(c) for s, c in _today.get("counts", {}).items()}
            if _today.get("day") == day
            else {}
        )
        pending = len(_counts)
    shown, accepted = counts.get("consent_shown", {}), counts.get("consent_accepted", {})
    abandoned = {
        k: max(0, shown.get(k, 0) - accepted.get(k, 0))
        for k in shown
        if shown.get(k, 0) > accepted.get(k, 0)
    }
    return {
        "day": day,
        "today": {s: counts.get(s, {}) for s in SIGNALS},
        "consent_abandoned_today": abandoned,
        "pending_keys": pending,
        **dict(_stats),
        "flush": DISCOVERY_FLUSH.status(),
    }


def summarize(c: dict[str, int]) -> dict[str, int]:
    return {"rows_written": c.get("rows_written", 0)}


DISCOVERY_FLUSH = IntervalJob(JOB_ID, FLUSH_INTERVAL_S, summarize=summarize)
JOBS = {JOB_ID: DISCOVERY_FLUSH}


async def discovery_flush_loop(db, semaphore=None, *, grace_s: float | None = None) -> None:
    """The lifespan loop: one :func:`flush` every ``FLUSH_INTERVAL_S``, under
    the shared DB semaphore when one is given."""

    async def _once():
        if semaphore is None:
            return await flush(db)
        async with semaphore:
            return await flush(db)

    await DISCOVERY_FLUSH.loop(_once, grace_s=grace_s)


def _reset_for_tests() -> None:
    mcp_anon.take_anon_hits()
    with _lock:
        _counts.clear()
        _today.clear()
    _reset_stats()
    DISCOVERY_FLUSH.reset()

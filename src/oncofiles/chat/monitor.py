"""Chat monitoring (#1026 step 5): in-memory counters of finished chat turns.

``chat.core.answer`` calls ``record_end`` with the end event of every turn of a
person (dashboard or Signal): the ``done`` event's codes and counts, or an
``error`` event's code; a turn that ends without either (the client left) is
``record_cancelled``. The background chat scorecard (``chat-scorecard:``
principal or the scorecard's background context) is never recorded: the core
decides the channel and passes ``None`` for it.

What is kept: per UTC day (``DAY_KEEP`` days) turns by result, totals by result
and channel, refusals, grounding repairs (turns pruned / regenerated / replaced
by the guard), not-found reasons, errors by code and the seconds of the last
``SECONDS_WINDOW`` finished turns (p50 / p95). Codes and counts only: never a
question, an answer, a citation, a name or a patient id. Everything lives in
memory since process start (``since`` in the payload); a restart starts from
zero.

Alert ``grounding_failures_high``: over the last ``ALERT_WINDOW_TURNS``
answer-attempting turns (``done`` and not refused) of the last
``ALERT_WINDOW_S`` seconds, the share whose answer the grounding guard replaced
(result ``grounding_replaced`` or not-found reason ``grounding``) is at or above
``ALERT_SHARE`` with at least ``ALERT_MIN_SAMPLE`` turns in the window. While
it holds, one WARNING line (counts only) at most every ``ALERT_LOG_INTERVAL_S``.

Served on operator ``/readiness.chat`` and the admin route ``/api/admin/chat``;
never on ``/health``.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import Counter, deque
from datetime import UTC, datetime, timedelta

logger = logging.getLogger(__name__)

RESULTS = ("answered", "not_found", "refused", "error", "cancelled")
CHANNELS = ("dashboard", "signal")
DAY_KEEP = 7
SECONDS_WINDOW = 200
ALERT_WINDOW_TURNS = 50
ALERT_WINDOW_S = 24 * 3600
ALERT_MIN_SAMPLE = 10
ALERT_SHARE = 0.25
ALERT_LOG_INTERVAL_S = 3600
ALERT_CODE = "grounding_failures_high"
# Codes are short identifiers; anything else is counted as ``other`` (a code
# never carries text, but the monitor does not trust its input to be one).
_CODE_MAX = 40

_lock = threading.Lock()


def _now_wall() -> datetime:
    return datetime.now(UTC)


def _code(value, default: str = "other") -> str:
    if not isinstance(value, str) or not value or len(value) > _CODE_MAX:
        return default
    if not all(c.isascii() and (c.isalnum() or c in "_-:.") for c in value):
        return default
    return value


def _count(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


class _State:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.since = _now_wall()
        self.days: dict[str, Counter] = {}
        self.totals: Counter = Counter()
        self.channels: Counter = Counter()
        self.grounding: Counter = Counter()
        self.not_found: Counter = Counter()
        self.errors: Counter = Counter()
        self.seconds: deque[float] = deque(maxlen=SECONDS_WINDOW)
        # (monotonic time, grounding failure?) of answer-attempting turns
        self.window: deque[tuple[float, bool]] = deque(maxlen=ALERT_WINDOW_TURNS)
        self.alert_since: datetime | None = None
        self.alert_logged_at: float | None = None


_state = _State()


def _reset_for_tests() -> None:
    with _lock:
        _state.reset()


def _add_result(channel: str, result: str) -> None:
    day = _now_wall().date().isoformat()
    bucket = _state.days.setdefault(day, Counter())
    bucket[result] += 1
    bucket["total"] += 1
    for old in sorted(_state.days)[:-DAY_KEEP]:
        del _state.days[old]
    _state.totals[result] += 1
    _state.totals["total"] += 1
    _state.channels[channel if channel in CHANNELS else "other"] += 1


def record_end(channel: str | None, event_type: str, data) -> None:
    """One finished turn from its end event (``done`` or ``error``). Never raises."""
    if channel is None:
        return  # the background scorecard is never counted
    try:
        data = data if isinstance(data, dict) else {}
        with _lock:
            if event_type == "error":
                _add_result(channel, "error")
                _state.errors[_code(data.get("code"), "internal_error")] += 1
                return
            if event_type != "done":
                return
            raw = data.get("result")
            reason = data.get("not_found_reason")
            failed = raw == "grounding_replaced" or reason == "grounding"
            # not_found and grounding_replaced both show the safe not-found text
            result = raw if raw in ("answered", "refused") else "not_found"
            _add_result(channel, result)
            if result == "not_found":
                _state.not_found[_code(reason, "unknown")] += 1
            g = data.get("grounding") if isinstance(data.get("grounding"), dict) else {}
            pruned, regenerated = _count(g.get("pruned")), _count(g.get("regenerated"))
            _state.grounding["pruned"] += pruned
            _state.grounding["regenerated"] += regenerated
            _state.grounding["turns_pruned"] += 1 if pruned else 0
            _state.grounding["turns_regenerated"] += 1 if regenerated else 0
            _state.grounding["turns_replaced"] += 1 if failed else 0
            seconds = data.get("seconds")
            if isinstance(seconds, int | float) and not isinstance(seconds, bool) and seconds >= 0:
                _state.seconds.append(float(seconds))
            if result != "refused":
                _state.window.append((time.monotonic(), failed))
        _check_alert()
    except Exception as exc:  # noqa: BLE001 - monitoring never breaks a turn
        logger.warning("chat monitor: record failed (%s)", type(exc).__name__)


def record_cancelled(channel: str | None) -> None:
    """A turn that ended without a ``done`` / ``error`` event (the client left)."""
    if channel is None:
        return
    with _lock:
        _add_result(channel, "cancelled")


def percentile(values, q: float) -> float | None:
    """Nearest-rank percentile (``q`` in 0..100) of ``values``; None when empty."""
    data = sorted(values)
    if not data:
        return None
    rank = max(1, -(-len(data) * q // 100))  # ceil(n * q / 100)
    return round(data[int(min(rank, len(data))) - 1], 2)


def _window_counts(now: float) -> tuple[int, int]:
    """(answer-attempting turns, grounding failures) inside the alert window."""
    recent = [failed for t, failed in _state.window if now - t <= ALERT_WINDOW_S]
    return len(recent), sum(1 for f in recent if f)


def _alert_state(now: float) -> dict:
    turns, failures = _window_counts(now)
    share = round(failures / turns, 3) if turns else None
    alerting = turns >= ALERT_MIN_SAMPLE and share is not None and share >= ALERT_SHARE
    return {
        "alerting": alerting,
        "codes": [ALERT_CODE] if alerting else [],
        "window_turns": turns,
        "grounding_failures": failures,
        "share": share,
        "threshold": ALERT_SHARE,
        "min_sample": ALERT_MIN_SAMPLE,
        "window_max_turns": ALERT_WINDOW_TURNS,
        "window_s": ALERT_WINDOW_S,
    }


def _check_alert() -> None:
    now = time.monotonic()
    with _lock:
        state = _alert_state(now)
        if not state["alerting"]:
            _state.alert_since = None
            return
        if _state.alert_since is None:
            _state.alert_since = _now_wall()
        last = _state.alert_logged_at
        if last is not None and now - last < ALERT_LOG_INTERVAL_S:
            return
        _state.alert_logged_at = now
    logger.warning(
        "chat monitor: alert %s failures=%d window=%d share=%.3f threshold=%.2f",
        ALERT_CODE,
        state["grounding_failures"],
        state["window_turns"],
        state["share"],
        ALERT_SHARE,
    )


def overview() -> dict:
    """The monitoring payload (codes and counts only)."""
    now = time.monotonic()
    with _lock:
        today = _now_wall().date()
        days = {}
        for i in range(DAY_KEEP - 1, -1, -1):
            key = (today - timedelta(days=i)).isoformat()
            bucket = _state.days.get(key, Counter())
            days[key] = {k: bucket.get(k, 0) for k in ("total", *RESULTS)}
        totals = {k: _state.totals.get(k, 0) for k in ("total", *RESULTS)}
        alert = _alert_state(now)
        alert["since"] = (
            _state.alert_since.isoformat() if alert["alerting"] and _state.alert_since else None
        )
        seconds = list(_state.seconds)
        return {
            "source": "memory",
            "since": _state.since.isoformat(),
            "turns_today": days[today.isoformat()]["total"],
            "turns_by_day": days,
            "totals": totals,
            "refusals": totals["refused"],
            "channels": dict(sorted(_state.channels.items())),
            "grounding": {
                k: _state.grounding.get(k, 0)
                for k in (
                    "turns_replaced",
                    "turns_regenerated",
                    "turns_pruned",
                    "regenerated",
                    "pruned",
                )
            },  # fmt: skip
            "not_found_reasons": dict(sorted(_state.not_found.items())),
            "errors": dict(sorted(_state.errors.items())),
            "seconds": {
                "samples": len(seconds),
                "window": SECONDS_WINDOW,
                "p50": percentile(seconds, 50),
                "p95": percentile(seconds, 95),
            },
            "alerting": alert["alerting"],
            "alert": alert,
        }

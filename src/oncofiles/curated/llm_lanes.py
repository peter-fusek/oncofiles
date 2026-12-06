"""Process-wide arbiter of the shared local model (#1021): interactive first.

Every :func:`oncofiles.curated.llm.chat` call holds one slot of the local
model for its whole request. A call declares a lane:

* ``background`` (the default): curated runs, re-OCR / re-read, the holding
  reader, extraction previews, scorecards. Every existing caller.
* ``interactive``: a person waiting in a chat (#1020).

Slot model (infra constraints of #1021, 2026-11-28; Oncofiles owns every
LM Studio slot, so there is no share against other apps):

* ``LLM_SLOTS_TOTAL`` (runtime env, default 4 = LM Studio's ``parallel``)
  is the budget for every lane together; nothing ever holds more.
* Interactive calls are admitted first: a free slot goes to a waiting
  interactive call before any waiting background call.
* While interactive work is *present* (a call in flight, a call waiting, or
  one ended less than ``LLM_INTERACTIVE_HOLD_S`` ago, so the slot stays
  reserved between the turns of one conversation) background is capped at
  ``LLM_BACKGROUND_MAX_WHILE_INTERACTIVE`` (default 3) slots.
* Background never takes a slot an interactive caller is waiting for (one
  free slot per waiting interactive call is reserved).
* An in-flight call is never interrupted: the guarantee is "the next free
  slot is the chat's", so a chat may still wait for one running background
  call to finish (at most ``LOCAL_LLM_TIMEOUT_S``).
* Fairness: a background call that has waited longer than
  ``LLM_BACKGROUND_MAX_WAIT_S`` (default 120 s) no longer yields to waiting
  interactive calls: it takes the next free slot, so a long chat session can
  never starve curation. It still respects the background cap above, which
  is the infra limit "background uses at most 3 of the 4 slots while a chat
  is active". 120 s is about two chat turns of the #1019 spike timings; a
  starved page is delayed at most that long. Background callers are served
  first come, first served among themselves.

Without any interactive call (production today: nothing passes
``lane="interactive"`` yet) background is admitted while fewer than
``LLM_SLOTS_TOTAL`` calls are in flight. Production never runs more than four
concurrent model calls, so this only moves a queue that would otherwise form
inside LM Studio into the process; request bodies are unchanged.

The arbiter uses threading primitives only (``llm.chat`` runs in
``asyncio.to_thread`` workers) and never touches the DB. Telemetry
(:func:`status`) is counts and seconds only and is served on operator
``/readiness``, never ``/health``.

Per-model lanes (#1162): one arbiter per model id. The production model
(``LOCAL_LLM_MODEL``) is the module arbiter above with the env budget. A
model a task is routed to (``llm.model_for``) gets its own arbiter with its
own budget from ``LLM_MODEL_SLOTS`` (runtime env, JSON ``{"alias": slots}``;
an alias not listed gets ``DEFAULT_MODEL_SLOTS`` = 1; invalid JSON logs one
warning and uses the defaults). The budget is enforced per model only, never
summed across models: infra keeps the sum within what LM Studio serves.
Interactive-first, the background cap and fairness apply within each model;
a model with two or more slots keeps one slot free for a chat while one is
present (``background_max_while_interactive`` = slots minus one, at most the
env cap), a one-slot model serves a waiting chat first but is never reserved.
The checkpoint helpers (:func:`interactive_waiting`,
:func:`interactive_active`, :func:`yield_to_interactive`) look at every
model, so a background checkpoint never pauses less than before.
"""

from __future__ import annotations

import contextlib
import functools
import itertools
import json
import logging
import os
import threading
import time
from collections import deque
from collections.abc import Iterable

logger = logging.getLogger(__name__)

INTERACTIVE = "interactive"
BACKGROUND = "background"
LANES = (INTERACTIVE, BACKGROUND)

WAIT_SAMPLES = 200  # last N admissions per lane for the wait p50 / p95
TURN_WINDOW_S = 3600.0  # "interactive turns in the last hour"
CHECKPOINT_MAX_WAIT_S = 30.0  # longest pause of a background checkpoint


def _env_int(name: str, default: int, minimum: int) -> int:
    raw = os.environ.get(name, "")
    try:
        value = int(raw) if raw.strip() else default
    except ValueError:
        logger.warning("llm lanes: %s is not an integer; using %d", name, default)
        value = default
    return max(minimum, value)


def _env_float(name: str, default: float, minimum: float) -> float:
    raw = os.environ.get(name, "")
    try:
        value = float(raw) if raw.strip() else default
    except ValueError:
        logger.warning("llm lanes: %s is not a number; using %s", name, default)
        value = default
    return max(minimum, value)


def _settings() -> dict:
    """The env knobs, read at call time (runtime env, patchable in tests)."""
    total = _env_int("LLM_SLOTS_TOTAL", 4, 1)
    cap = _env_int("LLM_BACKGROUND_MAX_WHILE_INTERACTIVE", 3, 0)
    return {
        "slots_total": total,
        "background_max_while_interactive": min(cap, total),
        "background_max_wait_s": _env_float("LLM_BACKGROUND_MAX_WAIT_S", 120.0, 0.0),
        "interactive_hold_s": _env_float("LLM_INTERACTIVE_HOLD_S", 120.0, 0.0),
    }


DEFAULT_MODEL_SLOTS = 1  # a routed model's budget unless LLM_MODEL_SLOTS names it
MODEL_SLOTS_ENV = "LLM_MODEL_SLOTS"
_slots_cache: dict[str, dict[str, int]] = {}  # raw env value -> parsed map
_slots_warned: set[str] = set()


def _warn_slots_once(key: str, message: str, *args) -> None:
    if key not in _slots_warned:
        _slots_warned.add(key)
        logger.warning(message, *args)


def model_slots() -> dict[str, int]:
    """``LLM_MODEL_SLOTS`` parsed: ``{alias: slots}`` (runtime env, read at
    call time). Invalid JSON or a non-object logs one warning and gives ``{}``
    (every routed model then gets ``DEFAULT_MODEL_SLOTS``); an entry whose
    value is not a whole number of at least one is skipped with one warning.
    Logs name the env and an alias only, never anything else."""
    raw = os.environ.get(MODEL_SLOTS_ENV, "")
    cached = _slots_cache.get(raw)
    if cached is not None:
        return dict(cached)
    parsed: dict[str, int] = {}
    if raw.strip():
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            _warn_slots_once(
                raw, "llm lanes: %s is not a JSON object; every routed model gets %d slot(s)",
                MODEL_SLOTS_ENV, DEFAULT_MODEL_SLOTS,
            )  # fmt: skip
            data = {}
        for alias, value in data.items():
            if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
                parsed[str(alias)] = value
            else:
                _warn_slots_once(
                    f"{raw}\0{alias}", "llm lanes: %s entry %r is not a whole number >= 1; "
                    "using %d", MODEL_SLOTS_ENV, str(alias)[:64], DEFAULT_MODEL_SLOTS,
                )  # fmt: skip
    if len(_slots_cache) > 16:  # the env rarely changes; never grow without bound
        _slots_cache.clear()
    _slots_cache[raw] = parsed
    return dict(parsed)


def model_settings(model: str) -> dict:
    """The knobs of one routed (non-production) model's arbiter (#1162):
    ``slots_total`` from ``LLM_MODEL_SLOTS`` (default ``DEFAULT_MODEL_SLOTS``);
    with two or more slots one stays free for a chat while one is present
    (at most the ``LLM_BACKGROUND_MAX_WHILE_INTERACTIVE`` cap); the wait and
    hold knobs are the production ones."""
    total = model_slots().get(model, DEFAULT_MODEL_SLOTS)
    cap = _env_int("LLM_BACKGROUND_MAX_WHILE_INTERACTIVE", 3, 0)
    bg_cap = min(cap, total - 1 if total > 1 else total)
    if total == 1:
        # A one-slot model never caps background at 0: it runs whenever no
        # chat is waiting (a waiting chat still goes first).
        bg_cap = max(1, bg_cap)
    return {
        "slots_total": total,
        "background_max_while_interactive": bg_cap,
        "background_max_wait_s": _env_float("LLM_BACKGROUND_MAX_WAIT_S", 120.0, 0.0),
        "interactive_hold_s": _env_float("LLM_INTERACTIVE_HOLD_S", 120.0, 0.0),
    }


class LaneBusyError(TimeoutError):
    """No slot within the caller's ``timeout`` (nothing was sent)."""


class Arbiter:
    """Slot accounting for one process. Thread-safe; no I/O."""

    def __init__(self, settings=_settings, clock=time.monotonic) -> None:
        self._settings = settings
        self._clock = clock
        self._cond = threading.Condition(threading.Lock())
        self._active = {INTERACTIVE: 0, BACKGROUND: 0}
        self._waiting_interactive = 0
        self._bg_queue: deque[tuple[int, float, int]] = deque()  # (ticket, since, slots)
        self._tickets = itertools.count()
        self._last_interactive_end: float | None = None
        self._waits = {lane: deque(maxlen=WAIT_SAMPLES) for lane in LANES}
        self._turns: deque[float] = deque()
        self._fairness_grants = 0
        self._admitted = {INTERACTIVE: 0, BACKGROUND: 0}

    # -- state, caller holds the lock -------------------------------------
    def _in_flight(self) -> int:
        return self._active[INTERACTIVE] + self._active[BACKGROUND]

    def _interactive_present(self, s: dict, now: float) -> bool:
        if self._active[INTERACTIVE] or self._waiting_interactive:
            return True
        last = self._last_interactive_end
        return last is not None and now - last < s["interactive_hold_s"]

    def _starved_reserve(self, s: dict, now: float) -> int:
        """Slots an interactive caller must leave to a starved background head
        (fairness), so the two never race for the same freed slot."""
        if not self._bg_queue:
            return 0
        _ticket, since, slots = self._bg_queue[0]
        if now - since < s["background_max_wait_s"]:
            return 0
        if self._active[BACKGROUND] + slots > s["background_max_while_interactive"]:
            return 0  # the cap holds it back anyway
        return slots

    def _bg_admissible(self, ticket: int, since: float, slots: int, s: dict, now: float) -> bool:
        if not self._bg_queue or self._bg_queue[0][0] != ticket:
            return False  # first come, first served among background callers
        free = s["slots_total"] - self._in_flight()
        starved = now - since >= s["background_max_wait_s"]
        if not starved:
            free -= self._waiting_interactive  # reserved for waiting chats
        if free < slots:
            return False
        if self._interactive_present(s, now):
            return self._active[BACKGROUND] + slots <= s["background_max_while_interactive"]
        return True

    # -- public -------------------------------------------------------------
    def acquire(self, lane: str = BACKGROUND, *, slots: int = 1, timeout: float | None = None):
        """Block until ``slots`` slots are granted; returns a release handle.

        ``slots`` > 1 is for a child process that makes that many calls at
        once (the re-OCR child). ``timeout`` (seconds) raises
        :class:`LaneBusyError` when nothing was granted in time."""
        if lane not in LANES:
            raise ValueError(f"unknown local-model lane: {lane!r}")
        slots = max(1, int(slots))
        t0 = self._clock()
        deadline = None if timeout is None else t0 + timeout
        with self._cond:
            s = self._settings()
            slots = min(slots, s["slots_total"])
            fairness = False
            if lane == INTERACTIVE:
                self._waiting_interactive += 1
                try:
                    while s["slots_total"] - self._in_flight() < slots + self._starved_reserve(
                        s, self._clock()
                    ):
                        self._wait(deadline)
                        s = self._settings()
                finally:
                    self._waiting_interactive -= 1
                    self._cond.notify_all()  # a slot reserved for it may be free again
                self._turns.append(self._clock())
            else:
                ticket = next(self._tickets)
                entry = (ticket, t0, slots)
                self._bg_queue.append(entry)
                try:
                    while not self._bg_admissible(ticket, t0, slots, s, self._clock()):
                        self._wait(deadline, t0 + s["background_max_wait_s"])
                        s = self._settings()
                    now = self._clock()
                    fairness = (
                        self._waiting_interactive > 0 and now - t0 >= s["background_max_wait_s"]
                    )
                finally:
                    self._bg_queue.remove(entry)
                    self._cond.notify_all()  # the next background caller is head now
            self._active[lane] += slots
            self._admitted[lane] += 1
            if fairness:
                self._fairness_grants += 1
            self._waits[lane].append(self._clock() - t0)
        return _Lease(self, lane, slots)

    def _wait(self, deadline: float | None, wake_at: float | None = None) -> None:
        now = self._clock()
        if deadline is not None and now >= deadline:
            raise LaneBusyError("local model busy: no slot within the timeout")
        ends = [t for t in (deadline, wake_at) if t is not None and t > now]
        # A bounded wait also re-checks the hold window and the fairness clock.
        self._cond.wait(timeout=min([*(t - now for t in ends), 1.0]))

    def _release(self, lane: str, slots: int) -> None:
        with self._cond:
            self._active[lane] = max(0, self._active[lane] - slots)
            if lane == INTERACTIVE:
                self._last_interactive_end = self._clock()
            self._cond.notify_all()

    @contextlib.contextmanager
    def slot(self, lane: str = BACKGROUND, *, slots: int = 1, timeout: float | None = None):
        lease = self.acquire(lane, slots=slots, timeout=timeout)
        try:
            yield
        finally:
            lease.release()

    def interactive_waiting(self) -> bool:
        with self._cond:
            return self._waiting_interactive > 0

    def interactive_active(self) -> bool:
        """An interactive call is in flight, waiting, or ended within the hold."""
        with self._cond:
            return self._interactive_present(self._settings(), self._clock())

    def yield_to_interactive(self, max_wait_s: float = CHECKPOINT_MAX_WAIT_S) -> float:
        """Background checkpoint: pause (at most ``max_wait_s``) while an
        interactive call waits for a slot. Never interrupts anything; returns
        the seconds waited (0.0 at once when no chat waits)."""
        t0 = self._clock()
        end = t0 + max(0.0, max_wait_s)
        with self._cond:
            while self._waiting_interactive > 0:
                now = self._clock()
                if now >= end:
                    break
                self._cond.wait(timeout=min(end - now, 1.0))
        return self._clock() - t0

    def status(self) -> dict:
        """Counts and seconds only (operator ``/readiness``)."""
        with self._cond:
            s = self._settings()
            now = self._clock()
            while self._turns and now - self._turns[0] > TURN_WINDOW_S:
                self._turns.popleft()
            return {
                **s,
                "active": dict(self._active),
                "waiting": {
                    INTERACTIVE: self._waiting_interactive,
                    BACKGROUND: len(self._bg_queue),
                },
                "interactive_present": self._interactive_present(s, now),
                "admitted": dict(self._admitted),
                "fairness_grants": self._fairness_grants,
                "interactive_turns_last_hour": len(self._turns),
                "wait_s": {lane: _percentiles(self._waits[lane]) for lane in LANES},
            }


class _Lease:
    __slots__ = ("_arbiter", "_lane", "_slots", "_done")

    def __init__(self, arbiter: Arbiter, lane: str, slots: int) -> None:
        self._arbiter, self._lane, self._slots, self._done = arbiter, lane, slots, False

    def release(self) -> None:
        if not self._done:
            self._done = True
            self._arbiter._release(self._lane, self._slots)


def _percentiles(samples) -> dict:
    values = sorted(samples)
    if not values:
        return {"n": 0, "p50": None, "p95": None}

    def pick(q: float) -> float:
        return round(values[min(len(values) - 1, int(q * len(values)))], 3)

    return {"n": len(values), "p50": pick(0.50), "p95": pick(0.95)}


_ARBITER = Arbiter()  # the production model (LOCAL_LLM_MODEL)
# #1162: one arbiter per routed (non-production) model id, made on first use.
# Only ``llm.chat`` asks for one, and only for a model a task is routed to, so
# the registry holds at most one entry per routing env.
_MODEL_ARBITERS: dict[str, Arbiter] = {}
_FALLBACKS: dict[str, int] = {}  # routed model -> calls retried on the production model
_COOLDOWNS: dict[str, int] = {}  # routed model -> calls sent to production in a cooldown
_REGISTRY_LOCK = threading.Lock()
_POLL_S = 0.02  # checkpoint poll across several arbiters


def arbiter(model: str | None = None) -> Arbiter:
    """The arbiter of ``model``; ``None`` = the production model."""
    if model is None:
        return _ARBITER
    with _REGISTRY_LOCK:
        arb = _MODEL_ARBITERS.get(model)
        if arb is None:
            arb = _MODEL_ARBITERS[model] = Arbiter(
                settings=functools.partial(model_settings, model)
            )
        return arb


def _arbiters() -> list[Arbiter]:
    with _REGISTRY_LOCK:
        return [_ARBITER, *_MODEL_ARBITERS.values()]


def slot(
    lane: str = BACKGROUND, *, slots: int = 1, timeout: float | None = None,
    model: str | None = None,
):  # fmt: skip
    """Context manager holding ``slots`` slots of ``model``'s arbiter
    (``None`` = the production model, as before #1162)."""
    return arbiter(model).slot(lane, slots=slots, timeout=timeout)


@contextlib.contextmanager
def slots_on(models: Iterable[str | None], lane: str = BACKGROUND, *, slots: int = 1):
    """Hold ``slots`` slots on EACH of ``models`` (``None`` = production) for
    the body, e.g. for a child process that calls several models (#1162).
    Taken in one fixed order (production first, then by name), so two holders
    never wait on each other in a cycle; released in reverse."""
    ordered = sorted(set(models), key=lambda m: (m is not None, m or ""))
    with contextlib.ExitStack() as stack:
        for model in ordered:
            stack.enter_context(slot(lane, slots=slots, model=model))
        yield


def interactive_waiting() -> bool:
    """An interactive call waits for a slot of any model."""
    return any(a.interactive_waiting() for a in _arbiters())


def interactive_active() -> bool:
    """An interactive call is present on any model (in flight, waiting, or
    ended within the hold)."""
    return any(a.interactive_active() for a in _arbiters())


def yield_to_interactive(max_wait_s: float = CHECKPOINT_MAX_WAIT_S) -> float:
    """Background checkpoint (see ``Arbiter.yield_to_interactive``) over every
    model: pause while an interactive call waits for a slot of any of them."""
    arbs = _arbiters()
    if len(arbs) == 1:  # only the production model: exactly the #1021 behaviour
        return arbs[0].yield_to_interactive(max_wait_s)
    t0 = time.monotonic()
    end = t0 + max(0.0, max_wait_s)
    while any(a.interactive_waiting() for a in arbs):
        now = time.monotonic()
        if now >= end:
            break
        time.sleep(min(end - now, _POLL_S))
    return time.monotonic() - t0


def note_routed_fallback(model: str) -> None:
    """Count one call of a routed ``model`` retried on the production model
    (#1162: the routed model answered 404 / "not loaded")."""
    with _REGISTRY_LOCK:
        _FALLBACKS[model] = _FALLBACKS.get(model, 0) + 1


def note_routed_cooldown(model: str) -> None:
    """Count one call that skipped the routed ``model`` because its task is in
    the fallback cooldown (sent straight to the production model)."""
    with _REGISTRY_LOCK:
        _COOLDOWNS[model] = _COOLDOWNS.get(model, 0) + 1


# #1162: the routing telemetry ``llm`` reports here (``note_routing``), so the
# operator ``/readiness`` serves it with the lanes without importing the model
# client. State codes and config ids only.
_ROUTING: dict = {"state": "unconfigured", "routes": {}, "refused": {}}


def note_routing(
    *, state: str | None = None, routes: dict | None = None, refused: dict | None = None
) -> None:
    """Record the routing check's state / validated routes / refused routes."""
    with _REGISTRY_LOCK:
        if state is not None:
            _ROUTING["state"] = state
        if routes is not None:
            _ROUTING["routes"] = dict(routes)
        if refused is not None:
            _ROUTING["refused"] = dict(refused)


def routing() -> dict:
    """``state`` (unconfigured | pending | validated | unavailable), ``routes``
    (task -> alias) and ``refused`` (task -> reason code)."""
    with _REGISTRY_LOCK:
        return {"state": _ROUTING["state"], "routes": dict(_ROUTING["routes"]),
                "refused": dict(_ROUTING["refused"])}  # fmt: skip


def status(model: str | None = None) -> dict:
    """Counts and seconds only (operator ``/readiness``).

    ``model`` given: that model's arbiter (``None`` = production; a model
    without an arbiter yet reads as idle, nothing is created). Without it:
    the production arbiter's keys as before, plus ``models`` with one entry
    per routed model (its arbiter's keys and ``routed_fallbacks``),
    ``routed_fallbacks`` in all and ``routing`` (``routing()``) (#1162)."""
    if model is not None:
        with _REGISTRY_LOCK:
            arb = _MODEL_ARBITERS.get(model)
        if arb is None:
            arb = Arbiter(settings=functools.partial(model_settings, model))
        return arb.status()
    out = _ARBITER.status()
    with _REGISTRY_LOCK:
        arbs = dict(_MODEL_ARBITERS)
        fallbacks = dict(_FALLBACKS)
        cooldowns = dict(_COOLDOWNS)
    models = {}
    for name in sorted({*arbs, *fallbacks, *cooldowns}):
        arb = arbs.get(name) or Arbiter(settings=functools.partial(model_settings, name))
        models[name] = {**arb.status(), "routed_fallbacks": fallbacks.get(name, 0),
                        "routed_cooldowns": cooldowns.get(name, 0)}  # fmt: skip
    out["models"] = models
    out["routed_fallbacks"] = sum(fallbacks.values())
    out["routed_cooldowns"] = sum(cooldowns.values())
    out["routing"] = routing()
    return out

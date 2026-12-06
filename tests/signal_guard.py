"""No test may signal the pytest process itself (#1213).

Production code ends the process gracefully with ``os.kill(os.getpid(),
SIGTERM)`` (the memory check, the ``/health`` hard memory ceiling) and uvicorn
re-raises a captured signal with ``signal.raise_signal`` when a server exits.
Inside the test process that kills the runner: the suite stops with exit code
143 and no summary, and the culprit is invisible.

``install()`` replaces, for the whole process and every thread:

* ``os.kill(pid, sig)`` with ``pid`` = this process or ``0`` (own group);
* ``os.killpg(pgid, sig)`` with ``pgid`` = this process group;
* ``signal.raise_signal(sig)``;
* ``signal.pthread_kill(tid, sig)`` with ``tid`` = a thread of this process;

for the terminating signals in ``GUARDED``. Such a call is recorded (signal,
call, and the innermost frames outside this module) and NOT delivered; any
other call goes to the real function. The autouse fixture in ``conftest.py``
fails the test at teardown when a record was left unconsumed; a test that
checks a signal path takes the ``self_signals`` fixture and asserts on it
(tests that monkeypatch ``os.kill`` themselves keep working unchanged).
"""

from __future__ import annotations

import os
import signal
import threading
import traceback
from dataclasses import dataclass

GUARDED = frozenset(
    s
    for s in (
        getattr(signal, "SIGTERM", None),
        getattr(signal, "SIGINT", None),
        getattr(signal, "SIGHUP", None),
        getattr(signal, "SIGQUIT", None),
        getattr(signal, "SIGKILL", None),
    )
    if s is not None
)


@dataclass(frozen=True)
class SelfSignal:
    call: str
    sig: int
    where: str

    @property
    def name(self) -> str:
        try:
            return signal.Signals(self.sig).name
        except ValueError:
            return str(self.sig)


_lock = threading.Lock()
_records: list[SelfSignal] = []
_originals: dict[str, object] = {}


def _record(call: str, sig: int) -> None:
    frames = [f for f in traceback.extract_stack()[:-2] if f.filename != __file__]
    where = "".join(traceback.format_list(frames[-6:]))
    with _lock:
        _records.append(SelfSignal(call, int(sig), where))


def _guarded(sig) -> bool:
    try:
        return int(sig) in GUARDED
    except (TypeError, ValueError):
        return False


def _kill(pid, sig):
    if _guarded(sig) and pid in (os.getpid(), 0):
        _record("os.kill", sig)
        return None
    return _originals["kill"](pid, sig)


def _killpg(pgid, sig):
    if _guarded(sig) and pgid in (os.getpgrp(), 0):
        _record("os.killpg", sig)
        return None
    return _originals["killpg"](pgid, sig)


def _raise_signal(sig):
    if _guarded(sig):
        _record("signal.raise_signal", sig)
        return None
    return _originals["raise_signal"](sig)


def _pthread_kill(tid, sig):
    if _guarded(sig) and tid in {t.ident for t in threading.enumerate()}:
        _record("signal.pthread_kill", sig)
        return None
    return _originals["pthread_kill"](tid, sig)


_PATCHES = {
    "kill": (os, _kill),
    "killpg": (os, _killpg),
    "raise_signal": (signal, _raise_signal),
    "pthread_kill": (signal, _pthread_kill),
}


def install() -> None:
    """Idempotent: patch the entry points once, keep the real functions."""
    for name, (module, replacement) in _PATCHES.items():
        if not hasattr(module, name):
            continue
        current = getattr(module, name)
        if current is replacement:
            continue
        _originals.setdefault(name, current)
        setattr(module, name, replacement)


def uninstall() -> None:
    for name, (module, _replacement) in _PATCHES.items():
        if name in _originals:
            setattr(module, name, _originals[name])


def take() -> list[SelfSignal]:
    """Return and clear the recorded self-signals."""
    with _lock:
        out = list(_records)
        _records.clear()
    return out


def failure_message(records: list[SelfSignal]) -> str:
    parts = [
        f"{len(records)} signal(s) aimed at the pytest process were blocked "
        "(tests/signal_guard.py, #1213). Pin the condition that sends it "
        "(e.g. monkeypatch get_rss_mb) or assert on the self_signals fixture:"
    ]
    for r in records:
        parts.append(f"- {r.call}({r.name}) from:\n{r.where}")
    return "\n".join(parts)

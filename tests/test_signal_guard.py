"""#1213: a test can never signal the pytest process itself.

The full suite used to die with exit 143 at ~11 % because ``/health``'s hard
memory ceiling saw the real pytest RSS and called ``os.kill(os.getpid(),
SIGTERM)``. These tests pin the guard (``tests/signal_guard.py``) and the
per-test memory levels from ``conftest.py``.
"""

from __future__ import annotations

import json
import os
import signal
import threading

from oncofiles import memory_ceiling
from tests import signal_guard


def test_os_kill_self_is_recorded_not_delivered(self_signals):
    os.kill(os.getpid(), signal.SIGTERM)
    os.kill(0, signal.SIGINT)
    got = self_signals.take()
    assert [(r.call, r.sig) for r in got] == [
        ("os.kill", signal.SIGTERM),
        ("os.kill", signal.SIGINT),
    ]
    assert "test_signal_guard.py" in got[0].where


def test_raise_signal_killpg_and_pthread_kill_are_recorded(self_signals):
    signal.raise_signal(signal.SIGTERM)
    os.killpg(os.getpgrp(), signal.SIGHUP)
    signal.pthread_kill(threading.main_thread().ident, signal.SIGQUIT)
    assert [r.call for r in self_signals.take()] == [
        "signal.raise_signal",
        "os.killpg",
        "signal.pthread_kill",
    ]


def test_a_signal_from_another_thread_is_recorded(self_signals):
    t = threading.Thread(target=os.kill, args=(os.getpid(), signal.SIGTERM))
    t.start()
    t.join()
    assert [r.sig for r in self_signals.take()] == [signal.SIGTERM]


def test_harmless_signals_still_pass_through():
    # signal 0 is an existence check and must keep working
    os.kill(os.getpid(), 0)
    received: list[int] = []
    old = signal.signal(signal.SIGUSR1, lambda s, _f: received.append(s))
    try:
        os.kill(os.getpid(), signal.SIGUSR1)
    finally:
        signal.signal(signal.SIGUSR1, old)
    assert received == [signal.SIGUSR1]
    assert signal_guard.take() == []


def test_failure_message_names_the_call_and_signal():
    os.kill(os.getpid(), signal.SIGTERM)
    records = signal_guard.take()
    msg = signal_guard.failure_message(records)
    assert "os.kill(SIGTERM)" in msg and "#1213" in msg


def test_install_is_idempotent_and_keeps_the_real_functions():
    real = signal_guard._originals["kill"]
    signal_guard.install()
    signal_guard.install()
    assert os.kill is signal_guard._kill
    assert signal_guard._originals["kill"] is real


def test_memory_ceiling_levels_are_far_above_any_test_rss():
    lv = memory_ceiling._levels
    assert lv["ceiling_mb"] >= 10**9 and lv["last_resort_mb"] > lv["ceiling_mb"]


async def test_health_with_huge_real_rss_sends_no_signal(monkeypatch, self_signals):
    """The original failure: /health on a big process RSS without pinning."""
    import oncofiles.server as server

    monkeypatch.setattr(server, "get_rss_mb", lambda: 5000.0)
    from starlette.requests import Request

    request = Request({"type": "http", "method": "GET", "path": "/health", "headers": []})
    body = json.loads((await server.health(request)).body)
    assert body["status"] == "ok"
    assert self_signals.take() == []

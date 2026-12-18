"""TRUSTED_PROXIES host-name entries (macmini#30).

The resolver is always stubbed: no real DNS (tests/network_guard.py blocks it
anyway). Addresses are documentation ranges (RFC 5737 / RFC 3849).
"""

from __future__ import annotations

import ast
import inspect
import logging

import pytest

from oncofiles import chat_dashboard, ratelimit, trusted_proxy_dns
from oncofiles.ratelimit import RateLimitConfig, client_ip, parse_trusted_proxies
from oncofiles.trusted_proxy_dns import Resolver

PROXY_A = "192.0.2.10"
PROXY_B = "192.0.2.20"
PROXY_V6 = "2001:db8::abcd"
CLIENT = "198.51.100.7"
SPOOF = "203.0.113.99"


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class Harness:
    """A resolver whose lookups run only when the test says so."""

    def __init__(self, answers: dict) -> None:
        self.answers = answers  # name -> list[str] | Exception
        self.calls: list[str] = []
        self.queued: list = []
        self.clock = FakeClock()
        self.resolver = Resolver(
            lookup=self._lookup,
            clock=self.clock,
            ttl=lambda: 60.0,
            spawn=self.queued.append,
        )

    def _lookup(self, name: str):
        self.calls.append(name)
        answer = self.answers.get(name, OSError("no such host"))
        if isinstance(answer, Exception):
            raise answer
        return answer

    def run_pending(self) -> None:
        jobs, self.queued[:] = list(self.queued), []
        for job in jobs:
            job()


@pytest.fixture
def dns(monkeypatch):
    h = Harness({"coolify-proxy": [PROXY_A, PROXY_V6]})
    monkeypatch.setattr(trusted_proxy_dns, "resolver", h.resolver)
    return h


def _scope(peer: str, xff: str | None = None) -> dict:
    headers = [(b"x-forwarded-for", xff.encode())] if xff is not None else []
    return {"type": "http", "client": (peer, 40000), "headers": headers}


# ── parsing ─────────────────────────────────────────────────────────────


def test_parse_mixed_entries(dns, caplog):
    caplog.set_level(logging.WARNING)
    nets, names = parse_trusted_proxies(
        "127.0.0.1/32, Coolify-Proxy., 10.0.0.5, bad_name, -lead, 10.0.0, x..y, " + "a" * 64
    )
    assert [str(n) for n in nets] == ["127.0.0.1/32", "10.0.0.5/32"]
    assert names == ("coolify-proxy",)
    ignored = [r.getMessage() for r in caplog.records if "ignoring invalid" in r.getMessage()]
    assert len(ignored) == 5


def test_cidr_entries_parse_exactly_as_before(dns):
    raw = "127.0.0.1/32,::1/128,172.17.0.0/16"
    assert ratelimit.parse_networks(raw) == parse_trusted_proxies(raw)[0]
    assert parse_trusted_proxies(raw)[1] == ()
    assert dns.queued == []  # no name, no lookup


@pytest.mark.parametrize(
    "entry,ok",
    [
        ("coolify-proxy", True),
        ("proxy.internal", True),
        ("a", True),
        ("ab-cd.ef", True),
        ("bad_name", False),
        ("-lead", False),
        ("trail-", False),
        ("10.0.0", False),
        ("x..y", False),
        ("a" * 64, False),
        ("é.example", False),
        ("", False),
    ],
)
def test_hostname_syntax(entry, ok):
    assert trusted_proxy_dns.is_hostname(entry) is ok


# ── trust decisions ──────────────────────────────────────────────────────


def test_hostname_peer_trusted_after_resolution(dns):
    nets, names = parse_trusted_proxies("coolify-proxy")
    dns.run_pending()  # the startup resolution, in the background
    assert client_ip(_scope(PROXY_A, CLIENT), nets, names) == CLIENT
    assert client_ip(_scope(PROXY_V6, CLIENT), nets, names) == CLIENT
    assert dns.calls == ["coolify-proxy"]


def test_request_before_first_resolution_trusts_nobody(dns):
    nets, names = parse_trusted_proxies("coolify-proxy")
    assert client_ip(_scope(PROXY_A, CLIENT), nets, names) == PROXY_A
    assert dns.calls == []  # the lookup never ran on the request path


def test_dns_failure_trusts_nobody_and_warns_once_per_minute(dns, caplog):
    caplog.set_level(logging.WARNING)
    dns.answers["coolify-proxy"] = OSError("SERVFAIL")
    nets, names = parse_trusted_proxies("coolify-proxy")
    dns.run_pending()
    assert client_ip(_scope(PROXY_A, CLIENT), nets, names) == PROXY_A
    dns.clock.t += 61
    client_ip(_scope(PROXY_A, CLIENT), nets, names)
    dns.run_pending()
    dns.clock.t += 30
    dns.resolver._entries["coolify-proxy"].attempted_at = None  # force another try
    client_ip(_scope(PROXY_A, CLIENT), nets, names)
    dns.run_pending()
    warns = [r.getMessage() for r in caplog.records if "trusted_proxy_dns_failed" in r.getMessage()]
    assert len(warns) == 2  # three failures, two minutes
    assert all(PROXY_A not in w and "OSError" in w for w in warns)
    assert dns.resolver.dns_failures == 3


def test_empty_answer_is_a_failure(dns):
    dns.answers["coolify-proxy"] = []
    nets, names = parse_trusted_proxies("coolify-proxy")
    dns.run_pending()
    assert client_ip(_scope(PROXY_A, CLIENT), nets, names) == PROXY_A
    assert dns.resolver.dns_failures == 1


def test_failure_after_success_drops_the_old_set(dns):
    nets, names = parse_trusted_proxies("coolify-proxy")
    dns.run_pending()
    assert client_ip(_scope(PROXY_A, CLIENT), nets, names) == CLIENT
    dns.answers["coolify-proxy"] = OSError("gone")
    dns.clock.t += 61
    client_ip(_scope(PROXY_A, CLIENT), nets, names)  # stale: starts a refresh
    dns.run_pending()
    assert client_ip(_scope(PROXY_A, CLIENT), nets, names) == PROXY_A  # fail closed


def test_refresh_only_after_ttl_and_picks_up_new_address(dns):
    nets, names = parse_trusted_proxies("coolify-proxy")
    dns.run_pending()
    for _ in range(5):
        client_ip(_scope(PROXY_A, CLIENT), nets, names)
    dns.clock.t += 59
    client_ip(_scope(PROXY_A, CLIENT), nets, names)
    assert dns.queued == [] and dns.calls == ["coolify-proxy"]
    # The proxy container is recreated with a new address.
    dns.answers["coolify-proxy"] = [PROXY_B]
    dns.clock.t += 2
    # Still the cached set until the background refresh finishes.
    assert client_ip(_scope(PROXY_A, CLIENT), nets, names) == CLIENT
    assert len(dns.queued) == 1
    client_ip(_scope(PROXY_A, CLIENT), nets, names)
    assert len(dns.queued) == 1  # one refresh in flight per name
    dns.run_pending()
    assert client_ip(_scope(PROXY_B, CLIENT), nets, names) == CLIENT
    assert client_ip(_scope(PROXY_A, CLIENT), nets, names) == PROXY_A
    assert dns.calls == ["coolify-proxy", "coolify-proxy"]


def test_mixed_cidr_and_name(dns):
    dns.answers["coolify-proxy"] = OSError("down")
    nets, names = parse_trusted_proxies("10.0.0.0/8,coolify-proxy")
    dns.run_pending()
    # The CIDR still works while the name fails.
    assert client_ip(_scope("10.1.2.3", CLIENT), nets, names) == CLIENT
    assert client_ip(_scope(PROXY_A, CLIENT), nets, names) == PROXY_A
    # A resolved proxy hop behind a CIDR proxy is skipped too.
    dns.answers["coolify-proxy"] = [PROXY_A]
    dns.resolver._entries["coolify-proxy"].attempted_at = None
    client_ip(_scope("10.1.2.3"), nets, names)
    dns.run_pending()
    assert client_ip(_scope("10.1.2.3", f"{CLIENT}, {PROXY_A}"), nets, names) == CLIENT


def test_xff_spoof_from_untrusted_peer_ignored(dns):
    nets, names = parse_trusted_proxies("coolify-proxy")
    dns.run_pending()
    assert client_ip(_scope(SPOOF, f"{CLIENT}, {PROXY_A}"), nets, names) == SPOOF
    # Right-most untrusted hop wins; a left-most forged entry never does.
    assert client_ip(_scope(PROXY_A, f"{SPOOF}, {CLIENT}"), nets, names) == CLIENT


def test_hot_path_never_calls_the_lookup_or_awaits(dns):
    """client_ip is synchronous and only reads the cache: the stub lookup runs
    only when the test drains the queued background jobs."""
    assert not inspect.iscoroutinefunction(client_ip)
    nets, names = parse_trusted_proxies("coolify-proxy")
    for _ in range(3):
        dns.clock.t += 120
        client_ip(_scope(PROXY_A, CLIENT), nets, names)
    assert dns.calls == []
    src = inspect.getsource(trusted_proxy_dns.Resolver.addresses) + inspect.getsource(
        trusted_proxy_dns.Resolver._maybe_refresh
    )
    tree = ast.parse("class _X:\n" + "\n".join("    " + line for line in src.splitlines()))
    called = {
        n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
    }
    # _refresh is only handed to the spawner (a thread), never called inline.
    assert "_lookup" not in called and "getaddrinfo" not in called


def test_default_spawn_runs_lookup_in_a_thread(monkeypatch):
    import threading

    seen = []
    done = threading.Event()

    def lookup(name):
        seen.append(threading.current_thread().name)
        done.set()
        return [PROXY_A]

    r = Resolver(lookup=lookup)
    r.register(["coolify-proxy"])
    assert done.wait(5)
    assert seen == ["trusted-proxy-dns"]


# ── both call sites share one helper ─────────────────────────────────────


def test_middleware_config_and_chat_use_the_names(dns, monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXIES", "coolify-proxy")
    cfg = RateLimitConfig.from_env()
    assert cfg.trusted_proxies == () and cfg.trusted_proxy_names == ("coolify-proxy",)
    dns.run_pending()
    assert ratelimit.principal_for(_scope(PROXY_A, CLIENT), ratelimit.AUTH, cfg).key == (
        "ip:" + CLIENT
    )
    assert chat_dashboard.client_ip(_scope(PROXY_A, CLIENT)) == CLIENT
    assert chat_dashboard.client_ip(_scope(SPOOF, CLIENT)) == SPOOF
    # A name alone counts as a configured proxy: the per-IP auth bucket stays strict.
    mw = ratelimit.RateLimitMiddleware(app=None, config=cfg)
    assert mw.limits[ratelimit.AUTH] == cfg.classes[ratelimit.AUTH]


def test_chat_client_ip_goes_through_the_shared_reader():
    src = inspect.getsource(chat_dashboard.client_ip)
    assert "trusted_proxies_from_env" in src and "parse_networks" not in src


# ── /readiness telemetry ─────────────────────────────────────────────────


def test_status_counts_only_no_addresses(dns, monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXIES", "10.0.0.0/8,coolify-proxy,other-proxy")
    dns.answers["other-proxy"] = OSError("down")
    st = ratelimit.trusted_proxies_status()
    assert st["state"] == "pending" and st["names"] == 2 and st["networks"] == 1
    assert dns.queued == []  # telemetry starts no lookup
    parse_trusted_proxies("coolify-proxy,other-proxy")
    dns.clock.t += 5
    dns.run_pending()
    dns.clock.t += 3
    st = ratelimit.trusted_proxies_status()
    assert set(ratelimit.XFF_COUNTER_KEYS) <= set(st)
    st = {k: v for k, v in st.items() if k not in ratelimit.XFF_COUNTER_KEYS}
    assert st == {
        "networks": 1,
        "state": "degraded",
        "names": 2,
        "names_resolved": 1,
        "names_pending": 0,
        "names_failed": 1,
        "resolved_addresses": 2,
        "last_refresh_age_s": 3.0,
        "dns_failures": 1,
    }
    flat = repr(st)
    assert PROXY_A not in flat and PROXY_V6 not in flat and "coolify" not in flat


# ── X-Forwarded-For counters and the throttled line ─────────────────────


@pytest.fixture
def xff(monkeypatch):
    monkeypatch.setattr(ratelimit, "_xff_counters", dict.fromkeys(ratelimit.XFF_COUNTER_KEYS, 0))
    monkeypatch.setattr(ratelimit, "_xff_last_log", [None])
    clock = FakeClock()
    monkeypatch.setattr(ratelimit, "_xff_clock", clock)
    return clock


NETS = ratelimit.parse_networks("10.0.0.0/8")


def test_trusted_peer_with_xff_counts_xff_trusted(xff):
    assert client_ip(_scope("10.1.2.3", CLIENT), NETS) == CLIENT
    assert client_ip(_scope("10.1.2.3"), NETS) == "10.1.2.3"
    assert client_ip(_scope("10.1.2.3", "not-an-ip"), NETS) == "10.1.2.3"
    assert ratelimit.xff_counters() == {
        "xff_trusted": 1,
        "xff_ignored_untrusted_peer": 0,
        "no_xff_from_trusted_peer": 1,
        "xff_malformed_from_trusted_peer": 1,
    }


def test_spoofed_xff_from_direct_peer_counts_ignored(xff):
    assert client_ip(_scope(SPOOF, CLIENT), NETS) == SPOOF
    assert client_ip(_scope(SPOOF, CLIENT)) == SPOOF  # no proxy configured at all
    assert client_ip(_scope(SPOOF)) == SPOOF  # no header: not counted
    assert ratelimit.xff_counters()["xff_ignored_untrusted_peer"] == 2
    assert ratelimit.xff_counters()["xff_trusted"] == 0


def test_ignored_line_is_throttled_and_carries_no_address(xff, caplog):
    caplog.set_level(logging.INFO, logger="oncofiles.ratelimit")
    for _ in range(5):
        client_ip(_scope(SPOOF, CLIENT), NETS)
    xff.t += 59
    client_ip(_scope(SPOOF, CLIENT), NETS)
    xff.t += 2
    client_ip(_scope(SPOOF, CLIENT), NETS)
    lines = [
        r.getMessage()
        for r in caplog.records
        if "X-Forwarded-For ignored from untrusted peer" in r.getMessage()
    ]
    assert lines == ["ratelimit: X-Forwarded-For ignored from untrusted peer"] * 2
    assert ratelimit.xff_counters()["xff_ignored_untrusted_peer"] == 7


def test_chat_client_ip_does_not_count_twice(xff, monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXIES", "10.0.0.0/8")
    assert chat_dashboard.client_ip(_scope("10.1.2.3", CLIENT)) == CLIENT
    assert chat_dashboard.client_ip(_scope(SPOOF, CLIENT)) == SPOOF
    assert set(ratelimit.xff_counters().values()) == {0}


def test_readiness_has_trusted_proxies_and_health_does_not():
    from oncofiles import server

    assert 'result["trusted_proxies"] = trusted_proxies_status()' in inspect.getsource(
        server.readiness
    )
    assert "trusted_proxies" not in inspect.getsource(server.health)

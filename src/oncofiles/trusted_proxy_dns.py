"""Hostname entries of ``TRUSTED_PROXIES`` (macmini#30).

Traefik's container address changes whenever the proxy container is
recreated, so a CIDR pinned to it silently stops matching and every client
then shares the proxy's address in the rate limiter. A hostname entry (for
example the proxy's Docker service name) is resolved through the system
resolver (Docker's embedded DNS inside the container) to all its A/AAAA
addresses and re-resolved at most every ``TRUSTED_PROXY_DNS_TTL_S`` seconds
(default 60).

Rules:

* **Never on the request path.** ``addresses()`` only reads the cache. A name
  whose cache is older than the TTL (or never filled) gets one refresh started
  in a daemon thread and the caller goes on with what is cached now. The first
  resolution starts when the name is registered (``register``, called when the
  configuration is parsed at startup). A request that arrives before the first
  successful resolution trusts nobody for that name.
* **Fail closed.** A lookup that fails or returns no usable address leaves an
  EMPTY set for that name until the next successful refresh: the last good set
  is deliberately NOT kept, because a name that no longer resolves may mean the
  proxy is gone and its old address may now belong to another container. CIDR
  and IP entries are unaffected. One WARNING per name and minute with the code
  ``trusted_proxy_dns_failed`` and the exception class, never an address.
* **Strict names.** Only RFC 1123 host names (labels of letters, digits and
  inner hyphens, at most 63 characters each, at most 253 in all, the last
  label not all digits) are accepted; ``parse_entry`` returns ``None`` for
  anything else and the caller ignores it with a warning, as for a bad CIDR.

Telemetry for operator ``/readiness`` (never ``/health``): counts and state
only, never an address (``status()``).

Stdlib only.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import socket
import threading
import time
from collections.abc import Callable, Iterable

logger = logging.getLogger(__name__)

DEFAULT_TTL_S = 60.0
WARN_INTERVAL_S = 60.0
FAILED_CODE = "trusted_proxy_dns_failed"

_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")

Address = ipaddress.IPv4Address | ipaddress.IPv6Address


def is_hostname(entry: str) -> bool:
    """RFC 1123 host name syntax (a trailing dot is allowed)."""
    name = entry[:-1] if entry.endswith(".") else entry
    if not name or len(name) > 253:
        return False
    labels = name.split(".")
    if not all(_LABEL_RE.match(label) for label in labels):
        return False
    # An all-numeric last label is a malformed address ("10.0.0"), not a name.
    return not labels[-1].isdigit()


def parse_entry(entry: str) -> str | None:
    """The normalised (lower-case, no trailing dot) name, or ``None``."""
    if not is_hostname(entry):
        return None
    return entry.rstrip(".").lower()


def ttl_s() -> float:
    raw = os.environ.get("TRUSTED_PROXY_DNS_TTL_S", "").strip()
    if not raw:
        return DEFAULT_TTL_S
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_TTL_S
    return value if value >= 1.0 else DEFAULT_TTL_S


def system_lookup(name: str) -> list[str]:
    """All A/AAAA addresses of ``name`` from the system resolver."""
    infos = socket.getaddrinfo(name, None, proto=socket.IPPROTO_TCP)
    return [info[4][0] for info in infos]


class _Entry:
    __slots__ = ("addresses", "refreshed_at", "attempted_at", "in_flight", "ok")

    def __init__(self) -> None:
        self.addresses: frozenset[Address] = frozenset()
        self.refreshed_at: float | None = None  # last successful resolution
        self.attempted_at: float | None = None  # last attempt (start), success or not
        self.in_flight = False
        self.ok: bool | None = None  # None = no result yet


class Resolver:
    """Cache of hostname -> addresses, refreshed off the request path."""

    def __init__(
        self,
        lookup: Callable[[str], Iterable[str]] = system_lookup,
        clock: Callable[[], float] = time.monotonic,
        ttl: Callable[[], float] = ttl_s,
        spawn: Callable[[Callable[[], None]], None] | None = None,
    ) -> None:
        self._lookup = lookup
        self._clock = clock
        self._ttl = ttl
        self._spawn = spawn or _spawn_thread
        self._lock = threading.Lock()
        self._entries: dict[str, _Entry] = {}
        self._last_warn: dict[str, float] = {}
        self.dns_failures = 0

    # -- request path (never blocks on DNS) --

    def register(self, names: Iterable[str]) -> None:
        """Start the first resolution of every new name (in the background)."""
        for name in names:
            self._maybe_refresh(name)

    def addresses(self, names: Iterable[str]) -> frozenset[Address]:
        """The cached addresses of ``names``; stale names get a background refresh."""
        out: set[Address] = set()
        for name in names:
            entry = self._maybe_refresh(name)
            out.update(entry.addresses)
        return frozenset(out)

    def _maybe_refresh(self, name: str) -> _Entry:
        now = self._clock()
        start = False
        with self._lock:
            entry = self._entries.get(name)
            if entry is None:
                entry = self._entries[name] = _Entry()
            due = entry.attempted_at is None or now - entry.attempted_at >= self._ttl()
            if due and not entry.in_flight:
                entry.in_flight = True
                entry.attempted_at = now
                start = True
        if start:
            self._spawn(lambda: self._refresh(name))
        return entry

    # -- background --

    def _refresh(self, name: str) -> None:
        error = ""
        addrs: set[Address] = set()
        try:
            for raw in self._lookup(name):
                try:
                    # Drop an IPv6 zone index ("fe80::1%eth0") before parsing.
                    addrs.add(ipaddress.ip_address(str(raw).split("%", 1)[0]))
                except ValueError:
                    continue
            if not addrs:
                error = "empty"
        except Exception as exc:  # resolver errors of every kind fail closed
            error = type(exc).__name__
        now = self._clock()
        with self._lock:
            entry = self._entries.setdefault(name, _Entry())
            entry.in_flight = False
            if error:
                entry.addresses = frozenset()  # fail closed, see module docstring
                entry.ok = False
                self.dns_failures += 1
                last = self._last_warn.get(name)
                warn = last is None or now - last >= WARN_INTERVAL_S
                if warn:
                    self._last_warn[name] = now
            else:
                entry.addresses = frozenset(addrs)
                entry.refreshed_at = now
                entry.ok = True
                warn = False
        if error and warn:
            logger.warning(
                "ratelimit: %s name=%s error=%s (trusting nobody for this name)",
                FAILED_CODE,
                name,
                error,
            )

    # -- telemetry --

    def status(self, names: Iterable[str]) -> dict:
        """Counts and state for operator ``/readiness`` (never an address)."""
        names = list(dict.fromkeys(names))
        now = self._clock()
        with self._lock:
            resolved: set[Address] = set()
            ok = pending = failed = 0
            refreshed = []
            for name in names:
                e = self._entries.get(name)
                if e is None or e.ok is None:
                    pending += 1
                    continue
                if e.ok:
                    ok += 1
                    resolved.update(e.addresses)
                else:
                    failed += 1
                if e.refreshed_at is not None:
                    refreshed.append(e.refreshed_at)
            failures = self.dns_failures
        if not names:
            state = "none"
        elif failed:
            state = "degraded"
        elif pending:
            state = "pending"
        else:
            state = "ok"
        return {
            "state": state,
            "names": len(names),
            "names_resolved": ok,
            "names_pending": pending,
            "names_failed": failed,
            "resolved_addresses": len(resolved),
            "last_refresh_age_s": (round(now - max(refreshed), 1) if refreshed else None),
            "dns_failures": failures,
        }


def _spawn_thread(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, name="trusted-proxy-dns", daemon=True).start()


# The process-wide resolver (tests replace it with a stub).
resolver = Resolver()

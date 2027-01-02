"""Application-level rate limiting, concurrency caps and body-size limits (#591).

Pure ASGI middleware, in memory, stdlib only. Registered once in
``server.main()``; everything else lives here so the server module stays
untouched.

Model
-----
Every HTTP request is put into one *route class*:

``mcp``     ``/mcp`` (MCP streamable-http — tool calls, uploads)
``auth``    OAuth / login endpoints (``/authorize``, ``/token``, ``/revoke``,
            ``/oauth/*``, ``/dashboard/verify``) — stricter, IP-keyed
``register`` ``/register`` (an app registers itself, open to anyone): per-IP and
            global buckets and a body cap of their own, so a flood of
            registrations never stops sign-in or a token refresh
``api``     dashboard JSON API (``/api/*``, ``/dashboard/config``) and the operator
            MCP endpoint ``/ops/mcp`` (#887)
``inbound`` the inbound mail webhooks ``/inbound/*`` (#950): their own buckets,
            keyed by the client IP, so a flood of them never drains the
            anonymous ``/api/*`` budget and vice versa
``slink``   the public read-only links ``/s/<token>`` (#1173): own per-IP
            and global buckets; a malformed token (not 43 characters of the
            token alphabet) is passed on without touching the GLOBAL bucket
``qlink``   the quarantine e-mail buttons ``/q/<token>`` and ``/q`` (#950):
            unauthenticated by design, so small per-IP and global buckets of
            their own and a 4 KiB body cap
``ingest``  device push webhooks ``/ingest/*`` (#1305, Apple Health): per-IP
            and global buckets of their own and a body cap of their own
            (``RATE_LIMIT_INGEST_MAX_BODY_BYTES``, default 10 MiB; the route
            checks it again), so a flood of pushes never drains ``/api/*``
``public``  everything else (landing pages, static assets, ``/readiness``,
            ``/api/public-config``)
``exempt``  ``/health`` — never limited, never size-checked (Coolify's
            healthcheck and CI's smoke test poll it)

Each class has a **per-principal** token bucket and two global buckets: the
**trusted** global bucket for callers whose credential is known to be valid,
and a smaller **anonymous** global bucket for everyone else (no credential,
or a credential not yet seen to be valid). An anonymous flood therefore can
never exhaust the bucket authenticated users draw from.

**Every untrusted caller is keyed by its client address**, whatever
credential it sends: a bearer or session the limiter cannot verify shares the
``ip:<address>`` bucket with credential-less callers of that address, so
changing the token never opens a fresh bucket. That per-address bucket is at
most ``anon_address_share`` (default one half, ``RATE_LIMIT_ANON_ADDRESS_SHARE``)
of the class's anonymous global bucket, so one address can never use up the
budget every other untrusted caller draws from; a caller refused by its own
address bucket spends nothing of the shared one. The share applies only when
a trusted proxy is configured (without one every client may share one
address). Trusted callers keep the class's own per-principal limit.

Principals are derived without any DB lookup, so limiting stays O(1) and runs
before any auth or DB work:

* ``static``  — the operator ``MCP_BEARER_TOKEN`` (constant-time compare). Trusted.
* ``session`` — a dashboard session (``Bearer session:…`` or the
  session cookie). Its HMAC is verified with the injected
  ``session_verifier`` (no DB); only a **valid** session is keyed by the hash
  of its email (all of a user's tabs share one bucket) and trusted. An
  invalid or unverifiable session is keyed by the hash of the *whole* token,
  so a forged token carrying a victim's email never touches the victim's
  bucket.
* ``oauth`` — an MCP OAuth access token. The injected ``token_verifier``
  (silent, no DB: the OAuth provider's in-memory token map, restored at
  startup) says whether the token is live; a live one is trusted from its
  first request, also right after a restart or a token refresh, and keyed by
  the hash of the whole token.
* ``patient`` / other bearers — tokens that can only be verified against the
  DB (builder keys) start untrusted and are counted by client
  address; once a ``/mcp`` response for that exact token comes back 2xx
  (``/mcp`` always requires auth), the token is remembered as trusted
  (LRU-bounded set) and gets a bucket of its own, keyed by the hash of the
  whole token. A later 401 for it forgets it again.
* ``ip``      — no credential, or one that is not trusted: the client
  address. Never trusted.

With ``ip_only`` (the anonymous demo cell) no credential is looked at: every
caller is its client address.

The ``auth`` class is always keyed by client IP. ``X-Forwarded-For`` is
honoured **only** when the direct peer is in ``TRUSTED_PROXIES`` (CIDRs,
IPs or RFC 1123 host names such as the proxy's Docker service name,
**empty by default** — infra sets Traefik's address or name). A host name is
resolved in the background and re-resolved at most every
``TRUSTED_PROXY_DNS_TTL_S`` seconds; the request path only reads the cache, and
a name that does not resolve trusts nobody (``trusted_proxy_dns``). Entries are
walked right to left, skipping trusted proxies; if every hop is a trusted
proxy the direct peer is used, never the client-controlled left-most entry.
This is only sound when the app port is reachable solely through Traefik and
Traefik overwrites (does not append to) a client-sent ``X-Forwarded-For``.
With ``TRUSTED_PROXIES`` empty, all clients may share one address, so the
per-IP auth limit is raised to the auth global limit instead of acting as a
hidden second global bucket.

Logging: credentials, emails and tokens are never logged. Session tokens are
checked structurally first and then with a *silent* verifier, so forged
sessions cannot flood the logs. Rejections (429/413) are logged at most once
per minute per (status, class, principal kind) with a suppressed count, and
request paths are stripped of control characters and truncated.

``/mcp`` POSTs additionally take a per-principal **concurrency** slot for the
duration of the request (one stateless tool call = one POST).

Rejections: ``429`` + ``Retry-After`` (JSON body on ``mcp``/``api``/``auth``,
plain text on public pages) and ``413`` for bodies over the class limit —
rejected from ``Content-Length`` before the body is read, or while streaming
a chunked body as soon as the running total crosses the limit.

The dashboard upload (``/api/upload``, #921) keeps the ``api`` buckets but has
its own body limit ``RATE_LIMIT_UPLOAD_MAX_BODY_BYTES`` (default 26 MiB: one
25 MiB file plus the multipart framing); the route checks each file again.
The dashboard chat (``/api/chat``, #1023) likewise has
``RATE_LIMIT_CHAT_MAX_BODY_BYTES`` (default 32 KiB); its turn limits per
principal and per IP live in ``chat_dashboard``.
The ``inbound`` class (#950) is not size-checked here by default
(``RATE_LIMIT_INBOUND_MAX_BODY_BYTES`` = 0): a disabled inbound route must
answer 404, never 413, so each route checks that its adapter is on and only
then caps the body itself (36 MiB raw MIME, 8 MiB Brevo JSON).

Kill switch: ``RATE_LIMIT_ENABLED=false`` turns the middleware into a
pass-through.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from oncofiles import session_cookie

logger = logging.getLogger(__name__)

EXEMPT = "exempt"
MCP = "mcp"
AUTH = "auth"
REGISTER = "register"
API = "api"
PUBLIC = "public"
INBOUND = "inbound"
QLINK = "qlink"
SLINK = "slink"
INGEST = "ingest"
CLASSES = (MCP, AUTH, REGISTER, API, PUBLIC, INBOUND, QLINK, SLINK, INGEST)

_EXEMPT_PATHS = frozenset({"/health"})
_AUTH_PATHS = frozenset(
    {"/authorize", "/authorize/consent", "/token", "/revoke", "/dashboard/verify"}
)
_REGISTER_PATHS = frozenset({"/register"})
_AUTH_PREFIXES = ("/oauth/",)
_API_PATHS = frozenset({"/dashboard/config"})
# Unauthenticated JSON the landing reads (env only, no DB): class public.
_PUBLIC_API_PATHS = frozenset({"/api/public-config"})
_API_PREFIXES = ("/api/", "/ops/")
_INBOUND_PREFIX = "/inbound/"
_INGEST_PREFIX = "/ingest/"
_QLINK_PATH = "/q"
_QLINK_PREFIX = "/q/"
# #1173 public read-only links /s/<token>: a class of their own (a flood of
# them never blocks the quarantine buttons); a malformed token never counts
# against the global bucket (the route answers it without any lookup)
_SLINK_PATH = "/s"
_SLINK_PREFIX = "/s/"
_SLINK_TOKEN = re.compile(r"^/s/[A-Za-z0-9_-]{43}$")


def well_formed_link(path: str) -> bool:
    """``/s/<token>`` with exactly 43 characters of the urlsafe token alphabet."""
    return bool(_SLINK_TOKEN.match(path or ""))


_JSON_CLASSES = frozenset({MCP, API, AUTH, REGISTER, INBOUND, INGEST})
# Paths with their own body limit (bytes); the class buckets still apply.
UPLOAD_PATHS = frozenset({"/api/upload"})
DEFAULT_UPLOAD_MAX_BODY_BYTES = 26 * 1024 * 1024
# The dashboard chat (#1023): a question plus a bounded number of recent turns,
# never a file. A small cap of its own (the route checks it again).
CHAT_PATHS = frozenset({"/api/chat"})
DEFAULT_CHAT_MAX_BODY_BYTES = 32 * 1024
# #1305 the Apple Health export upload (export.zip / export.xml, hundreds of
# MB): its own body limit; the route streams it to an anonymous temp file and
# checks the cap again while reading. The api buckets still apply.
DEVICE_IMPORT_PATHS = frozenset({"/api/apple-health/import"})
DEFAULT_DEVICE_IMPORT_MAX_BODY_BYTES = 512 * 1024 * 1024
DEFAULT_INGEST_MAX_BODY_BYTES = 10 * 1024 * 1024
# #1456 the DTC genetics capture (one JSON of the provider's result pages): its
# own body limit; the route reads it under the same cap again.
GENETICS_IMPORT_PATHS = frozenset({"/api/genetics/import"})
DEFAULT_GENETICS_IMPORT_MAX_BODY_BYTES = 32 * 1024 * 1024
# 0 = the middleware does not size-check /inbound/*: each route answers 404
# while its adapter is off and only then caps the body itself (infra review),
# so a disabled route never answers 413.
DEFAULT_INBOUND_MAX_BODY_BYTES = 0


def classify(path: str) -> str:
    """Map a request path to its route class."""
    if path in _EXEMPT_PATHS:
        return EXEMPT
    if path == "/mcp" or path.startswith("/mcp/"):
        return MCP
    if path in _AUTH_PATHS or path.startswith(_AUTH_PREFIXES):
        return AUTH
    if path in _REGISTER_PATHS:
        return REGISTER
    if path in _PUBLIC_API_PATHS:
        return PUBLIC
    if path in _API_PATHS or path.startswith(_API_PREFIXES):
        return API
    if path.startswith(_INBOUND_PREFIX):
        return INBOUND
    if path.startswith(_INGEST_PREFIX):
        return INGEST
    if path == _QLINK_PATH or path.startswith(_QLINK_PREFIX):
        return QLINK
    if path == _SLINK_PATH or path.startswith(_SLINK_PREFIX):
        return SLINK
    return PUBLIC


# ── Config ───────────────────────────────────────────────────────────────────


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("true", "1", "yes", "on")


def _env_num(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("ratelimit: ignoring non-numeric %s=%r", name, raw)
        return default
    return value if value >= 0 else default


Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def parse_trusted_proxies(
    raw: str, *, register: bool = True, warn: bool = True
) -> tuple[tuple[Network, ...], tuple[str, ...]]:
    """Parse ``TRUSTED_PROXIES``: comma-separated CIDRs / IPs and (macmini#30)
    RFC 1123 host names. Returns ``(networks, names)``; anything else is
    logged and skipped. CIDR/IP entries parse exactly as before. Names are
    registered with ``trusted_proxy_dns.resolver``, which starts their first
    resolution in the background (never on the caller's path)."""
    from oncofiles import trusted_proxy_dns

    nets = []
    names: list[str] = []
    for index, part in enumerate(raw.split(","), start=1):
        part = part.strip()
        if not part:
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
            continue
        except ValueError:
            pass
        name = trusted_proxy_dns.parse_entry(part)
        if name is not None:
            if name not in names:
                names.append(name)
        elif warn:
            # Position and length only: a mis-pasted value could be a secret.
            logger.warning(
                "ratelimit: ignoring invalid TRUSTED_PROXIES entry #%d (%d chars)",
                index,
                len(part),
            )
    if register and names:
        trusted_proxy_dns.resolver.register(names)
    return tuple(nets), tuple(names)


def parse_networks(raw: str) -> tuple[Network, ...]:
    """The CIDR/IP part of a ``TRUSTED_PROXIES`` value (names: see
    ``parse_trusted_proxies``); invalid entries are logged and skipped."""
    return parse_trusted_proxies(raw)[0]


DEFAULT_TRUSTED_PROXIES = ""


def trusted_proxies_from_env() -> tuple[tuple[Network, ...], tuple[str, ...]]:
    """The ONE reader of ``TRUSTED_PROXIES`` for both the middleware and the
    chat's per-IP limits: ``(networks, names)``."""
    return parse_trusted_proxies(os.environ.get("TRUSTED_PROXIES", DEFAULT_TRUSTED_PROXIES))


def trusted_proxies_status() -> dict:
    """Operator ``/readiness.trusted_proxies`` (never ``/health``): counts and
    state only, never an address. Reads the cache; starts no lookup."""
    from oncofiles import trusted_proxy_dns

    nets, names = parse_trusted_proxies(
        os.environ.get("TRUSTED_PROXIES", DEFAULT_TRUSTED_PROXIES), register=False, warn=False
    )
    return {
        "networks": len(nets),
        **trusted_proxy_dns.resolver.status(names),
        **xff_counters(),
    }


@dataclass(frozen=True)
class Limit:
    """Token-bucket parameters: sustained ``per_minute`` with ``burst`` capacity.
    ``per_minute == 0`` disables that bucket."""

    per_minute: float
    burst: float


@dataclass(frozen=True)
class ClassLimits:
    principal: Limit
    global_: Limit  # trusted callers
    anon_global: Limit  # credential-less / not-yet-verified callers
    max_body_bytes: int  # 0 = unlimited


# Defaults — sized for a handful of caregivers on one Mac mini. A Claude.ai
# conversation fires tool calls in short bursts; the dashboard loads ~20 JSON
# endpoints sequentially on open; an OAuth handshake is ~5 auth requests.
# Auth and public traffic is anonymous by nature, so their anonymous global
# equals their global.
DEFAULTS: dict[str, ClassLimits] = {
    MCP: ClassLimits(Limit(120, 60), Limit(600, 200), Limit(60, 30), 10 * 1024 * 1024),
    AUTH: ClassLimits(Limit(30, 20), Limit(120, 60), Limit(120, 60), 64 * 1024),
    # a registration is a small JSON (a name and a few addresses)
    REGISTER: ClassLimits(Limit(10, 10), Limit(60, 30), Limit(60, 30), 16 * 1024),
    API: ClassLimits(Limit(300, 120), Limit(1200, 400), Limit(120, 60), 1024 * 1024),
    PUBLIC: ClassLimits(Limit(300, 150), Limit(1200, 400), Limit(1200, 400), 64 * 1024),
    # One provider posting mail: per-IP and global buckets of their own.
    INBOUND: ClassLimits(
        Limit(60, 30), Limit(120, 60), Limit(120, 60), DEFAULT_INBOUND_MAX_BODY_BYTES
    ),
    # #950 quarantine buttons: a person clicks a few times; per IP and global.
    QLINK: ClassLimits(Limit(10, 6), Limit(60, 30), Limit(60, 30), 4 * 1024),
    # #1173 public read-only links: a doctor opens a page now and then; per IP
    # and global buckets of their own (never the quarantine buttons')
    SLINK: ClassLimits(Limit(20, 10), Limit(120, 60), Limit(120, 60), 4 * 1024),
    # #1305 device pushes: a phone sends a batch every few minutes at most
    INGEST: ClassLimits(
        Limit(20, 10), Limit(120, 60), Limit(120, 60), DEFAULT_INGEST_MAX_BODY_BYTES
    ),
}
DEFAULT_MCP_CONCURRENCY = 4
DEFAULT_ANON_ADDRESS_SHARE = 0.5
# Classes whose path carries a credential (#950 /q/<token>, #1173 /s/<token>):
# their refusals answer 200 with the neutral page (the proxy logs 4xx paths).
CAPABILITY_LINK_CLASSES = frozenset({QLINK, SLINK})


def _neutral_body(
    route_class: str, scope, rate_limited: bool = False
) -> tuple[bytes, list[tuple[bytes, bytes]]]:
    """The route's own neutral page and headers for a refused capability link.

    For ``slink`` a rate-limit refusal gets its own "too many requests, try
    again in a minute" page (#1220: never the "link not valid" page, which a
    flood of random tokens would otherwise show a doctor with a valid link);
    any other refusal (body cap) the route's neutral page."""
    from oncofiles import public_links

    # both pages follow only the browser's Accept-Language, never the token
    lang = public_links.page_lang(_header(scope, b"accept-language") if scope else "")
    if route_class == SLINK:
        page = public_links.busy_page if rate_limited else public_links.gone_page
        body = page(lang).encode()
        headers = public_links.PAGE_HEADERS
    else:
        from oncofiles.server import _quarantine_neutral

        resp = _quarantine_neutral(lang)
        body = bytes(resp.body)
        headers = {k: v for k, v in resp.headers.items() if k.lower() not in ("content-length",)}
    out = [(k.lower().encode("latin-1"), str(v).encode("latin-1")) for k, v in headers.items()]
    out = [h for h in out if h[0] != b"content-type"]
    out.append((b"content-type", b"text/html; charset=utf-8"))
    return body, out


async def _neutral_link_page(
    send, route_class: str, retry_after, scope, rate_limited: bool = False
) -> None:
    body, headers = _neutral_body(route_class, scope, rate_limited)
    if retry_after is not None:
        headers.append((b"retry-after", str(retry_after).encode()))
    headers.append((b"content-length", str(len(body)).encode()))
    await send({"type": "http.response.start", "status": 200, "headers": headers})
    await send({"type": "http.response.body", "body": body})


LOG_INTERVAL_S = 60.0
DEFAULT_MAX_PRINCIPALS = 10_000


@dataclass(frozen=True)
class RateLimitConfig:
    enabled: bool = True
    classes: dict[str, ClassLimits] = field(default_factory=lambda: dict(DEFAULTS))
    mcp_concurrency: int = DEFAULT_MCP_CONCURRENCY  # 0 = unlimited
    trusted_proxies: tuple[Network, ...] = field(
        default_factory=lambda: parse_networks(DEFAULT_TRUSTED_PROXIES)
    )
    # macmini#30: host-name entries, resolved off the request path.
    trusted_proxy_names: tuple[str, ...] = ()
    max_principals: int = DEFAULT_MAX_PRINCIPALS
    static_bearer: str = ""
    # Share of a class's anonymous global bucket one untrusted address may
    # use (0 = no share rule). Only applied behind a trusted proxy.
    anon_address_share: float = DEFAULT_ANON_ADDRESS_SHARE
    # Key every caller by client address only and never trust or learn a
    # credential (the anonymous demo cell).
    ip_only: bool = False
    upload_max_body_bytes: int = DEFAULT_UPLOAD_MAX_BODY_BYTES
    chat_max_body_bytes: int = DEFAULT_CHAT_MAX_BODY_BYTES
    device_import_max_body_bytes: int = DEFAULT_DEVICE_IMPORT_MAX_BODY_BYTES
    genetics_import_max_body_bytes: int = DEFAULT_GENETICS_IMPORT_MAX_BODY_BYTES

    @classmethod
    def from_env(cls, static_bearer: str = "") -> RateLimitConfig:
        """Read env vars. Per class ``X`` of ``CLASSES`` (upper case):
        ``RATE_LIMIT_X_PER_MIN``, ``RATE_LIMIT_X_BURST``,
        ``RATE_LIMIT_X_GLOBAL_PER_MIN``, ``RATE_LIMIT_X_GLOBAL_BURST``,
        ``RATE_LIMIT_X_ANON_PER_MIN``, ``RATE_LIMIT_X_ANON_BURST``,
        ``RATE_LIMIT_X_MAX_BODY_BYTES``. Plus ``RATE_LIMIT_ENABLED``,
        ``RATE_LIMIT_MCP_CONCURRENCY``, ``RATE_LIMIT_MAX_PRINCIPALS``,
        ``RATE_LIMIT_ANON_ADDRESS_SHARE`` (0 to 1; 0 = off) and
        ``TRUSTED_PROXIES`` (CIDRs, IPs and host names; set it to an empty
        string to trust none)."""
        classes = {}
        for name, d in DEFAULTS.items():
            p = f"RATE_LIMIT_{name.upper()}_"
            classes[name] = ClassLimits(
                principal=Limit(
                    _env_num(p + "PER_MIN", d.principal.per_minute),
                    _env_num(p + "BURST", d.principal.burst),
                ),
                global_=Limit(
                    _env_num(p + "GLOBAL_PER_MIN", d.global_.per_minute),
                    _env_num(p + "GLOBAL_BURST", d.global_.burst),
                ),
                anon_global=Limit(
                    _env_num(p + "ANON_PER_MIN", d.anon_global.per_minute),
                    _env_num(p + "ANON_BURST", d.anon_global.burst),
                ),
                max_body_bytes=int(_env_num(p + "MAX_BODY_BYTES", d.max_body_bytes)),
            )
        trusted_nets, trusted_names = trusted_proxies_from_env()
        return cls(
            enabled=_env_bool("RATE_LIMIT_ENABLED", True),
            classes=classes,
            mcp_concurrency=int(_env_num("RATE_LIMIT_MCP_CONCURRENCY", DEFAULT_MCP_CONCURRENCY)),
            trusted_proxies=trusted_nets,
            trusted_proxy_names=trusted_names,
            max_principals=int(_env_num("RATE_LIMIT_MAX_PRINCIPALS", DEFAULT_MAX_PRINCIPALS))
            or DEFAULT_MAX_PRINCIPALS,
            static_bearer=static_bearer,
            anon_address_share=min(
                1.0, _env_num("RATE_LIMIT_ANON_ADDRESS_SHARE", DEFAULT_ANON_ADDRESS_SHARE)
            ),
            upload_max_body_bytes=int(
                _env_num("RATE_LIMIT_UPLOAD_MAX_BODY_BYTES", DEFAULT_UPLOAD_MAX_BODY_BYTES)
            ),
            chat_max_body_bytes=int(
                _env_num("RATE_LIMIT_CHAT_MAX_BODY_BYTES", DEFAULT_CHAT_MAX_BODY_BYTES)
            ),
            device_import_max_body_bytes=int(
                _env_num(
                    "RATE_LIMIT_DEVICE_IMPORT_MAX_BODY_BYTES",
                    DEFAULT_DEVICE_IMPORT_MAX_BODY_BYTES,
                )
            ),
            genetics_import_max_body_bytes=int(
                _env_num(
                    "RATE_LIMIT_GENETICS_IMPORT_MAX_BODY_BYTES",
                    DEFAULT_GENETICS_IMPORT_MAX_BODY_BYTES,
                )
            ),
        )


# ── Token bucket ─────────────────────────────────────────────────────────────


class TokenBucket:
    """Classic token bucket. Single-threaded (asyncio) use only."""

    __slots__ = ("rate", "capacity", "tokens", "updated")

    def __init__(self, limit: Limit, now: float) -> None:
        self.rate = limit.per_minute / 60.0  # tokens per second
        self.capacity = max(limit.burst, 1.0)
        self.tokens = self.capacity
        self.updated = now

    def _refill(self, now: float) -> None:
        if now > self.updated:
            self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
            self.updated = now

    def peek(self, now: float) -> float:
        """Seconds until one token is available (0 if available now)."""
        self._refill(now)
        if self.tokens >= 1.0:
            return 0.0
        if self.rate <= 0:
            return 60.0
        return (1.0 - self.tokens) / self.rate

    def take(self) -> None:
        self.tokens -= 1.0


# ── Principal extraction ────────────────────────────────────────────────────


def safe_for_log(value, limit: int = 120) -> str:
    """Strip control/non-printable characters and truncate (log-injection guard)."""
    text = str(value)
    return "".join(ch if ch.isprintable() else "?" for ch in text[:limit])


def log_path(path) -> str:
    """A request path for a log line: the capability tokens of ``/q/<token>``
    (#950) and ``/s/<token>`` (#1173) and any query string masked FIRST
    (``app_log.mask_request_path``, the access-log rule), then made safe."""
    from oncofiles.app_log import mask_request_path

    return safe_for_log(mask_request_path(str(path or "")))


def _h(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()[:24]


def _header(scope, name: bytes) -> str:
    for k, v in scope.get("headers") or ():
        if k.lower() == name:
            return v.decode("latin-1", "replace")
    return ""


def _in_networks(ip: str, nets: tuple[Network, ...], addrs: frozenset = frozenset()) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return addr in addrs or any(addr in n for n in nets)


# macmini#30 follow-up: how X-Forwarded-For was handled, so infra can verify
# the proxy setup. In memory since process start, counts only (no addresses,
# no header values); on operator /readiness.trusted_proxies.
XFF_COUNTER_KEYS = (
    "xff_trusted",  # trusted peer, X-Forwarded-For used
    "xff_ignored_untrusted_peer",  # an untrusted peer sent X-Forwarded-For
    "no_xff_from_trusted_peer",  # trusted peer without X-Forwarded-For
    "xff_malformed_from_trusted_peer",  # trusted peer, unparsable chain (peer used)
)
XFF_LOG_INTERVAL_S = 60.0
_xff_lock = threading.Lock()
_xff_counters: dict[str, int] = dict.fromkeys(XFF_COUNTER_KEYS, 0)
_xff_last_log: list[float | None] = [None]
_xff_clock = time.monotonic


def xff_counters() -> dict[str, int]:
    with _xff_lock:
        return dict(_xff_counters)


def _xff_note(key: str) -> None:
    log = False
    with _xff_lock:
        _xff_counters[key] += 1
        if key == "xff_ignored_untrusted_peer":
            now = _xff_clock()
            last = _xff_last_log[0]
            if last is None or now - last >= XFF_LOG_INTERVAL_S:
                _xff_last_log[0] = now
                log = True
    if log:
        logger.info("ratelimit: X-Forwarded-For ignored from untrusted peer")


def client_ip(
    scope,
    trusted_proxies: tuple[Network, ...] = (),
    trusted_names: tuple[str, ...] = (),
    *,
    count: bool = True,
) -> str:
    """Client address. ``X-Forwarded-For`` is used only when the direct peer is
    a trusted proxy; then the right-most entry that is not itself a trusted
    proxy wins (left-most entries are client-controlled).

    ``trusted_names`` (macmini#30) count with their CACHED addresses only
    (``trusted_proxy_dns``): this never waits for DNS, and a name without a
    successful resolution trusts nobody."""
    client = scope.get("client")
    peer = client[0] if client else "unknown"
    addrs: frozenset = frozenset()
    if trusted_names:
        from oncofiles import trusted_proxy_dns

        addrs = trusted_proxy_dns.resolver.addresses(trusted_names)
    if (not trusted_proxies and not addrs) or not _in_networks(peer, trusted_proxies, addrs):
        if count and _header(scope, b"x-forwarded-for"):
            _xff_note("xff_ignored_untrusted_peer")
        return peer
    xff = _header(scope, b"x-forwarded-for")
    if not xff:
        if count:
            _xff_note("no_xff_from_trusted_peer")
        return peer
    hops = [h.strip() for h in xff.split(",") if h.strip()]
    for hop in reversed(hops):
        try:
            ipaddress.ip_address(hop)
        except ValueError:
            if count:
                _xff_note("xff_malformed_from_trusted_peer")
            return peer  # malformed chain — don't trust any of it
        if not _in_networks(hop, trusted_proxies, addrs):
            if count:
                _xff_note("xff_trusted")
            return hop
    # Every hop is a trusted proxy: the left-most entry is client-controlled,
    # so fall back to the direct peer.
    if count:
        _xff_note("xff_trusted")
    return peer


@dataclass(frozen=True)
class Principal:
    key: str
    trusted: bool  # credential verified without the DB (static bearer / valid session / live token)
    learnable: bool = False  # token-hash principal that may be learned as valid
    ip: str = ""  # client address: the bucket key while the principal is untrusted


SessionVerifier = Callable[[str], "str | None"]
# True when the bearer is a live access token. Must be silent, free of side
# effects and must not touch the DB (it runs before any auth work).
TokenVerifier = Callable[[str], bool]
# Longer bearers are never hashed for the verifier (issued tokens are short).
MAX_BEARER_TOKEN_LEN = 512


_HEX = frozenset("0123456789abcdef")
MAX_SESSION_TOKEN_LEN = 512


def looks_like_session_token(token: str) -> bool:
    """Cheap structural check of ``email|expiry|tid|sig`` (#510) before any
    HMAC work: bounded length, printable ASCII, 4 parts, numeric expiry,
    32 lowercase-hex signature. Legacy 3-part tokens fail (they were
    invalidated by the #502 key rotation) and are simply treated as unverified."""
    if not token or len(token) > MAX_SESSION_TOKEN_LEN or not token.isascii():
        return False
    if not token.isprintable():
        return False
    parts = token.rsplit("|", 3)
    if len(parts) != 4:
        return False
    email, expiry, tid, sig = parts
    return bool(email) and expiry.isdigit() and bool(tid) and len(sig) == 32 and set(sig) <= _HEX


def _session_principal(token: str, verifier: SessionVerifier | None, ip: str = "") -> Principal:
    email = None
    if verifier is not None and looks_like_session_token(token):
        try:
            email = verifier(token)  # must be silent and side-effect free
        except Exception:
            email = None  # never log: the token is attacker-controlled
    if email:
        return Principal("session:" + _h(email.strip().lower()), trusted=True, ip=ip)
    # Unverified: never the (forgeable) email field. The middleware counts it
    # by client address, like every untrusted caller.
    return Principal("session-unverified:" + _h(token), trusted=False, ip=ip)


def _token_live(token: str, verifier: TokenVerifier | None) -> bool:
    if verifier is None or not token or len(token) > MAX_BEARER_TOKEN_LEN:
        return False
    try:
        return bool(verifier(token))
    except Exception:
        return False  # never log: the token is attacker-controlled


def principal_for(
    scope,
    route_class: str,
    cfg: RateLimitConfig,
    session_verifier: SessionVerifier | None = None,
    token_verifier: TokenVerifier | None = None,
) -> Principal:
    """Return the principal of this request (no DB). An untrusted principal
    is counted under ``"ip:" + principal.ip`` by the middleware
    (``RateLimitMiddleware.bucket_key``), never under a key of its own."""
    ip = client_ip(scope, cfg.trusted_proxies, cfg.trusted_proxy_names)
    if cfg.ip_only or route_class in (AUTH, REGISTER, INBOUND, QLINK, SLINK, INGEST):
        return Principal("ip:" + ip, trusted=False, ip=ip)
    auth = _header(scope, b"authorization").strip()
    if auth[:7].lower() == "bearer ":
        token = auth[7:].strip()
        if token.startswith("session:"):
            return _session_principal(token.removeprefix("session:"), session_verifier, ip)
        if cfg.static_bearer and hmac.compare_digest(
            token.encode("utf-8", "replace"), cfg.static_bearer.encode("utf-8", "replace")
        ):
            return Principal("static", trusted=True, ip=ip)
        if token.startswith("onco_"):
            return Principal("patient:" + _h(token), trusted=False, learnable=True, ip=ip)
        if token:
            return Principal(
                "oauth:" + _h(token),
                trusted=_token_live(token, token_verifier),
                learnable=True,
                ip=ip,
            )
    cookie = _header(scope, b"cookie")
    session = session_cookie.token(session_cookie.parse([cookie])) if cookie else ""
    if session:
        return _session_principal(session, session_verifier, ip)
    return Principal("ip:" + ip, trusted=False, ip=ip)


# ── Middleware ───────────────────────────────────────────────────────────────


class _BodyTooLargeError(Exception):
    pass


class RateLimitMiddleware:
    """ASGI middleware enforcing #591 limits. See module docstring."""

    def __init__(
        self,
        app,
        config: RateLimitConfig | None = None,
        clock=time.monotonic,
        session_verifier: SessionVerifier | None = None,
        token_verifier: TokenVerifier | None = None,
    ) -> None:
        self.app = app
        if config is None:
            from oncofiles import config as _app_config

            config = RateLimitConfig.from_env(static_bearer=_app_config.MCP_BEARER_TOKEN or "")
        self.config = config
        self.clock = clock
        self.session_verifier = session_verifier
        self.token_verifier = token_verifier
        limits = dict(config.classes)
        if not config.trusted_proxies and not config.trusted_proxy_names:
            # No trusted proxy → every client may share one address; a strict
            # per-IP auth bucket would silently be a second global bucket.
            for name in (AUTH, REGISTER):
                a = limits[name]
                raised = Limit(
                    max(a.principal.per_minute, a.global_.per_minute),
                    max(a.principal.burst, a.global_.burst),
                )
                limits[name] = replace(a, principal=raised)
        self.limits = limits
        # Per-address limit of untrusted callers: at most a share of the
        # class's anonymous global bucket, so one address cannot empty it.
        # Not behind "no trusted proxy" (every client may share one address).
        share = config.anon_address_share
        proxied = bool(config.trusted_proxies or config.trusted_proxy_names)
        self._untrusted: dict[str, Limit] = {}
        for name, c in limits.items():
            lim = c.principal
            anon = c.anon_global
            if proxied and share > 0 and lim.per_minute > 0 and anon.per_minute > 0:
                lim = Limit(
                    min(lim.per_minute, anon.per_minute * share),
                    min(lim.burst, max(1.0, anon.burst * share)),
                )
            self._untrusted[name] = lim
        self._global: dict[tuple[str, bool], TokenBucket] = {}
        self._principal: OrderedDict[tuple[str, str], TokenBucket] = OrderedDict()
        self._known_good: OrderedDict[str, None] = OrderedDict()
        self._inflight: dict[str, int] = {}
        self._log_state: dict[tuple, list[float]] = {}  # key -> [last_logged, suppressed]
        if config.enabled:
            logger.info(
                "ratelimit enabled: %s; mcp concurrency=%d; trusted proxies=%s",
                ", ".join(
                    f"{n}={c.principal.per_minute:g}/min(b{c.principal.burst:g}) "
                    f"global={c.global_.per_minute:g}/min anon={c.anon_global.per_minute:g}/min "
                    f"body<={c.max_body_bytes}"
                    for n, c in limits.items()
                ),
                config.mcp_concurrency,
                ",".join([*(str(n) for n in config.trusted_proxies), *config.trusted_proxy_names])
                or "none",
            )
        else:
            logger.warning("ratelimit DISABLED (RATE_LIMIT_ENABLED=false)")

    # -- logging --

    def _log_reject(self, key: tuple, fmt: str, *args) -> None:
        """Log a rejection at most once per LOG_INTERVAL_S per key, reporting
        how many were suppressed in between (no log flooding)."""
        now = self.clock()
        st = self._log_state.get(key)
        if st is not None and now - st[0] < LOG_INTERVAL_S:
            st[1] += 1
            return
        suppressed = int(st[1]) if st is not None else 0
        self._log_state[key] = [now, 0]
        logger.warning(fmt + " (suppressed %d similar)", *args, suppressed)

    # -- buckets --

    def _global_bucket(self, route_class: str, trusted: bool, now: float) -> TokenBucket | None:
        c = self.limits[route_class]
        limit = c.global_ if trusted else c.anon_global
        if limit.per_minute <= 0:
            return None
        k = (route_class, trusted)
        b = self._global.get(k)
        if b is None:
            b = self._global[k] = TokenBucket(limit, now)
        return b

    def _untrusted_limit(self, route_class: str) -> Limit:
        return self._untrusted[route_class]

    def _principal_bucket(
        self, route_class: str, key: str, now: float, trusted: bool = False
    ) -> TokenBucket | None:
        # Trusted keys (static / session: / learned or live token hash) and
        # untrusted keys (ip:) never coincide, so one map holds both.
        limit = self.limits[route_class].principal if trusted else self._untrusted[route_class]
        if limit.per_minute <= 0:
            return None
        k = (route_class, key)
        b = self._principal.get(k)
        if b is None:
            b = self._principal[k] = TokenBucket(limit, now)
            while len(self._principal) > self.config.max_principals:
                self._principal.popitem(last=False)
        else:
            self._principal.move_to_end(k)
        return b

    @staticmethod
    def bucket_key(principal: Principal, trusted: bool) -> str:
        """The key a request is counted under: the principal's own key only
        once it is trusted, else its client address. A caller that changes its
        credential on every request therefore stays in one bucket."""
        if trusted or principal.key.startswith("ip:"):
            return principal.key
        return "ip:" + (principal.ip or "unknown")

    def is_trusted(self, principal: Principal) -> bool:
        if self.config.ip_only:
            return False
        if principal.trusted:
            return True
        if principal.learnable and principal.key in self._known_good:
            self._known_good.move_to_end(principal.key)
            return True
        return False

    def mark_good(self, key: str) -> None:
        self._known_good[key] = None
        self._known_good.move_to_end(key)
        while len(self._known_good) > self.config.max_principals:
            self._known_good.popitem(last=False)

    def check(self, route_class: str, key: str, trusted: bool = False) -> float:
        """Consume one token from the principal bucket and the matching global
        bucket. Returns 0 if allowed, else the Retry-After seconds. Nothing is
        consumed when the request is rejected."""
        now = self.clock()
        buckets = [
            b
            for b in (
                self._principal_bucket(route_class, key, now, trusted),
                self._global_bucket(route_class, trusted, now),
            )
            if b is not None
        ]
        wait = max((b.peek(now) for b in buckets), default=0.0)
        if wait > 0:
            return wait
        for b in buckets:
            b.take()
        return 0.0

    def check_principal_only(self, route_class: str, key: str) -> float:
        """Like :meth:`check`, but only the principal (per-IP) bucket."""
        now = self.clock()
        bucket = self._principal_bucket(route_class, key, now)
        if bucket is None:
            return 0.0
        wait = bucket.peek(now)
        if wait > 0:
            return wait
        bucket.take()
        return 0.0

    # -- responses --

    @staticmethod
    async def _reject(
        send, status: int, message: str, route_class: str, retry_after=None, scope=None
    ):
        if route_class in CAPABILITY_LINK_CLASSES:
            # #1173 / Traefik: the proxy logs the path of every 4xx/5xx, and a
            # capability link carries its token in the path. A refusal of
            # these two classes answers 200 with the route's own neutral page
            # (+ Retry-After when known), never a status the proxy logs. A
            # rate-limit refusal of /s gets its own "try again" page (#1220);
            # 200, not 429, for the same access-log reason.
            await _neutral_link_page(
                send, route_class, retry_after, scope, rate_limited=status == 429
            )
            return
        headers = []
        if scope is not None and scope.get("path") == "/mcp":
            # #1391: /mcp answers its refusals in the MCP error envelope, with
            # the request's correlation id (x-request-id; RequestIdMiddleware
            # set it outside this layer, else a fresh one)
            from oncofiles import mcp_errors

            cid = mcp_errors.current_correlation_id()
            if status == 429:
                body = mcp_errors.http_body(
                    mcp_errors.ErrorCode.RATE_LIMITED,
                    cid,
                    rate_limit={"retry_after": int(retry_after or 1)},
                )
            else:
                body = mcp_errors.http_body(mcp_errors.ErrorCode.REQUEST_TOO_LARGE, cid)
            headers.append((b"content-type", b"application/json"))
            headers.append((mcp_errors.REQUEST_ID_HEADER.encode(), cid.encode()))
        elif route_class in _JSON_CLASSES:
            payload = {"error": message}
            if retry_after is not None:
                payload["retry_after"] = retry_after
            body = json.dumps(payload).encode()
            headers.append((b"content-type", b"application/json"))
        else:
            body = message.encode()
            headers.append((b"content-type", b"text/plain; charset=utf-8"))
        if retry_after is not None:
            headers.append((b"retry-after", str(retry_after).encode()))
        headers.append((b"content-length", str(len(body)).encode()))
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    # -- ASGI --

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not self.config.enabled:
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or "/"
        route_class = classify(path)
        if route_class == EXEMPT or scope.get("method") == "OPTIONS":
            await self.app(scope, receive, send)
            return

        max_body = self.limits[route_class].max_body_bytes
        if path in UPLOAD_PATHS:
            max_body = self.config.upload_max_body_bytes
        elif path in CHAT_PATHS:
            max_body = self.config.chat_max_body_bytes
        elif path in DEVICE_IMPORT_PATHS:
            max_body = self.config.device_import_max_body_bytes
        elif path in GENETICS_IMPORT_PATHS:
            max_body = self.config.genetics_import_max_body_bytes

        # 1. Body size from Content-Length — before reading anything.
        if max_body > 0:
            cl = _header(scope, b"content-length")
            if cl:
                try:
                    declared = int(cl)
                except ValueError:
                    declared = -1
                if declared > max_body:
                    self._log_reject(
                        (413, route_class),
                        "ratelimit: 413 %s %s content-length=%d > %d",
                        route_class,
                        log_path(path),
                        declared,
                        max_body,
                    )
                    await self._reject(
                        send, 413, "request body too large", route_class, scope=scope
                    )
                    return

        # 2. Token buckets.
        principal = principal_for(
            scope, route_class, self.config, self.session_verifier, self.token_verifier
        )
        trusted = self.is_trusted(principal)
        key = self.bucket_key(principal, trusted)
        if route_class == SLINK and not well_formed_link(path):
            # #1173: a malformed link token never spends the GLOBAL bucket
            # (the route answers it without any lookup); the per-IP one still
            wait = self.check_principal_only(route_class, key)
        else:
            wait = self.check(route_class, key, trusted)
        if wait > 0:
            retry_after = max(1, math.ceil(wait))
            kind = key.split(":", 1)[0]
            self._log_reject(
                (429, route_class, kind, trusted),
                "ratelimit: 429 %s %s principal=%s trusted=%s retry_after=%ds",
                route_class,
                log_path(path),
                kind,
                trusted,
                retry_after,
            )
            await self._reject(send, 429, "rate limit exceeded", route_class, retry_after, scope)
            return

        # 3. Concurrency slot for MCP tool calls.
        slot_key = None
        if route_class == MCP and scope.get("method") == "POST" and self.config.mcp_concurrency > 0:
            if self._inflight.get(key, 0) >= self.config.mcp_concurrency:
                kind = key.split(":", 1)[0]
                self._log_reject(
                    ("concurrency", kind),
                    "ratelimit: 429 mcp concurrency cap (%d) principal=%s",
                    self.config.mcp_concurrency,
                    kind,
                )
                await self._reject(send, 429, "too many concurrent requests", route_class, 1, scope)
                return
            self._inflight[key] = self._inflight.get(key, 0) + 1
            slot_key = key

        # 4. Learn token-hash principals from successful /mcp responses
        #    (/mcp requires a valid bearer whenever an Authorization header is
        #    sent, so 2xx proves the token; the #1004 anonymous catalogue only
        #    answers requests WITHOUT one, and the ip principal is never learnt).
        #    Until then the token is counted under its client address; a
        #    learnt token that is answered 401 later is forgotten again.
        out_send = send
        learnable = route_class == MCP and principal.learnable and not self.config.ip_only
        if learnable and not principal.trusted:
            token_key = principal.key

            async def out_send(message):
                if message.get("type") == "http.response.start":
                    status = int(message.get("status", 0))
                    if 200 <= status < 300:
                        if not trusted:
                            self.mark_good(token_key)
                    elif status == 401:
                        self._known_good.pop(token_key, None)
                await send(message)

        try:
            await self._call_with_body_guard(scope, receive, out_send, route_class, max_body)
        finally:
            if slot_key is not None:
                n = self._inflight.get(slot_key, 1) - 1
                if n <= 0:
                    self._inflight.pop(slot_key, None)
                else:
                    self._inflight[slot_key] = n

    async def _call_with_body_guard(self, scope, receive, send, route_class, max_body):
        if max_body <= 0:
            await self.app(scope, receive, send)
            return

        state = {"seen": 0, "exceeded": False, "started": False}

        async def guarded_receive():
            message = await receive()
            if message.get("type") == "http.request":
                state["seen"] += len(message.get("body") or b"")
                if state["seen"] > max_body:
                    state["exceeded"] = True
                    raise _BodyTooLargeError()
            return message

        async def guarded_send(message):
            if state["exceeded"] and not state["started"]:
                return  # swallow the app's own error response; we send 413
            if message.get("type") == "http.response.start":
                state["started"] = True
            await send(message)

        try:
            await self.app(scope, guarded_receive, guarded_send)
        except _BodyTooLargeError:
            pass
        except Exception:
            if not state["exceeded"]:
                raise
        if state["exceeded"] and not state["started"]:
            self._log_reject(
                (413, route_class),
                "ratelimit: 413 %s %s streamed body > %d",
                route_class,
                log_path(scope.get("path")),
                max_body,
            )
            await self._reject(send, 413, "request body too large", route_class, scope=scope)

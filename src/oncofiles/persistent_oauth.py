"""Persistent OAuth provider — write-through cache over InMemoryOAuthProvider.

Stores MCP OAuth clients and tokens in the database so they survive deploys.
Auth codes are ephemeral (5 min) and not persisted.

Token storage: only a SHA-256 digest of each issued access / refresh token is
kept (``token_digest``), in memory and in ``mcp_oauth_tokens``. The token itself is
returned to the client once and afterwards only arrives with requests, where
it is digested before any lookup.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from fastmcp.server.auth.auth import ClientRegistrationOptions, RevocationOptions
from fastmcp.server.auth.providers.in_memory import (
    DEFAULT_ACCESS_TOKEN_EXPIRY_SECONDS,
    InMemoryOAuthProvider,
)
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl

from oncofiles import grant_limits, oauth_cleanup_sql, oauth_client_sql, refresh_reuse
from oncofiles.constants import NO_PATIENT_ACCESS_SENTINEL

if TYPE_CHECKING:
    from oncofiles.database import Database

logger = logging.getLogger(__name__)

_DIGEST_PREFIX = "sha256:"
_DIGEST_LEN = len(_DIGEST_PREFIX) + 64


def token_digest(token: str) -> str:
    """Storage key for an MCP OAuth token: ``"sha256:" + hex digest``.

    Plain SHA-256 is enough because issued tokens are 256-bit random values.
    It is deliberately not keyed by ``MCP_BEARER_TOKEN``: rotating that secret
    must not invalidate every connected client.
    """
    return _DIGEST_PREFIX + hashlib.sha256(token.encode("utf-8")).hexdigest()


def _is_digest(value: str | None) -> bool:
    """True when ``value`` already has the ``token_digest`` shape."""
    if not value or len(value) != _DIGEST_LEN or not value.startswith(_DIGEST_PREFIX):
        return False
    try:
        int(value[len(_DIGEST_PREFIX) :], 16)
    except ValueError:
        return False
    return True


def _new_token() -> str:
    return secrets.token_urlsafe(32)


# Rows converted from the earlier format get at most this much remaining
# refresh lifetime; active clients rotate well within it.
CONVERTED_REFRESH_MAX_TTL_S = 14 * 86400

# Expired MCP OAuth rows are kept this long before the cleanup job removes them
# (the constant and the predicate live in oauth_cleanup_sql, shared with job_dryrun).
EXPIRED_TOKEN_GRACE_S = oauth_cleanup_sql.EXPIRED_TOKEN_GRACE_S


# #1557: a grant's last_used_at is written at most this often (memory + a
# conditional UPDATE), so a busy connector costs one write an hour, not one
# per tool call.
LAST_USED_INTERVAL_S = 3600
# #1618: how long one sign-in of an assistant can be refreshed.
GRANT_MAX_AGE_DAYS = 365
_LAST_USED_CAP = 10_000
_last_used_touch: OrderedDict[str, float] = OrderedDict()


def iso_now(ts: float | None = None) -> str:
    """ISO-8601 UTC instant (``YYYY-MM-DDTHH:MM:SSZ``), the repo's ``*_at`` form."""
    moment = datetime.fromtimestamp(time.time() if ts is None else ts, UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def new_grant_uuid() -> str:
    return str(uuid.uuid4())


def account_revocation_hash(email: str | None) -> str | None:
    """Key of an account-level revocation marker (#1557): the keyed caller
    hash of the CANONICAL address (Gmail variants are one account), or, with
    no audit key configured, a plain SHA-256 of it (the same table already
    holds the address in ``mcp_oauth_tokens.user_email``)."""
    from oncofiles.email_identity import canonical_email
    from oncofiles.secrets_keys import caller_email_hash

    canon = canonical_email(email or "").strip().lower()
    if not canon:
        return None
    keyed = caller_email_hash(canon)
    return keyed or _DIGEST_PREFIX + hashlib.sha256(canon.encode("utf-8")).hexdigest()


_TOMBSTONE_SQL = (
    "SELECT 1 FROM mcp_oauth_revocations WHERE grant_uuid = ? "
    "OR (account_hash = ? AND revoked_at >= ?) LIMIT 1"
)


@dataclass(frozen=True)
class GrantMeta:
    """The stable identity of one MCP OAuth grant (#1557), carried across
    every refresh rotation onto the new token pair."""

    grant_uuid: str
    granted_at: str
    last_used_at: str | None = None
    notice_sent_at: str | None = None


def refresh_token_ttl_seconds() -> int:
    """Refresh-token lifetime (``MCP_REFRESH_TOKEN_TTL_DAYS``, default 60 days)."""
    from oncofiles.config import MCP_REFRESH_TOKEN_TTL_DAYS

    return MCP_REFRESH_TOKEN_TTL_DAYS * 86400


async def delete_expired_oauth_tokens(db: Database, *, now: datetime | None = None) -> int:
    """Delete MCP OAuth token rows that expired more than 30 days ago.

    ``expires_at`` is INTEGER epoch seconds, so it is compared with an
    integer cutoff. Rows without an expiry are kept. The predicate and the
    cutoff are ``oncofiles.oauth_cleanup_sql`` (shared with the ``job_dryrun``
    count). Used by the ``oauth_token_cleanup`` loop; returns the number of
    rows removed.
    """
    cutoff = oauth_cleanup_sql.cutoff(now or datetime.now(UTC))
    async with db.db.execute(
        f"DELETE FROM mcp_oauth_tokens WHERE {oauth_cleanup_sql.EXPIRED_WHERE}",
        (cutoff,),
    ) as cursor:
        deleted = cursor.rowcount
    async with db.db.execute(
        f"DELETE FROM mcp_oauth_rotated_tokens WHERE {oauth_cleanup_sql.ROTATED_WHERE}",
        (oauth_cleanup_sql.rotated_cutoff(now or datetime.now(UTC)),),
    ) as cursor:
        deleted += cursor.rowcount
    await db.db.commit()
    return deleted


# Set during verify_token so middleware can read the resolved patient_id
# without re-resolving from session attributes that may not exist (#290).
_verified_patient_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "verified_patient_id", default=""
)

# Set during verify_token to flag admin callers (static MCP_BEARER_TOKEN OR
# OAuth with an email in DASHBOARD_ADMIN_EMAILS). Used by Phase 3 of the
# v5.15 security sweep (#487) to gate admin-only MCP tools and to permit
# ownership-check bypass on read-by-id tools. Never set by regular patient
# OAuth or an app key.
_verified_caller_is_admin: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "verified_caller_is_admin", default=False
)

# Set during verify_token to surface the OAuth-bound Google email to tools
# that need to check caregiver_email scoping or admin-list membership.
# Empty string when absent (static bearer, patient bearer, legacy OAuth).
_verified_caller_email: contextvars.ContextVar[str] = contextvars.ContextVar(
    "verified_caller_email", default=""
)

# Set during verify_token to record HOW the caller authenticated (#604
# whoami): "static_bearer" (operator MCP_BEARER_TOKEN), "oauth" (MCP OAuth),
# "builder_key" (app key). Empty when no token was verified (stdio,
# direct calls from tests).
_verified_auth_method: contextvars.ContextVar[str] = contextvars.ContextVar(
    "verified_auth_method", default=""
)

# #1173: the patients the OAuth-bound account may only VIEW (accepted
# read-only invitations, never a patient it is a caregiver of), as
# ``((patient_id, member_id), ...)``. Set in verify_token; read by the
# patient middleware and ``_resolve_patient_id``, which grant such a patient
# only to the tools in ``sharing.VIEWER_TOOLS``. Empty for every other caller.
_verified_viewer_grants: contextvars.ContextVar[tuple[tuple[str, int], ...]] = (
    contextvars.ContextVar("verified_viewer_grants", default=())
)


def viewer_grants_for_caller() -> dict[str, int]:
    """``{patient_id: member_id}`` of the current caller's read-only grants."""
    return dict(_verified_viewer_grants.get())


# #1386: the builder key (``ofk_live_``) of the current request, set by
# verify_token; None for every other auth path. Carries the key id, the one
# patient and the scope, never the key.
_verified_builder_key: contextvars.ContextVar[object | None] = contextvars.ContextVar(
    "verified_builder_key", default=None
)


def builder_key_for_caller():
    """The current request's ``builder_keys.BuilderKey``, or None."""
    return _verified_builder_key.get()


# #709: which MCP client the verified token belongs to (a code of
# ``usage.CLIENT_KINDS``), set by verify_token: ``bearer`` for the static token
# and app keys, for an OAuth token derived from the client's
# REGISTERED redirect URIs (``client_kind_for_redirects``), never from its
# free-text client_name. Empty when no token was verified.
_verified_client_kind: contextvars.ContextVar[str] = contextvars.ContextVar(
    "verified_client_kind", default=""
)


def client_kind_for_redirects(redirect_uris) -> str:
    """claude | chatgpt | loopback | other for a registered client's redirect URIs.

    Each URI is loopback, or EXACTLY one of the vendor callbacks of
    ``config.MCP_OAUTH_RESERVED_CLIENT_NAMES`` ("claude" / "chatgpt"), else
    other; a client whose URIs fall into more than one kind (or none) is other.
    """
    from oncofiles import config

    keys = {
        kind: {_exact_redirect_key(u) for u in config.MCP_OAUTH_RESERVED_CLIENT_NAMES.get(kind, ())}
        for kind in ("claude", "chatgpt")
    }
    kinds: set[str] = set()
    for uri in redirect_uris or ():
        if is_loopback_redirect(uri):
            kinds.add("loopback")
            continue
        key = _exact_redirect_key(uri)
        kinds.add(next((k for k, v in keys.items() if key is not None and key in v), "other"))
    return kinds.pop() if len(kinds) == 1 else "other"


def _note_channel(signal: str, redirect_uris) -> None:
    """#1556: count an OAuth funnel event by client kind (never raises)."""
    try:
        from oncofiles import ai_channels

        ai_channels.record_client(signal, redirect_uris)
    except Exception:  # noqa: BLE001 - telemetry never breaks the OAuth flow
        pass


# #1560: the OAuth grant family of the verified token (``grant_uuid``, the
# same across refresh rotation), set by verify_token; '' for every other path.
# The health-facts tools key their idempotency on a keyed hash of it.
_verified_grant_uuid: contextvars.ContextVar[str] = contextvars.ContextVar(
    "verified_grant_uuid", default=""
)


def caller_grant_uuid() -> str:
    """The current call's OAuth grant uuid, or ''."""
    return _verified_grant_uuid.get()


def caller_client_kind(transport: str = "") -> str:
    """The current call's MCP client kind; ``stdio`` without a token on stdio, else ''."""
    kind = _verified_client_kind.get()
    if kind:
        return kind
    return "stdio" if transport == "stdio" else ""


def caller_auth_method(transport: str = "") -> str:
    """The current caller's auth method, with the no-token cases filled in.

    ``verify_token`` sets ``oauth`` / ``patient_bearer`` / ``static_bearer``;
    without a verified token it is ``stdio`` on the stdio transport, else
    ``none``. Shared by ``whoami`` and the audit middleware (#604).
    """
    method = _verified_auth_method.get()
    if method:
        return method
    return "stdio" if transport == "stdio" else "none"


# #478 / #898: binding a signed-in account to an MCP OAuth flow.
#
# The account is bound only after the consent page (server.py,
# POST /authorize/consent) has checked the session, a single-use CSRF nonce
# and the client's redirect host. It then sets ``_consented_binding`` for the
# duration of the internal forward to FastMCP's authorize handler, and
# ``PersistentOAuthProvider.authorize`` — which sees the SAME parsed
# ``AuthorizationParams`` FastMCP uses — records the account against the code
# it just minted, only when (client_id, code_challenge, redirect_uri) match
# the consented tuple. No parser differential: the middleware's own parse
# never keys anything. The exchange pops by code and re-checks the tuple.
_EMAIL_STASH_TTL_S = 600.0  # 10 min — longer than the code TTL (5 min)


@dataclass(frozen=True)
class ConsentedBinding:
    email: str
    client_id: str
    code_challenge: str
    redirect_uri: str  # normalised with normalize_redirect_uri
    # #1219: keyed Google-sub hash of the consenting dashboard session (None
    # when it carried none); persisted as mcp_oauth_tokens.user_sub_hash and
    # required by a read-only viewer grant over MCP.
    sub_hash: str | None = None


_consented_binding: contextvars.ContextVar[ConsentedBinding | None] = contextvars.ContextVar(
    "oncofiles_mcp_consented_binding", default=None
)
# code → (binding, created_at), in insertion = expiry order (one TTL for all),
# so pruning pops from the front and stops at the first live entry (no full
# scan). Hard cap with oldest-first eviction: an evicted binding only makes
# that code's exchange fail (fail closed).
_binding_for_code: OrderedDict[str, tuple[ConsentedBinding, float]] = OrderedDict()
BINDING_CAP = 10_000


def normalize_redirect_uri(uri: object) -> str:
    """One spelling for a redirect URI on both sides (pydantic AnyUrl)."""
    from pydantic import AnyUrl

    return str(AnyUrl(str(uri)))


@contextlib.contextmanager
def consented_binding(
    email: str,
    client_id: str,
    code_challenge: str,
    redirect_uri: str,
    *,
    sub_hash: str | None = None,
):
    """Mark the current request as consented by ``email`` for this exact tuple."""
    token = _consented_binding.set(
        ConsentedBinding(
            email=email,
            client_id=client_id,
            code_challenge=code_challenge,
            redirect_uri=normalize_redirect_uri(redirect_uri),
            sub_hash=sub_hash,
        )
    )
    try:
        yield
    finally:
        _consented_binding.reset(token)


def _record_binding(code: str, binding: ConsentedBinding) -> None:
    _prune_bindings()
    _binding_for_code.pop(code, None)
    _binding_for_code[code] = (binding, time.monotonic())
    while len(_binding_for_code) > BINDING_CAP:
        _binding_for_code.popitem(last=False)


def pop_binding_for_code(code: str) -> ConsentedBinding | None:
    """Consume the binding of an authorization code (None if absent/expired)."""
    _prune_bindings()
    entry = _binding_for_code.pop(code, None)
    if entry is None:
        return None
    binding, created_at = entry
    if time.monotonic() - created_at > _EMAIL_STASH_TTL_S:
        return None
    return binding


def _prune_bindings() -> None:
    """Drop expired bindings from the front; stops at the first live one."""
    now = time.monotonic()
    while _binding_for_code:
        _, (_, created_at) = next(iter(_binding_for_code.items()))
        if now - created_at <= _EMAIL_STASH_TTL_S:
            break
        _binding_for_code.popitem(last=False)


class OAuthStoreUnavailableError(RuntimeError):
    """The MCP OAuth token store could not be read (answered as a 5xx)."""


UNBOUND_REFUSAL_MESSAGE = (
    "Sign in at https://oncofiles.com/dashboard with your Google account first, then connect again."
)


def unbound_tokens_allowed() -> bool:
    """#898 opt-out: may an MCP OAuth token be issued without a bound email?

    Read at call time so tests (and a restart with a changed env) see the
    current value. Default False: fail closed.
    """
    from oncofiles import config

    return bool(config.MCP_OAUTH_ALLOW_UNBOUND)


def is_loopback_redirect(uri: object) -> bool:
    """http(s) to localhost / 127.0.0.1 / ::1, no userinfo (desktop / CLI)."""
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(str(uri))
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    if parts.username is not None or parts.password is not None:
        return False
    return parts.scheme in ("http", "https") and host in _LOOPBACK_HOSTS


def _exact_redirect_key(uri: object) -> str | None:
    """scheme://host[:port]/path for an exact comparison, or None.

    Lower-cases scheme and host, drops a default port, keeps the path as is;
    a query, fragment or userinfo makes the URI unusable for an exact match.
    """
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(str(uri).strip())
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return None
    if not host or parts.username is not None or parts.password is not None:
        return None
    if parts.query or parts.fragment or "#" in str(uri):
        return None
    scheme = parts.scheme.lower()
    if port is not None and not (
        (scheme == "https" and port == 443) or (scheme == "http" and port == 80)
    ):
        host = f"{host}:{port}"
    return f"{scheme}://{host}{parts.path or '/'}"


def redirect_uri_allowed(uri: object) -> bool:
    """#898: may a client with this redirect URI register / be authorized?

    Loopback (any port, any path) for desktop / CLI clients; otherwise only an
    EXACT match with ``config.MCP_OAUTH_REDIRECT_URIS`` or
    ``MCP_OAUTH_EXTRA_REDIRECT_URIS``. The vendor hosts are multi-tenant
    (custom-GPT action callbacks live on chatgpt.com), so no host or prefix
    match and no subdomain wildcard.
    """
    from oncofiles import config

    if is_loopback_redirect(uri):
        return True
    key = _exact_redirect_key(uri)
    if key is None or not key.startswith("https://"):
        return False
    allowed = {
        _exact_redirect_key(u)
        for u in (*config.MCP_OAUTH_REDIRECT_URIS, *config.MCP_OAUTH_EXTRA_REDIRECT_URIS)
    }
    return key in allowed


CLIENT_NAME_MAX_LEN = 64
_CLIENT_NAME_RE = re.compile(r"[A-Za-z0-9 .,:;()&'+_/-]{1,64}")


def client_name_refusal(client_name: object, redirect_uris) -> str:
    """'' when the client_name may be shown, else an error code (#898).

    1. Only printable ASCII from a small set (letters, digits, space and
       basic punctuation), at most ``CLIENT_NAME_MAX_LEN`` characters:
       anything else is ``client_name_invalid``. This shuts out confusables
       (a Cyrillic "С" in "Сlaude"), invisible and bidi characters.
    2. A name containing a reserved first-party word (Claude, Anthropic,
       ChatGPT, OpenAI, Oncofiles, Zdravomat; case-insensitive, look-alike
       digits mapped 0→o 1→l 3→e 4→a 5→s, everything but letters removed) is
       allowed only when every redirect URI of the client is that vendor's
       exact callback, or when every redirect URI is loopback (the code goes
       to the user's own machine, e.g. Claude Code). "Oncofiles" and
       "Zdravomat" are never allowed.
    """
    from oncofiles import config

    if client_name is None or client_name == "":
        return ""
    name = str(client_name)
    if not _CLIENT_NAME_RE.fullmatch(name):
        return "client_name_invalid"
    letters = "".join(c for c in name.lower().translate(_DIGIT_LOOKALIKES) if c.isalpha())
    raw = list(redirect_uris or [])
    uris = [_exact_redirect_key(u) for u in raw]
    all_loopback = bool(raw) and all(is_loopback_redirect(u) for u in raw)
    for word, vendor_uris in config.MCP_OAUTH_RESERVED_CLIENT_NAMES.items():
        if word not in letters:
            continue
        if not vendor_uris:  # e.g. "oncofiles": no client may use it
            return "client_name_reserved"
        if all_loopback:
            continue
        vendor = {_exact_redirect_key(u) for u in vendor_uris}
        if not uris or not all(u is not None and u in vendor for u in uris):
            return "client_name_reserved"
    return ""


_DIGIT_LOOKALIKES = str.maketrans({"0": "o", "1": "l", "3": "e", "4": "a", "5": "s"})


_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def redirect_host_for_log(uri: object) -> str:
    """Only the host of a redirect URI, for logs (never the full URI)."""
    from urllib.parse import urlsplit

    try:
        return (urlsplit(str(uri)).hostname or "?")[:80]
    except ValueError:
        return "?"


def _email_matches_caregiver(email: str, caregiver_email: str | None) -> bool:
    """Case-insensitive check supporting comma-separated caregiver_email lists.

    The single implementation (#651): OAuth resolution, the MCP resolver ACL,
    ``list_patients`` and the dashboard all use it. Lives here, not in
    server.py, to avoid the circular import we broke with constants.py.
    """
    if not email or not email.strip() or not caregiver_email:
        return False
    email_lower = email.strip().lower()
    if any(e.strip().lower() == email_lower for e in caregiver_email.split(",")):
        return True
    # #950 phase 2: Gmail addresses match by their canonical form (dots and a
    # +tag ignored, googlemail.com = gmail.com), because they are one mailbox
    # at Google; a welcome@ trial stores the canonical form. Only when BOTH
    # sides are Gmail: every other address keeps the exact match above.
    from oncofiles.email_identity import canonical_email, is_gmail

    if not is_gmail(email):
        return False
    canon = canonical_email(email)
    return any(is_gmail(e) and canonical_email(e) == canon for e in caregiver_email.split(","))


# #1555: the newest client rows of the window the dedupe compares against.
DEDUPE_SCAN_LIMIT = 1000
# The SDK's RegistrationError takes only RFC 7591 codes; the capacity refusal
# rides in the description and ``register_guard`` answers it as 429 with
# ``error: registration_capacity`` (without the guard it is still a 400).
REGISTRATION_CAPACITY_DESCRIPTION = (
    "registration_capacity: the daily client registration capacity is reached; retry later"
)


class RegistrationCapacityError(RegistrationError):
    """``DCR_REGISTRATION_DAILY_MAX`` is reached (#1555)."""

    def __init__(self) -> None:
        super().__init__("invalid_client_metadata", REGISTRATION_CAPACITY_DESCRIPTION)


_CREDENTIAL_FIELDS = frozenset(
    {"client_id", "client_id_issued_at", "client_secret", "client_secret_expires_at"}
)


def _is_public_client(info: OAuthClientInformationFull) -> bool:
    """#1555 dedupe guard: no client secret and auth method ``none``."""
    return info.token_endpoint_auth_method == "none" and not info.client_secret


def _registration_key(info: OAuthClientInformationFull) -> str:
    """The registered metadata without the minted credentials, redirect URIs
    as a sorted set of normalised URIs: equal keys = an identical registration."""
    data = info.model_dump(mode="json", exclude=set(_CREDENTIAL_FIELDS))
    uris = data.get("redirect_uris") or []
    data["redirect_uris"] = sorted({normalize_redirect_uri(str(u)) for u in uris})
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


class PersistentOAuthProvider(InMemoryOAuthProvider):
    """InMemoryOAuthProvider with write-through DB persistence.

    - On startup: ``restore_from_db()`` loads saved state into memory.
    - On mutation: super() runs first, then state is persisted to DB.
    - Auth codes are NOT persisted (short-lived, single-use).
    - Access / refresh tokens are keyed by ``token_digest`` everywhere the
      provider keeps them: ``access_tokens``, ``refresh_tokens``, both link
      maps and the ``token`` / ``linked_token`` columns. Methods that take or
      return a token translate at the boundary; the ``AccessToken`` /
      ``RefreshToken`` objects handed back to FastMCP carry the caller's own
      token for the duration of the request only.
    """

    def __init__(
        self,
        db: Database | None = None,
        bearer_token: str | None = None,
        base_url: AnyHttpUrl | str | None = None,
        client_registration_options: ClientRegistrationOptions | None = None,
        revocation_options: RevocationOptions | None = None,
        **kwargs,
    ):
        super().__init__(
            base_url=base_url,
            client_registration_options=client_registration_options,
            revocation_options=revocation_options,
            **kwargs,
        )
        self._db = db
        self._bearer_token = bearer_token
        self._exchange_lock = asyncio.Lock()

    def set_db(self, db: Database) -> None:
        """Set the database reference (called during lifespan after DB init)."""
        self._db = db

    # ── Bearer token support (server-to-server) ─────────────────────────

    async def verify_token(self, token: str) -> AccessToken | None:
        # Reset per-request ContextVars (#290, #487)
        _verified_patient_id.set("")
        _verified_caller_is_admin.set(False)
        _verified_caller_email.set("")
        _verified_auth_method.set("")
        _verified_client_kind.set("")
        _verified_viewer_grants.set(())
        _verified_builder_key.set(None)
        _verified_grant_uuid.set("")

        # 0. Builder keys (#1386): anything in the ofk_ family takes this path
        # only; every refusal (bad shape or checksum, test key, unknown,
        # revoked, expired, former caregiver, switch off) is None = one 401.
        from oncofiles import builder_keys

        if builder_keys.looks_like_builder_key(token):
            if not self._db:
                return None
            key = await builder_keys.authenticate(self._db, token)
            if key is None:
                return None
            _verified_patient_id.set(key.patient_id)
            _verified_auth_method.set("builder_key")
            _verified_client_kind.set("bearer")
            _verified_builder_key.set(key)
            return AccessToken(token=token, client_id=f"key:{key.key_id}", scopes=[])

        # 1. Static bearer token (Claude Desktop, dev) — implicit admin scope
        if self._bearer_token and hmac.compare_digest(token.encode(), self._bearer_token.encode()):
            from oncofiles import operator_token_gate

            if operator_token_gate.refused():  # second line behind the gate
                return None
            _verified_caller_is_admin.set(True)
            _verified_auth_method.set("static_bearer")
            _verified_client_kind.set("bearer")
            if self._db:
                # Only safe to default in a single-patient deployment (the
                # caller is necessarily the one patient's owner). In
                # multi-patient deployments the static token is operator-level
                # and MUST pass patient_slug per call, so we return the
                # sentinel to force explicit scoping and close the
                # cross-patient leak class reported by an external user
                # on 2026-04-24 (same class as #476).
                pid = await self._safe_single_patient_pid()
                if pid:
                    _verified_patient_id.set(pid)
            return AccessToken(token=token, client_id="static-bearer", scopes=[])
        # 2. MCP OAuth tokens (in-memory, restored from DB on startup — Claude.ai, ChatGPT)
        result = await self.load_access_token(token)
        if result:
            row: dict | None = None
            if self._db:
                # #1557: one row read gives the bound account and whether the
                # grant was revoked (also by another container).
                row = await self._read_token_row(token_digest(token))
                if row is not None and (row.get("revoked_at") or await self._tombstoned(row)):
                    self.forget_tokens([token_digest(token)])
                    logger.info("MCP OAuth token refused: code=grant_revoked")
                    return None
            _verified_auth_method.set("oauth")
            _verified_grant_uuid.set(str((row or {}).get("grant_uuid") or ""))
            client = self.clients.get(result.client_id)
            _verified_client_kind.set(
                client_kind_for_redirects(getattr(client, "redirect_uris", None))
            )
            # #478: resolve patient via the Google email bound to this token
            # at /authorize time. If no email was captured (unsigned-in user
            # or a legacy token from before migration 064), fall back to the
            # safe single-patient / sentinel path.
            if self._db:
                bound_email = row.get("user_email") if row else None
                await self._touch_last_used(token_digest(token), row)
                if bound_email:
                    _verified_caller_email.set(bound_email)
                    # #487: admin scope for OAuth callers whose Google email
                    # is listed in DASHBOARD_ADMIN_EMAILS. Matches the
                    # dashboard /api/* scoping for consistency.
                    from oncofiles.config import DASHBOARD_ADMIN_EMAILS

                    email_lower = bound_email.lower()
                    admin_emails_lower = {e.lower() for e in DASHBOARD_ADMIN_EMAILS}
                    if email_lower in admin_emails_lower:
                        _verified_caller_is_admin.set(True)
                    # #1173: read-only grants of this account (fail closed: {}
                    # while sharing is off or on any error). #1217: only grants
                    # whose owner allowed the AI connector (for_mcp). #1219:
                    # only with the Google-sub hash bound at consent.
                    from oncofiles import sharing

                    grants = await sharing.viewer_grants(
                        self._db,
                        bound_email,
                        sub_hash=row.get("user_sub_hash") if row else None,
                        for_mcp=True,
                    )
                    _verified_viewer_grants.set(tuple(sorted(grants.items())))
                pid = await self._resolve_oauth_patient(user_email=bound_email)
                if pid:
                    _verified_patient_id.set(pid)
            return result
        # Anything else, a retired ``onco_*`` patient token included, is refused.
        return None

    async def _safe_single_patient_pid(self) -> str:
        """Return the sole active patient's UUID, OR the no-access sentinel.

        Single-patient deployments (dev, small self-hosted) are unambiguous:
        whoever is calling is necessarily the one patient's caregiver, so the
        lone patient is a safe default. Multi-patient deployments require an
        explicit patient identity — anything else leaks across patients.
        """
        try:
            patients = await self._db.list_patients(active_only=True)
        except Exception:
            logger.warning("list_patients failed during auth fallback", exc_info=True)
            return NO_PATIENT_ACCESS_SENTINEL
        if len(patients) == 1:
            return patients[0].patient_id
        return NO_PATIENT_ACCESS_SENTINEL

    async def _resolve_oauth_patient(self, *, user_email: str | None = None) -> str:
        """Resolve patient for an MCP OAuth caller.

        Resolution order (#478 proper fix):
          1. If a Google account email was bound to the token at /authorize
             time AND exactly one active patient has that email in its
             `caregiver_email` list → return that pid. Frictionless UX.
          2. If the bound email matches MULTIPLE active patients → consult
             `patient_selection[email]`. If set and still valid → return it.
             Otherwise → sentinel (caller must call `select_patient` OR
             pass `patient_slug` per call; ambiguous defaults leak).
          3. If the bound email matches ZERO active patients → sentinel.
             (New user who hasn't created a patient yet, or an unauthorized
             Google account.)
          4. If NO email was bound (unsigned-in caller or legacy token)
             → fall back to single-patient safe default, else sentinel.

        An app key names its patient itself and never comes here.
        """
        if not user_email:
            return await self._safe_single_patient_pid()

        try:
            patients = await self._db.list_patients(active_only=True)
        except Exception:
            logger.warning("list_patients failed during OAuth resolve", exc_info=True)
            return NO_PATIENT_ACCESS_SENTINEL

        # #1173: a patient shared read-only is NEVER an implicit default: it
        # resolves only when explicitly selected (select_patient) or passed as
        # patient_slug. It never changes a caregiver's own default.
        viewed = viewer_grants_for_caller()
        matches = [p for p in patients if _email_matches_caregiver(user_email, p.caregiver_email)]
        if len(matches) == 1:
            return matches[0].patient_id
        sel = None
        if len(matches) > 1 or viewed:
            try:
                sel = await self._db.get_patient_selection(user_email)
            except Exception:
                logger.debug("get_patient_selection failed", exc_info=True)
                sel = None
        if len(matches) > 1:
            if sel and (any(p.patient_id == sel for p in matches) or sel in viewed):
                return sel
            logger.info(
                "OAuth caller %s matches %d patients but no stored selection — "
                "returning sentinel so caller must pass patient_slug",
                user_email,
                len(matches),
            )
            return NO_PATIENT_ACCESS_SENTINEL
        if sel and sel in viewed and any(p.patient_id == sel for p in patients):
            return sel  # a viewer-only account that selected a shared patient
        # No caregiver match — email has no patient access
        logger.info(
            "OAuth caller %s has no caregiver match in active patients — sentinel",
            user_email,
        )
        return NO_PATIENT_ACCESS_SENTINEL

    # ── Restore from DB on startup ──────────────────────────────────────

    async def restore_from_db(self) -> dict:
        """Load persisted clients and tokens into memory. Returns stats.

        Rows written before digest storage are rewritten to ``token_digest``
        form first (``_convert_legacy_token_rows``), so already connected
        clients keep working.
        """
        if not self._db:
            return {"clients": 0, "access_tokens": 0, "refresh_tokens": 0}

        clients_loaded = 0
        access_loaded = 0
        refresh_loaded = 0

        # Restore clients
        async with self._db.db.execute(
            "SELECT client_id, client_info_json FROM mcp_oauth_clients"
        ) as cursor:
            for row in await cursor.fetchall():
                try:
                    client_id = row["client_id"]
                    info = OAuthClientInformationFull.model_validate_json(row["client_info_json"])
                    self.clients[client_id] = info
                    clients_loaded += 1
                except Exception:
                    logger.warning(
                        "Failed to restore MCP client %s", row["client_id"], exc_info=True
                    )

        converted = await self._convert_legacy_token_rows()

        # Restore tokens + build association maps (all keyed by digest)
        access_links: dict[str, str] = {}  # access digest -> refresh digest
        refresh_links: dict[str, str] = {}  # refresh digest -> access digest

        async with self._db.db.execute(
            "SELECT token, token_type, client_id, scopes_json, expires_at, linked_token "
            "FROM mcp_oauth_tokens WHERE revoked_at IS NULL"
        ) as cursor:
            for row in await cursor.fetchall():
                token_type = row["token_type"]
                try:
                    # Normally already digests; a row the conversion could
                    # not rewrite is still keyed by digest in memory.
                    key = _as_digest(row["token"])
                    linked = _as_digest(row["linked_token"]) if row["linked_token"] else None
                    client_id = row["client_id"]
                    scopes = json.loads(row["scopes_json"])
                    expires_at = row["expires_at"]

                    if token_type == "access":
                        self.access_tokens[key] = AccessToken(
                            token=key,
                            client_id=client_id,
                            scopes=scopes,
                            expires_at=expires_at,
                        )
                        if linked:
                            access_links[key] = linked
                        access_loaded += 1
                    elif token_type == "refresh":
                        self.refresh_tokens[key] = RefreshToken(
                            token=key,
                            client_id=client_id,
                            scopes=scopes,
                            expires_at=expires_at,
                        )
                        if linked:
                            refresh_links[key] = linked
                        refresh_loaded += 1
                except Exception as exc:
                    logger.warning(
                        "Failed to restore an MCP OAuth %s token row (%s)",
                        token_type,
                        type(exc).__name__,
                    )

        # Rebuild association maps
        for access_key, refresh_key in access_links.items():
            self._access_to_refresh_map[access_key] = refresh_key
        for refresh_key, access_key in refresh_links.items():
            self._refresh_to_access_map[refresh_key] = access_key

        stats = {
            "clients": clients_loaded,
            "access_tokens": access_loaded,
            "refresh_tokens": refresh_loaded,
            "converted_rows": converted,
        }
        self._last_restore_stats = stats
        if clients_loaded or access_loaded or refresh_loaded:
            logger.info("Restored MCP OAuth state: %s", stats)
        return stats

    async def _convert_legacy_token_rows(self) -> int:
        """Rewrite ``token`` / ``linked_token`` values not yet in digest form.

        One transaction; every UPDATE must touch exactly one row, otherwise
        the whole conversion is rolled back (the rows are still loaded under
        their digest in memory and the conversion is retried next start).
        Idempotent: rows already in digest form are left alone. A converted
        refresh row gets ``expires_at = min(existing, now + 14 days)``, so a
        client that is still active rotates into a new pair with the regular
        lifetime. ``secure_delete`` is on for the UPDATEs and the WAL is
        checkpointed afterwards. Logs counts only.
        """
        async with self._db.db.execute(
            "SELECT token, token_type, expires_at, linked_token FROM mcp_oauth_tokens"
        ) as cursor:
            rows = await cursor.fetchall()

        refresh_cap = int(time.time()) + CONVERTED_REFRESH_MAX_TTL_S
        updates: list[tuple[str, str | None, int | None, str]] = []
        for row in rows:
            stored, linked = row["token"], row["linked_token"]
            expires_at = row["expires_at"]
            new_key = _as_digest(stored)
            new_linked = _as_digest(linked) if linked else linked
            if new_key == stored and new_linked == linked:
                continue
            if row["token_type"] == "refresh":
                expires_at = refresh_cap if expires_at is None else min(expires_at, refresh_cap)
            updates.append((new_key, new_linked, expires_at, stored))
        if not updates:
            return 0

        db = self._db.db
        try:
            # Overwrite freed page content on this connection (stays on for
            # later token row deletes too).
            async with db.execute("PRAGMA secure_delete = ON"):
                pass
            for new_key, new_linked, expires_at, stored in updates:
                async with db.execute(
                    "UPDATE mcp_oauth_tokens SET token = ?, linked_token = ?, expires_at = ? "
                    "WHERE token = ?",
                    (new_key, new_linked, expires_at, stored),
                ) as cursor:
                    if cursor.rowcount != 1:
                        raise RuntimeError(f"expected 1 row, updated {cursor.rowcount}")
            await db.commit()
        except Exception as exc:
            await db.rollback()
            logger.warning(
                "MCP OAuth token row conversion rolled back (%d rows, %s)",
                len(updates),
                type(exc).__name__,
            )
            return 0
        try:
            # Fold the WAL into the main file so earlier page versions are
            # not left behind (a no-op for databases without a WAL).
            async with db.execute("PRAGMA wal_checkpoint(TRUNCATE)"):
                pass
        except Exception as exc:
            logger.warning(
                "WAL checkpoint after token row conversion failed (%s)", type(exc).__name__
            )
        logger.info("MCP OAuth token rows converted to digest form: %d", len(updates))
        return len(updates)

    # ── Token lookup (raw token in, digest-keyed state) ─────────────────

    @staticmethod
    def _key_for(obj: AccessToken | RefreshToken, store: dict) -> str:
        """Storage key for a token object.

        Objects handed out by ``load_*`` carry the caller's token, which is
        digested. The provider's own stored objects (``token`` already the
        digest, same instance as in ``store``) map to themselves. A
        digest-shaped string supplied by a caller is digested again and
        therefore never matches: a digest is not a credential.
        """
        if store.get(obj.token) is obj:
            return obj.token
        return token_digest(obj.token)

    def _drop_access_only(self, access_key: str) -> None:
        """Forget one access token and its map links; its refresh token stays."""
        self.access_tokens.pop(access_key, None)
        refresh_key = self._access_to_refresh_map.pop(access_key, None)
        if refresh_key and self._refresh_to_access_map.get(refresh_key) == access_key:
            self._refresh_to_access_map.pop(refresh_key, None)

    def knows_access_token(self, token: str) -> bool:
        """True when ``token`` is an unexpired access token held in memory.

        For the rate limiter, before any auth work: no DB call, no log line,
        no change of state (an expired entry is left for ``load_access_token``
        to drop). It grants nothing: ``verify_token`` still decides the
        request, including a grant revoked by another process.
        """
        token_obj = self.access_tokens.get(token_digest(token))
        if token_obj is None:
            return False
        return token_obj.expires_at is None or token_obj.expires_at >= time.time()

    async def load_access_token(self, token: str) -> AccessToken | None:  # type: ignore[override]
        key = token_digest(token)
        token_obj = self.access_tokens.get(key)
        if token_obj is None:
            return None
        if token_obj.expires_at is not None and token_obj.expires_at < time.time():
            # An expired access token is simply not valid. Its refresh token
            # stays usable until its own expiry (the client refreshes next).
            self._drop_access_only(key)
            return None
        return token_obj.model_copy(update={"token": token})

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        key = token_digest(refresh_token)
        token_obj = self.refresh_tokens.get(key)
        if token_obj is None and self._db and client.client_id:
            await refresh_reuse.check(
                self._db, digest=key, client_id=client.client_id, provider=self
            )
        if token_obj is None or token_obj.client_id != client.client_id:
            return None
        if token_obj.expires_at is not None and token_obj.expires_at < time.time():
            access_key = self._refresh_to_access_map.get(key)
            self._revoke_internal(refresh_token_str=key)
            await self._delete_tokens(access_key, key)
            return None
        return token_obj.model_copy(update={"token": refresh_token})

    def _issue_token_pair(self, client_id: str, scopes: list[str]) -> OAuthToken:
        """Mint a new access/refresh pair, keep only digests, return the tokens."""
        access_value = _new_token()
        refresh_value = _new_token()
        access_key = token_digest(access_value)
        refresh_key = token_digest(refresh_value)

        refresh_expires_at = int(time.time()) + refresh_token_ttl_seconds()

        self.access_tokens[access_key] = AccessToken(
            token=access_key,
            client_id=client_id,
            scopes=scopes,
            expires_at=int(time.time() + DEFAULT_ACCESS_TOKEN_EXPIRY_SECONDS),
        )
        self.refresh_tokens[refresh_key] = RefreshToken(
            token=refresh_key,
            client_id=client_id,
            scopes=scopes,
            expires_at=refresh_expires_at,
        )
        self._access_to_refresh_map[access_key] = refresh_key
        self._refresh_to_access_map[refresh_key] = access_key

        return OAuthToken(
            access_token=access_value,
            token_type="Bearer",
            expires_in=DEFAULT_ACCESS_TOKEN_EXPIRY_SECONDS,
            refresh_token=refresh_value,
            scope=" ".join(scopes),
        )

    # ── Write-through: persist after mutations ──────────────────────────

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        # #898: DCR is open to anyone, so a client may only register redirect
        # URIs on the allowlist; otherwise it could phish authorization codes.
        for uri in client_info.redirect_uris or []:
            if not redirect_uri_allowed(uri):
                logger.info(
                    "MCP OAuth register refused: code=redirect_uri_not_allowed host=%s",
                    redirect_host_for_log(uri),
                )
                _note_channel("dcr_refused", client_info.redirect_uris)
                raise RegistrationError(
                    "invalid_redirect_uri",
                    "redirect_uri is not allowed on this server",
                )
        name_code = client_name_refusal(client_info.client_name, client_info.redirect_uris)
        if name_code:
            logger.info("MCP OAuth register refused: code=%s", name_code)
            _note_channel("dcr_refused", client_info.redirect_uris)
            raise RegistrationError(
                "invalid_client_metadata",
                "client_name must be plain ASCII (letters, digits, basic punctuation, "
                "at most 64 characters) and must not name a first party this client is not",
            )
        # #1555: an identical registration within 24 h reuses that client
        # (DCR_DEDUPE_ENABLED), and DCR_REGISTRATION_DAILY_MAX caps new rows.
        from oncofiles import capacity_limits

        if capacity_limits.dcr_dedupe_enabled() and await self._reuse_identical_client(client_info):
            capacity_limits.note_dcr_deduped()
            return
        cap = capacity_limits.dcr_daily_max()
        if cap is not None and self._db:
            await self._persist_client_capped(client_info, cap)
            await super().register_client(client_info)
            return
        await super().register_client(client_info)
        await self._persist_client(client_info)
        _note_channel("dcr_registered", client_info.redirect_uris)

    async def _reuse_identical_client(self, client_info: OAuthClientInformationFull) -> bool:
        """#1555 dedupe: a client registered within the window whose metadata
        (redirect URI set, client name, auth method, grants, scope …; so also
        the client kind, which follows from the redirect URIs) equals this
        request's. When found, ``client_info`` (the very object the SDK
        handler answers with) takes its id and credentials, it is put into
        memory and no new row is written. Read from the DB, so a client
        registered by the other container of a rolling deploy counts too.
        A DB error, or no DB, means no dedupe (a new client, as before).

        Only PUBLIC clients are deduped (``token_endpoint_auth_method ==
        "none"`` and no secret, on the request AND the stored row): DCR is
        open and the vendor callbacks are public, so handing a stored
        client_secret to an anonymous registrant with identical metadata
        would disclose another client's secret.

        A registration that names only the fixed vendor callbacks is compared
        with every known client, whatever its age: each person of that vendor
        sends the same one, so a day's cap used up by others never stops it."""
        if not self._db or not _is_public_client(client_info):
            return False  # a confidential client always gets its own secret
        key = _registration_key(client_info)
        now = int(time.time())
        uris = client_info.redirect_uris or []
        if uris and not any(is_loopback_redirect(u) for u in uris):
            for existing in self.clients.values():
                if (
                    existing.client_name == client_info.client_name
                    and _is_public_client(existing)
                    and _registration_key(existing) == key
                ):
                    self._take_identity(client_info, existing)
                    return True
        try:
            async with self._db.db.execute(
                "SELECT client_id, client_info_json FROM mcp_oauth_clients "
                f"WHERE {oauth_client_sql.REGISTERED_SINCE_WHERE} "
                "ORDER BY created_at DESC LIMIT ?",
                (oauth_client_sql.window_start(datetime.now(UTC)), DEDUPE_SCAN_LIMIT),
            ) as cursor:
                rows = await cursor.fetchall()
        except Exception as exc:
            logger.warning("MCP OAuth register: dedupe lookup failed (%s)", type(exc).__name__)
            return False
        for row in rows:
            try:
                existing = OAuthClientInformationFull.model_validate_json(row["client_info_json"])
            except Exception:
                continue
            expires = existing.client_secret_expires_at
            if (expires and expires < now) or not _is_public_client(existing):
                continue
            if _registration_key(existing) != key:
                continue
            self._take_identity(client_info, existing)
            return True
        return False

    def _take_identity(
        self, client_info: OAuthClientInformationFull, existing: OAuthClientInformationFull
    ) -> None:
        """Answer a registration with the identical client that exists already."""
        for field in (
            "client_id",
            "client_id_issued_at",
            "client_secret",
            "client_secret_expires_at",
        ):
            setattr(client_info, field, getattr(existing, field))
        self.clients[existing.client_id] = existing
        logger.info("MCP OAuth register: identical registration reused (dedupe)")

    async def _persist_client_capped(
        self, client_info: OAuthClientInformationFull, cap: int
    ) -> None:
        """Insert the client row only while the rolling-window count is under
        ``cap`` (ONE conditional statement, so it holds across containers).
        Over the cap, or when the count cannot be read (fail closed), raise
        ``RegistrationCapacityError``; nothing is written or kept in memory."""
        from oncofiles import capacity_limits

        start = oauth_client_sql.window_start(datetime.now(UTC))
        try:
            async with self._db.db.execute(
                oauth_client_sql.CAPPED_INSERT_SQL,
                (client_info.client_id, client_info.model_dump_json(), start, int(cap)),
            ) as cursor:
                inserted = cursor.rowcount
            await self._db.db.commit()
            async with self._db.db.execute(
                "SELECT COUNT(*) FROM mcp_oauth_clients "
                f"WHERE {oauth_client_sql.REGISTERED_SINCE_WHERE}",
                (start,),
            ) as cursor:
                count = int((await cursor.fetchone())[0] or 0)
        except Exception as exc:
            capacity_limits.note_count_failed("dcr")
            logger.warning("MCP OAuth register: capped insert failed (%s)", type(exc).__name__)
            raise RegistrationCapacityError() from None
        capacity_limits.note_count("dcr", count, cap)
        if not inserted:
            capacity_limits.note_refused("dcr")
            logger.info("MCP OAuth register refused: code=registration_capacity")
            raise RegistrationCapacityError()

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        """Mint a code only for a consented, allowlisted flow (#898).

        The binding is recorded against the code here, from the same parsed
        ``params`` FastMCP uses, and only when the consented tuple matches.
        Without a matching consent no code is minted (unless the single-user
        opt-out ``MCP_OAUTH_ALLOW_UNBOUND`` is on).
        """
        if not redirect_uri_allowed(params.redirect_uri):
            logger.info(
                "MCP OAuth authorize refused: code=redirect_uri_not_allowed host=%s",
                redirect_host_for_log(params.redirect_uri),
            )
            raise AuthorizeError("access_denied", "redirect_uri is not allowed")
        name_code = client_name_refusal(client.client_name, client.redirect_uris)
        if name_code:
            logger.info("MCP OAuth authorize refused: code=%s", name_code)
            raise AuthorizeError("access_denied", "client_name is not allowed")
        binding = _consented_binding.get()
        matches = (
            binding is not None
            and binding.client_id == client.client_id
            and binding.code_challenge == params.code_challenge
            and binding.redirect_uri == normalize_redirect_uri(params.redirect_uri)
        )
        if not matches:
            if binding is not None:
                logger.info("MCP OAuth authorize refused: code=consent_tuple_mismatch")
            if not unbound_tokens_allowed():
                raise AuthorizeError("access_denied", UNBOUND_REFUSAL_MESSAGE)
            binding = None
        redirect = await super().authorize(client, params)
        if binding is not None:
            from urllib.parse import parse_qs, urlsplit

            code = parse_qs(urlsplit(redirect).query).get("code", [""])[0]
            if code in self.auth_codes:
                _record_binding(code, binding)
        return redirect

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        # Same contract as InMemoryOAuthProvider, re-implemented so the
        # issued tokens are only ever kept as digests.
        if authorization_code.code not in self.auth_codes:
            raise TokenError("invalid_grant", "Authorization code not found or already used.")
        del self.auth_codes[authorization_code.code]
        if client.client_id is None:
            raise TokenError("invalid_client", "Client ID is required")

        # #478: pop the account bound to THIS code at authorize time and
        # persist it alongside the new token rows. #898: the binding must
        # still match the code's (client_id, code_challenge, redirect_uri);
        # no (matching) binding → refuse BEFORE anything is issued or written
        # (the code is already consumed above). An unbound token can never
        # see a patient in a multi-patient deployment.
        binding = pop_binding_for_code(authorization_code.code)
        user_email = None
        user_sub_hash = None
        if binding is not None:
            if (
                binding.client_id == authorization_code.client_id
                and binding.client_id == client.client_id
                and binding.code_challenge == authorization_code.code_challenge
                and binding.redirect_uri == normalize_redirect_uri(authorization_code.redirect_uri)
            ):
                user_email = binding.email
                user_sub_hash = binding.sub_hash
            else:
                logger.info("MCP OAuth code exchange refused: code=binding_tuple_mismatch")
                raise TokenError("invalid_grant", UNBOUND_REFUSAL_MESSAGE)
        if not user_email and not unbound_tokens_allowed():
            logger.info("MCP OAuth code exchange refused: no signed-in account bound (#898)")
            raise TokenError("invalid_grant", UNBOUND_REFUSAL_MESSAGE)

        # One exchange at a time, so the count below includes the previous one.
        async with self._exchange_lock:
            limited = bool(self._db and user_email)
            if limited and await grant_limits.too_many_new_grants(self._db, user_email):
                logger.info("MCP OAuth code exchange refused: code=grant_daily_limit")
                raise TokenError(
                    "invalid_grant", "Too many new connections today. Connect again tomorrow."
                )
            result = self._issue_token_pair(client.client_id, authorization_code.scopes)
            grant = GrantMeta(grant_uuid=new_grant_uuid(), granted_at=iso_now())
            await self._persist_token_pair(
                token_digest(result.access_token),
                token_digest(result.refresh_token) if result.refresh_token else None,
                user_email=user_email,
                user_sub_hash=user_sub_hash if user_email else None,
                grant=grant,
            )
            if limited:
                await grant_limits.trim_grants(
                    self._db, user_email, keep=grant.grant_uuid, provider=self
                )
        _note_channel("grant_issued", client.redirect_uris)
        return result

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        if not set(scopes).issubset(set(refresh_token.scopes)):
            raise TokenError(
                "invalid_scope",
                "Requested scopes exceed those authorized by the refresh token.",
            )
        if client.client_id is None:
            raise TokenError("invalid_client", "Client ID is required")

        old_refresh = self._key_for(refresh_token, self.refresh_tokens)
        old_access = self._refresh_to_access_map.get(old_refresh)

        # #478: preserve the user_email across refresh — read it off the old
        # refresh token row BEFORE we delete it.
        # strict: a DB error raises (5xx, the client retries) instead of
        # reading as "unbound" and refusing a bound user's refresh.
        old_row = await self._read_token_row(old_refresh, strict=True) or {}
        # #1557: a revoked grant never refreshes (also when another container
        # still holds the refresh token in memory).
        if old_row.get("revoked_at") or await self._tombstoned(old_row, strict=True):
            self.forget_tokens([old_refresh])
            logger.info("MCP OAuth refresh refused: code=grant_revoked")
            raise TokenError("invalid_grant", "This connection was revoked. Connect again.")
        old_email = old_row.get("user_email")
        # #898: an unbound refresh token (minted before the fix) is refused,
        # not rotated, so legacy unbound connections end now instead of living
        # on for the refresh TTL. Bound tokens refresh exactly as before.
        if not old_email and not unbound_tokens_allowed():
            logger.info("MCP OAuth refresh refused: code=unbound_refresh_token")
            raise TokenError("invalid_grant", UNBOUND_REFUSAL_MESSAGE)
        # #1219: the Google-sub binding travels with the email (strict, so a DB
        # error never silently drops it from the rotated pair).
        old_sub_hash = old_row.get("user_sub_hash")
        # #1557: the grant's identity travels to the new pair; a row from
        # before migration 145 gets its grant id now.
        grant = GrantMeta(
            grant_uuid=old_row.get("grant_uuid") or new_grant_uuid(),
            granted_at=old_row.get("granted_at") or old_row.get("created_at") or iso_now(),
            last_used_at=old_row.get("last_used_at"),
            notice_sent_at=old_row.get("notice_sent_at"),
        )

        # #1618: an assistant signs in again a year after it was connected,
        # however often it refreshes (maintainer decision 2026-12-30).
        if old_row and grant.granted_at < iso_now(time.time() - GRANT_MAX_AGE_DAYS * 86400):
            self._revoke_internal(refresh_token_str=old_refresh)
            await self._delete_tokens(old_access, old_refresh)
            logger.info("MCP OAuth refresh refused: code=grant_max_age")
            raise TokenError("invalid_grant", "This connection is a year old. Connect again.")

        # Rotation: the old pair is revoked when the new pair is issued.
        self._revoke_internal(refresh_token_str=old_refresh)
        result = self._issue_token_pair(client.client_id, scopes)

        new_access = token_digest(result.access_token)
        new_refresh = token_digest(result.refresh_token) if result.refresh_token else None
        # #1557: the new pair is written BEFORE the old one goes, so a row of
        # the grant exists at every moment of the rotation.
        await self._persist_token_pair(
            new_access,
            new_refresh,
            user_email=old_email,
            user_sub_hash=old_sub_hash if old_email else None,
            grant=grant,
        )
        if self._db and old_row:
            await refresh_reuse.note_exchanged(
                self._db,
                digest=old_refresh,
                grant_uuid=grant.grant_uuid,
            )
        await self._delete_tokens(old_access, old_refresh)
        # #1557: a revoke that landed between the read above and this write
        # marked the OLD rows (kept: revoked rows are never deleted here) or,
        # by grant id, the new ones. Either way the new pair must not live.
        if await self._rotation_revoked(
            old_email,
            grant.granted_at,
            grant.grant_uuid,
            [old_access, old_refresh],
            [new_access, new_refresh],
        ):
            self.forget_tokens([new_access, new_refresh])
            logger.info("MCP OAuth refresh refused: code=grant_revoked_during_refresh")
            raise TokenError("invalid_grant", "This connection was revoked. Connect again.")
        return result

    async def _tombstoned(self, row: dict, *, strict: bool = False) -> bool:
        """True when a revocation tombstone covers the row's grant (#1557):
        the grant itself, or an account marker at or after its grant time.
        A DB error is fail-closed: True (or, when ``strict``, a 5xx)."""
        if not self._db:
            return False
        try:
            async with self._db.db.execute(
                _TOMBSTONE_SQL,
                (
                    row.get("grant_uuid") or "",
                    account_revocation_hash(row.get("user_email")) or "",
                    row.get("granted_at") or row.get("created_at") or "",
                ),
            ) as cursor:
                return await cursor.fetchone() is not None
        except Exception as exc:
            logger.warning(
                "MCP OAuth token store unavailable: code=tombstone_lookup_failed (%s)",
                type(exc).__name__,
            )
            if strict:
                raise OAuthStoreUnavailableError("token store unavailable") from exc
            return True

    async def _rotation_revoked(
        self, email: str | None, granted_at: str, grant_uuid: str, old_keys, new_keys
    ) -> bool:
        """True when the grant (or the rotated-out pair) was revoked; then the
        new pair is marked revoked too. A DB error raises (5xx): an unknown
        state never hands out a live pair silently (the client retries)."""
        if not self._db:
            return False
        old = [k for k in old_keys if k]
        new = [k for k in new_keys if k]
        old_marks = ",".join("?" * len(old)) or "NULL"
        new_marks = ",".join("?" * len(new)) or "NULL"
        try:
            async with self._db.db.execute(
                _TOMBSTONE_SQL, (grant_uuid, account_revocation_hash(email) or "", granted_at)
            ) as cursor:
                tombstoned = await cursor.fetchone() is not None
            if tombstoned:
                new_cond, new_args = f"token IN ({new_marks})", (iso_now(), *new)
            else:
                new_cond = (
                    f"token IN ({new_marks}) AND EXISTS (SELECT 1 FROM mcp_oauth_tokens "
                    f"WHERE revoked_at IS NOT NULL AND (grant_uuid = ? OR token IN ({old_marks})))"
                )
                new_args = (iso_now(), *new, grant_uuid, *old)
            await self._db.db.execute(
                f"UPDATE mcp_oauth_tokens SET revoked_at = ? WHERE revoked_at IS NULL "
                f"AND {new_cond}",
                new_args,
            )
            await self._db.db.commit()
            if tombstoned:
                return True
            async with self._db.db.execute(
                f"SELECT 1 FROM mcp_oauth_tokens WHERE revoked_at IS NOT NULL "
                f"AND (grant_uuid = ? OR token IN ({new_marks}) OR token IN ({old_marks})) LIMIT 1",
                (grant_uuid, *new, *old),
            ) as cursor:
                return await cursor.fetchone() is not None
        except Exception as exc:
            logger.warning(
                "MCP OAuth token store unavailable: code=rotation_check_failed (%s)",
                type(exc).__name__,
            )
            self.forget_tokens(new)
            raise OAuthStoreUnavailableError("token store unavailable") from exc

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        """Revoke a token and its counterpart, in memory and in the DB."""
        if isinstance(token, AccessToken):
            access_key = self._key_for(token, self.access_tokens)
            linked_refresh = self._access_to_refresh_map.get(access_key)
            self._revoke_internal(access_token_str=access_key)
            await self._delete_tokens(access_key, linked_refresh)
        elif isinstance(token, RefreshToken):
            refresh_key = self._key_for(token, self.refresh_tokens)
            linked_access = self._refresh_to_access_map.get(refresh_key)
            self._revoke_internal(refresh_token_str=refresh_key)
            await self._delete_tokens(linked_access, refresh_key)

    # ── DB persistence helpers ──────────────────────────────────────────

    async def _persist_client(self, client_info: OAuthClientInformationFull) -> None:
        if not self._db:
            return
        try:
            await self._db.db.execute(
                """
                INSERT INTO mcp_oauth_clients (client_id, client_info_json)
                VALUES (?, ?)
                ON CONFLICT(client_id) DO UPDATE SET client_info_json = excluded.client_info_json
                """,
                (client_info.client_id, client_info.model_dump_json()),
            )
            await self._db.db.commit()
        except Exception:
            logger.warning("Failed to persist MCP client", exc_info=True)

    async def _persist_token_pair(
        self,
        access_key: str,
        refresh_key: str | None,
        *,
        user_email: str | None = None,
        user_sub_hash: str | None = None,
        grant: GrantMeta | None = None,
    ) -> None:
        """Write the pair's rows; both keys are ``token_digest`` values."""
        if not self._db:
            return
        g = grant or GrantMeta(grant_uuid=new_grant_uuid(), granted_at=iso_now())
        grant_values = (g.grant_uuid, g.granted_at, g.last_used_at, g.notice_sent_at)
        try:
            access_obj = self.access_tokens.get(access_key)
            if access_obj:
                await self._db.db.execute(
                    """
                    INSERT OR REPLACE INTO mcp_oauth_tokens
                        (token, token_type, client_id, scopes_json, expires_at,
                         linked_token, user_email, user_sub_hash,
                         grant_uuid, granted_at, last_used_at, notice_sent_at)
                    VALUES (?, 'access', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        access_key,
                        access_obj.client_id,
                        json.dumps(access_obj.scopes),
                        access_obj.expires_at,
                        refresh_key,
                        user_email,
                        user_sub_hash,
                        *grant_values,
                    ),
                )

            if refresh_key:
                refresh_obj = self.refresh_tokens.get(refresh_key)
                if refresh_obj:
                    await self._db.db.execute(
                        """
                        INSERT OR REPLACE INTO mcp_oauth_tokens
                            (token, token_type, client_id, scopes_json, expires_at,
                             linked_token, user_email, user_sub_hash,
                             grant_uuid, granted_at, last_used_at, notice_sent_at)
                        VALUES (?, 'refresh', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            refresh_key,
                            refresh_obj.client_id,
                            json.dumps(refresh_obj.scopes),
                            refresh_obj.expires_at,
                            access_key,
                            user_email,
                            user_sub_hash,
                            *grant_values,
                        ),
                    )

            await self._db.db.commit()
        except Exception:
            logger.warning("Failed to persist MCP tokens", exc_info=True)

    async def _read_token_row(self, key: str | None, *, strict: bool = False) -> dict | None:
        """The persisted row of a token (digest key): bound account, Google-sub
        hash and the #1557 grant columns.

        None for a missing row. A DB error returns None too, unless ``strict``:
        then it raises ``OAuthStoreUnavailableError`` (a 5xx), so a transient DB
        error can never look like an unbound token and force a bound user to
        reconnect (#898). No sub hash means no viewer grant, never another one.
        """
        if not self._db or not key:
            return None
        try:
            async with self._db.db.execute(
                "SELECT user_email, user_sub_hash, grant_uuid, granted_at, last_used_at, "
                "revoked_at, notice_sent_at, created_at FROM mcp_oauth_tokens WHERE token = ?",
                (key,),
            ) as cursor:
                row = await cursor.fetchone()
                return dict(row) if row else None
        except Exception as exc:
            if strict:
                logger.warning(
                    "MCP OAuth token store unavailable: code=token_row_lookup_failed (%s)",
                    type(exc).__name__,
                )
                raise OAuthStoreUnavailableError("token store unavailable") from exc
            logger.debug("token row lookup failed", exc_info=True)
            return None

    async def _touch_last_used(self, access_key: str, row: dict | None) -> None:
        """Record a tool call on the grant (#1557): at most once an hour per
        grant, in memory and by a conditional UPDATE (so a second container
        writes nothing either). Never raises, never changes the answer."""
        if not self._db or not row:
            return
        grant = row.get("grant_uuid")
        mem_key = grant or access_key
        now = time.time()
        seen = _last_used_touch.get(mem_key)
        if seen is not None and now - seen < LAST_USED_INTERVAL_S:
            return
        _last_used_touch[mem_key] = now
        _last_used_touch.move_to_end(mem_key)
        while len(_last_used_touch) > _LAST_USED_CAP:
            _last_used_touch.popitem(last=False)
        stamp, before = iso_now(now), iso_now(now - LAST_USED_INTERVAL_S)
        try:
            if grant:
                where, params = "grant_uuid = ?", (grant,)
            else:
                where, params = "token = ?", (access_key,)
            await self._db.db.execute(
                f"UPDATE mcp_oauth_tokens SET last_used_at = ? WHERE {where} "
                "AND revoked_at IS NULL AND (last_used_at IS NULL OR last_used_at < ?)",
                (stamp, *params, before),
            )
            await self._db.db.commit()
        except Exception as exc:  # noqa: BLE001 - telemetry only
            logger.debug("last_used_at update failed (%s)", type(exc).__name__)

    def forget_tokens(self, keys) -> int:
        """Drop token digests and their counterparts from memory (#1557
        revocation). Returns how many in-memory tokens were dropped."""
        before = len(self.access_tokens) + len(self.refresh_tokens)
        for key in keys:
            if key:
                self._revoke_internal(access_token_str=key, refresh_token_str=key)
        return before - len(self.access_tokens) - len(self.refresh_tokens)

    async def _delete_tokens(self, access_key: str | None, refresh_key: str | None) -> None:
        """Delete the pair's rows (digest keys).

        Also removes an access row still linked to ``refresh_key`` whose
        in-memory entry was already dropped on expiry.
        """
        if not self._db:
            return
        try:
            for key in [access_key, refresh_key]:
                if key:
                    # #1557: a revoked row stays (the mark must survive a
                    # concurrent refresh); the expiry cleanup removes it later
                    await self._db.db.execute(
                        "DELETE FROM mcp_oauth_tokens WHERE token = ? AND revoked_at IS NULL",
                        (key,),
                    )
            if refresh_key:
                await self._db.db.execute(
                    "DELETE FROM mcp_oauth_tokens WHERE token_type = 'access' "
                    "AND linked_token = ? AND revoked_at IS NULL",
                    (refresh_key,),
                )
            await self._db.db.commit()
        except Exception:
            logger.warning("Failed to delete MCP tokens from DB", exc_info=True)


def _as_digest(value: str) -> str:
    """``value`` if already a digest, else its ``token_digest``."""
    return value if _is_digest(value) else token_digest(value)

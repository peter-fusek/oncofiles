"""Domain-separated key derivation for HMAC-signed tokens (#502).

Historically, ``MCP_BEARER_TOKEN`` was used directly as the HMAC key for both
dashboard session tokens and OAuth state tokens. That meant a single leak of
the bearer secret would forge tokens across three independent auth paths.

This module produces a separate purpose-bound key per token type. Each key is
either:

1. Read from a dedicated env var (``DASHBOARD_SESSION_SECRET`` /
   ``OAUTH_STATE_SECRET``) when set — preferred for explicit rotation.
2. Otherwise derived from ``MCP_BEARER_TOKEN`` via
   ``HMAC-SHA256(MCP_BEARER_TOKEN, purpose)`` with a versioned purpose string
   for domain separation.

Both paths produce raw bytes (not hex). Callers feed the bytes straight into
``hmac.new(key, ...)``.

A single root-secret leak no longer compromises session/state signing.
"""

from __future__ import annotations

import hashlib
import hmac
import os

from oncofiles import config

_DASHBOARD_SESSION_PURPOSE = b"oncofiles.dashboard.session.v1"
_OAUTH_STATE_PURPOSE = b"oncofiles.oauth.state.v1"


def _resolve_bearer(bearer: str | None) -> str:
    if bearer is None:
        # Read fresh from the config module so test monkeypatches of
        # `oncofiles.config.MCP_BEARER_TOKEN` are honored. `from x import y`
        # would have captured the value at import time and defeated patching.
        bearer = config.MCP_BEARER_TOKEN
    if not bearer:
        raise RuntimeError("MCP_BEARER_TOKEN must be set to derive token-signing keys.")
    return bearer


def _derive(purpose: bytes, bearer: str | None) -> bytes:
    resolved = _resolve_bearer(bearer)
    return hmac.new(resolved.encode(), purpose, hashlib.sha256).digest()


def dashboard_session_key(bearer: str | None = None) -> bytes:
    """Key for dashboard session-cookie HMACs.

    Override with ``DASHBOARD_SESSION_SECRET`` (raw string, any length).
    Pass *bearer* explicitly when the caller has its own (patchable) reference
    to ``MCP_BEARER_TOKEN``; otherwise the value is read from
    ``oncofiles.config`` at call time.
    """
    override = os.environ.get("DASHBOARD_SESSION_SECRET", "")
    if override:
        return override.encode()
    return _derive(_DASHBOARD_SESSION_PURPOSE, bearer)


def oauth_state_key(bearer: str | None = None) -> bytes:
    """Key for OAuth ``state`` parameter HMACs.

    Override with ``OAUTH_STATE_SECRET`` (raw string, any length).
    Pass *bearer* explicitly when the caller has its own (patchable) reference
    to ``MCP_BEARER_TOKEN``; otherwise the value is read from
    ``oncofiles.config`` at call time.
    """
    override = os.environ.get("OAUTH_STATE_SECRET", "")
    if override:
        return override.encode()
    return _derive(_OAUTH_STATE_PURPOSE, bearer)


_MCP_CONSENT_PURPOSE = b"oncofiles.mcp_oauth.consent.v1"


def mcp_consent_key(bearer: str | None = None) -> bytes:
    """Key for the MCP OAuth consent-page CSRF nonce (#898).

    Override with ``MCP_CONSENT_SECRET`` (raw string, any length).
    """
    override = os.environ.get("MCP_CONSENT_SECRET", "")
    if override:
        return override.encode()
    return _derive(_MCP_CONSENT_PURPOSE, bearer)


_AUDIT_EMAIL_PURPOSE = b"oncofiles.audit.caller_email.v1"


def audit_email_hash_key(bearer: str | None = None) -> bytes:
    """Key for the caller-email hash stored in ``activity_log`` (#590/#604).

    A keyed HMAC, not a bare SHA-256: a plain hash of an email address is
    reversed by hashing a list of candidate addresses. Override with
    ``AUDIT_EMAIL_HASH_SECRET`` to keep hashes stable across a rotation of
    ``MCP_BEARER_TOKEN`` (the derived key changes with it).
    """
    override = os.environ.get("AUDIT_EMAIL_HASH_SECRET", "")
    if override:
        return override.encode()
    return _derive(_AUDIT_EMAIL_PURPOSE, bearer)


def caller_email_hash(email: str, bearer: str | None = None) -> str | None:
    """HMAC-SHA256 hex of the normalised (stripped, lower-case) email, or None.

    None when there is no email or no key can be derived (no
    ``MCP_BEARER_TOKEN`` and no override), so the audit write never fails.
    """
    normalised = (email or "").strip().lower()
    if not normalised:
        return None
    try:
        key = audit_email_hash_key(bearer)
    except RuntimeError:
        return None
    return hmac.new(key, normalised.encode(), hashlib.sha256).hexdigest()


_INBOUND_ADDRESS_PURPOSE = b"oncofiles.inbound_address.v1"
INBOUND_ADDRESS_SECRET_ENV = "INBOUND_ADDRESS_SECRET"
MCP_CONSENT_SECRET_ENV = "MCP_CONSENT_SECRET"
# #1221: ``hex:`` + 64 hex chars = the raw 32 key bytes, so infra can pin the
# CURRENT bearer-derived key and keep every address (and stored hash) stable.
PINNED_KEY_PREFIX = "hex:"
_PINNED_KEY_BYTES = 32
_FINGERPRINT_PURPOSE = b"oncofiles.key_fingerprint.v1"
FINGERPRINT_CHARS = 12


class PinnedKeyFormatError(RuntimeError):
    """A ``hex:`` secret value is not exactly 64 hex characters (#1221)."""


def _decode_pinned(value: str) -> bytes:
    body = value[len(PINNED_KEY_PREFIX) :].strip()
    try:
        raw = bytes.fromhex(body)
    except ValueError:
        # from None: never chain an exception that could quote the value
        raise PinnedKeyFormatError("pinned key is not hex") from None
    if len(raw) != _PINNED_KEY_BYTES:
        raise PinnedKeyFormatError("pinned key must be 32 bytes")
    return raw


def override_key_bytes(value: str) -> bytes:
    """Key bytes of a dedicated secret value: ``hex:<64 hex>`` → those raw
    bytes; any other non-empty string → its UTF-8 bytes (the original rule)."""
    if value.startswith(PINNED_KEY_PREFIX):
        return _decode_pinned(value)
    return value.encode()


def key_fingerprint(key: bytes) -> str:
    """Short keyed digest of a key (first ``FINGERPRINT_CHARS`` hex chars of
    ``HMAC(key, purpose)``): lets two keys be compared without printing either."""
    return hmac.new(key, _FINGERPRINT_PURPOSE, hashlib.sha256).hexdigest()[:FINGERPRINT_CHARS]


def inbound_address_override_set() -> bool:
    return bool(os.environ.get(INBOUND_ADDRESS_SECRET_ENV, ""))


def inbound_address_override_pinned() -> bool:
    return os.environ.get(INBOUND_ADDRESS_SECRET_ENV, "").startswith(PINNED_KEY_PREFIX)


def mcp_consent_override_set() -> bool:
    return bool(os.environ.get(MCP_CONSENT_SECRET_ENV, ""))


def derived_inbound_address_key(bearer: str | None = None) -> bytes:
    """The bearer-derived address key, ignoring ``INBOUND_ADDRESS_SECRET``
    (what a pinned value must equal; used only by the check, #1221)."""
    return _derive(_INBOUND_ADDRESS_PURPOSE, bearer)


def inbound_address_key(bearer: str | None = None) -> bytes:
    """Key for the patient document e-mail address token (#950).

    ``token = base32(HMAC(key, f"{patient_id}:{version}"))[:6]``; the DB keeps
    only a keyed hash of it. Override with ``INBOUND_ADDRESS_SECRET`` so the
    addresses survive a rotation of ``MCP_BEARER_TOKEN`` (the derived key
    changes with it, and with it every patient's address). To move an existing
    deployment without changing any address, set it to ``hex:`` + the current
    derived key (#1221, ``python -m oncofiles.inbound_secret_check``). A
    malformed ``hex:`` value raises ``PinnedKeyFormatError``, never a silent
    fallback to the bearer.
    """
    override = os.environ.get(INBOUND_ADDRESS_SECRET_ENV, "")
    if override:
        return override_key_bytes(override)
    return derived_inbound_address_key(bearer)


_INBOUND_TOKEN_HASH_PURPOSE = b"oncofiles.inbound_token_hash.v1"


def inbound_token_hash_key(bearer: str | None = None) -> bytes:
    """Key for the stored routing hash of an inbound address token (#950).

    Derived from the address key material (``INBOUND_ADDRESS_SECRET`` when
    set, else ``MCP_BEARER_TOKEN``) with its own purpose string, so the hash
    and the token never share a key and no extra env is needed.
    """
    return hmac.new(
        inbound_address_key(bearer), _INBOUND_TOKEN_HASH_PURPOSE, hashlib.sha256
    ).digest()


_INBOUND_JOBS_PURPOSE = b"oncofiles.inbound_jobs.v1"
_INBOUND_JOBS_MESSAGE_ID_PURPOSE = b"oncofiles.inbound_jobs.message_id.v1"
_INBOUND_JOBS_SENDER_PURPOSE = b"oncofiles.inbound_jobs.sender.v1"
INBOUND_JOBS_SECRET_ENV = "INBOUND_JOBS_SECRET"


class InboundJobsSecretMissingError(RuntimeError):
    """``INBOUND_JOBS_SECRET`` is unset: the inbound queue fails closed."""


def inbound_jobs_secret_set() -> bool:
    return bool(os.environ.get(INBOUND_JOBS_SECRET_ENV, ""))


def inbound_jobs_key() -> bytes:
    """32-byte AES-GCM key for the encrypted ``inbound_jobs.payload_enc`` (#952).

    From the MANDATORY runtime env ``INBOUND_JOBS_SECRET`` only (raw string,
    any length, stretched to 32 bytes with the purpose string). Never derived
    from ``MCP_BEARER_TOKEN`` (infra review): a bearer rotation must not touch
    queued mail, and the queue must not depend on a secret reused for HTTP
    auth. Unset → ``InboundJobsSecretMissingError`` (fail closed: the Brevo
    route answers 503 and queues nothing, the worker leaves jobs untouched).
    Rotating it makes jobs still queued at that moment ``undecryptable``.
    """
    secret = os.environ.get(INBOUND_JOBS_SECRET_ENV, "")
    if not secret:
        raise InboundJobsSecretMissingError(INBOUND_JOBS_SECRET_ENV)
    return hmac.new(secret.encode(), _INBOUND_JOBS_PURPOSE, hashlib.sha256).digest()


def inbound_message_id_hash_key() -> bytes:
    """Key for ``inbound_jobs.message_id_hash`` (#952): derived from the same
    mandatory secret with its own purpose string, never the AES key itself."""
    return hmac.new(inbound_jobs_key(), _INBOUND_JOBS_MESSAGE_ID_PURPOSE, hashlib.sha256).digest()


def inbound_sender_hash_key() -> bytes:
    """Key for ``inbound_jobs.sender_hash`` (#952 security review): same
    derivation pattern, its own purpose string."""
    return hmac.new(inbound_jobs_key(), _INBOUND_JOBS_SENDER_PURPOSE, hashlib.sha256).digest()


_HOLDING_STORE_PURPOSE = b"oncofiles.holding_store.v1"
HOLDING_STORE_SECRET_ENV = "HOLDING_STORE_SECRET"


class HoldingStoreSecretMissingError(RuntimeError):
    """``HOLDING_STORE_SECRET`` is unset: the holding store fails closed (#950)."""


def holding_store_secret_set() -> bool:
    return bool(os.environ.get(HOLDING_STORE_SECRET_ENV, ""))


def holding_store_key() -> bytes:
    """32-byte AES-GCM key of the encrypted holding store (#950 phase 2).

    From the MANDATORY runtime env ``HOLDING_STORE_SECRET`` only (raw string,
    stretched with the purpose string), like ``INBOUND_JOBS_SECRET`` (#952):
    never derived from ``MCP_BEARER_TOKEN``, so a bearer rotation never makes
    held documents unreadable. Unset → ``HoldingStoreSecretMissingError``:
    nothing is stored (welcome@ mail is not admitted) and nothing is read.
    Rotating it makes every held file unreadable: rotate only with an empty
    store.
    """
    secret = os.environ.get(HOLDING_STORE_SECRET_ENV, "")
    if not secret:
        raise HoldingStoreSecretMissingError(HOLDING_STORE_SECRET_ENV)
    return hmac.new(secret.encode(), _HOLDING_STORE_PURPOSE, hashlib.sha256).digest()


# #950 quarantine (maintainer decision 2026-11-22): attachments from a sender
# other than the caregiver wait encrypted until the caregiver approves them.
# Every key derives from the holding store key (the MANDATORY
# ``HOLDING_STORE_SECRET``) with its own purpose string: unset = no quarantine.
_QUARANTINE_PURPOSE = b"oncofiles.inbound_quarantine.v1"
_QUARANTINE_TOKEN_PURPOSE = b"oncofiles.inbound_quarantine.token.v1"
_QUARANTINE_CSRF_PURPOSE = b"oncofiles.inbound_quarantine.csrf.v1"
_QUARANTINE_SENDER_PURPOSE = b"oncofiles.inbound_quarantine.sender.v1"


# #1137 OCR cache: the curated ingest's transcription kept between the preview
# and the real run. Derived from the holding store key with its own purpose
# string: unset ``HOLDING_STORE_SECRET`` = nothing is cached persistently.
_OCR_CACHE_PURPOSE = b"oncofiles.ocr_cache.v1"


def ocr_cache_key() -> bytes:
    """32-byte AES-GCM key of ``ocr_cache_entries.entry_enc`` (#1137)."""
    return hmac.new(holding_store_key(), _OCR_CACHE_PURPOSE, hashlib.sha256).digest()


def quarantine_key() -> bytes:
    """32-byte AES-GCM key of quarantined files and their encrypted metadata."""
    return hmac.new(holding_store_key(), _QUARANTINE_PURPOSE, hashlib.sha256).digest()


def quarantine_token_key() -> bytes:
    """HMAC key of the action-link token hashes (only the hash is stored)."""
    return hmac.new(holding_store_key(), _QUARANTINE_TOKEN_PURPOSE, hashlib.sha256).digest()


def quarantine_csrf_key() -> bytes:
    """HMAC key of the confirm form's CSRF value (bound to the token)."""
    return hmac.new(holding_store_key(), _QUARANTINE_CSRF_PURPOSE, hashlib.sha256).digest()


def quarantine_sender_key() -> bytes:
    """HMAC key of the quarantine sender hash (throttle per sender, dedupe)."""
    return hmac.new(holding_store_key(), _QUARANTINE_SENDER_PURPOSE, hashlib.sha256).digest()


# #1032 chat over Signal: the sender's account UUID is stored only as a keyed
# hash (lookup) and AES-GCM (to reply); link codes and the caregiver only as keyed
# hashes. Every key derives from ``SIGNAL_SECRET`` when set, else from the
# MANDATORY ``HOLDING_STORE_SECRET`` (never from the bearer), each with its own
# purpose string. Neither set → ``SignalSecretMissingError``: the adapter does
# not start and no code is issued.
SIGNAL_SECRET_ENV = "SIGNAL_SECRET"
_SIGNAL_BASE_PURPOSE = b"oncofiles.signal.v1"
_SIGNAL_SENDER_HASH_PURPOSE = b"oncofiles.signal.sender_uuid_hash.v1"
_SIGNAL_PHONE_HASH_PURPOSE = b"oncofiles.signal.phone_hash.v1"
_SIGNAL_PHONE_ENC_PURPOSE = b"oncofiles.signal.phone_enc.v1"
_SIGNAL_LINK_CODE_PURPOSE = b"oncofiles.signal.link_code.v1"
_SIGNAL_CAREGIVER_PURPOSE = b"oncofiles.signal.caregiver.v1"
_SIGNAL_IDENTITY_PURPOSE = b"oncofiles.signal.identity_hash.v1"


class SignalSecretMissingError(RuntimeError):
    """Neither ``SIGNAL_SECRET`` nor ``HOLDING_STORE_SECRET`` is set (#1032)."""


def signal_secret_set() -> bool:
    return bool(os.environ.get(SIGNAL_SECRET_ENV, "")) or holding_store_secret_set()


def _signal_base() -> bytes:
    secret = os.environ.get(SIGNAL_SECRET_ENV, "")
    if secret:
        return hmac.new(secret.encode(), _SIGNAL_BASE_PURPOSE, hashlib.sha256).digest()
    try:
        base = holding_store_key()
    except HoldingStoreSecretMissingError as exc:
        raise SignalSecretMissingError(SIGNAL_SECRET_ENV) from exc
    return hmac.new(base, _SIGNAL_BASE_PURPOSE, hashlib.sha256).digest()


def signal_sender_hash_key() -> bytes:
    """HMAC key of ``sender_uuid_hash`` (the Signal account UUID, the lookup key
    of bindings and of ``signal_sender_limits``)."""
    return hmac.new(_signal_base(), _SIGNAL_SENDER_HASH_PURPOSE, hashlib.sha256).digest()


def signal_phone_hash_key() -> bytes:
    """HMAC key of ``signal_bindings.phone_hash`` (informational, never a lookup key)."""
    return hmac.new(_signal_base(), _SIGNAL_PHONE_HASH_PURPOSE, hashlib.sha256).digest()


def signal_phone_key() -> bytes:
    """32-byte AES-GCM key of ``signal_bindings.reply_enc``."""
    return hmac.new(_signal_base(), _SIGNAL_PHONE_ENC_PURPOSE, hashlib.sha256).digest()


def signal_link_code_key() -> bytes:
    """HMAC key of ``signal_link_codes.code_hash`` (only the hash is stored)."""
    return hmac.new(_signal_base(), _SIGNAL_LINK_CODE_PURPOSE, hashlib.sha256).digest()


def signal_caregiver_hash_key() -> bytes:
    """HMAC key of the caregiver hash on Signal codes and bindings."""
    return hmac.new(_signal_base(), _SIGNAL_CAREGIVER_PURPOSE, hashlib.sha256).digest()


# #1022 chat history (maintainer decision 2026-11-27/28): every chat question
# and answer is stored AES-GCM encrypted per patient. The key has its own
# versioned purpose string. Source, in this order: the dedicated runtime env
# ``CHAT_HISTORY_SECRET`` when set (raw string, stretched with the purpose
# string, like ``HOLDING_STORE_SECRET``), else derived from the holding store
# key (the MANDATORY ``HOLDING_STORE_SECRET``, the quarantine pattern). Never
# derived from ``MCP_BEARER_TOKEN``, so a bearer rotation never makes stored
# history unreadable. Neither set → ``ChatHistorySecretMissingError``: the
# storage API stores nothing (counter ``key_missing``). Rotating the source
# makes stored history unreadable (the export then marks rows ``unreadable``).
_CHAT_HISTORY_PURPOSE = b"oncofiles.chat_history.v1"
CHAT_HISTORY_SECRET_ENV = "CHAT_HISTORY_SECRET"


class ChatHistorySecretMissingError(RuntimeError):
    """Neither ``CHAT_HISTORY_SECRET`` nor ``HOLDING_STORE_SECRET`` is set (#1022)."""


def chat_history_secret_set() -> bool:
    return bool(os.environ.get(CHAT_HISTORY_SECRET_ENV, "")) or holding_store_secret_set()


def chat_history_key() -> bytes:
    """32-byte AES-GCM key of the encrypted chat history (#1022)."""
    dedicated = os.environ.get(CHAT_HISTORY_SECRET_ENV, "")
    if dedicated:
        return hmac.new(dedicated.encode(), _CHAT_HISTORY_PURPOSE, hashlib.sha256).digest()
    if not holding_store_secret_set():
        raise ChatHistorySecretMissingError(CHAT_HISTORY_SECRET_ENV)
    return hmac.new(holding_store_key(), _CHAT_HISTORY_PURPOSE, hashlib.sha256).digest()


# #1049 chat debugging trace (maintainer decision 2026-11-28/29): one encrypted
# trace per chat turn, owner only, 7 days. Its own versioned purpose string,
# derived from the chat history key (so the same source env applies, and a
# rotation of it makes old traces unreadable exactly like the history).
# Raises ``ChatHistorySecretMissingError`` when no source is set: nothing is
# stored.
_CHAT_TRACE_PURPOSE = b"oncofiles.chat_trace.v1"


def chat_trace_key() -> bytes:
    """32-byte AES-GCM key of the encrypted per-turn chat trace (#1049)."""
    return hmac.new(chat_history_key(), _CHAT_TRACE_PURPOSE, hashlib.sha256).digest()


def signal_identity_hash_key() -> bytes:
    """HMAC key of ``signal_bindings.identity_hash`` (the sender's identity-key
    fingerprint pinned at bind time; never stored raw)."""
    return hmac.new(_signal_base(), _SIGNAL_IDENTITY_PURPOSE, hashlib.sha256).digest()


_ACCOUNT_PREF_PURPOSE = b"oncofiles.account_pref.v1"


def account_pref_hash(canonical: str, bearer: str | None = None) -> str | None:
    """Keyed hash of a CANONICAL e-mail address for ``account_preferences``.

    Derived from the audit e-mail hash key (so ``AUDIT_EMAIL_HASH_SECRET``
    keeps it stable across a bearer rotation) with its own purpose string, so
    the value never equals an ``activity_log`` caller hash. None when there is
    no address or no key.
    """
    canonical = (canonical or "").strip()
    if not canonical:
        return None
    try:
        base = audit_email_hash_key(bearer)
    except RuntimeError:
        return None
    key = hmac.new(base, _ACCOUNT_PREF_PURPOSE, hashlib.sha256).digest()
    return hmac.new(key, canonical.encode(), hashlib.sha256).hexdigest()


_GMAIL_SENDER_PURPOSE = b"oncofiles.gmail_import.sender.v1"


def gmail_sender_hash(canonical: str, bearer: str | None = None) -> str | None:
    """Keyed hash of the CANONICAL From address of a Gmail message imported by
    the label source (``email_entries.sender_hash``, #1316).

    Same derivation as ``account_pref_hash`` (the audit e-mail hash key, so
    ``AUDIT_EMAIL_HASH_SECRET`` keeps it stable across a bearer rotation) with
    its own purpose string: never equal to a caller hash or an account key.
    None when there is no address or no key; the address is never stored.
    """
    canonical = (canonical or "").strip()
    if not canonical:
        return None
    try:
        base = audit_email_hash_key(bearer)
    except RuntimeError:
        return None
    key = hmac.new(base, _GMAIL_SENDER_PURPOSE, hashlib.sha256).digest()
    return hmac.new(key, canonical.encode(), hashlib.sha256).hexdigest()


class BearerDerivedKey:
    """#1221: a key that falls back to ``MCP_BEARER_TOKEN`` while its dedicated
    env is unset. ``stored`` = values derived from it are kept (DB rows, visible
    addresses), so a bearer rotation with the env unset silently breaks them;
    the others sign only short-lived things (a rotation signs people out or
    voids an open OAuth / consent page). ``pinnable`` = the env also takes
    ``hex:<64 hex>`` (raw key bytes). Reporting only: each key's own function
    above stays the rule (a test keeps ``effective`` equal to it)."""

    __slots__ = ("name", "env", "purpose", "stored", "pinnable")

    def __init__(self, name: str, env: str, purpose: bytes, *, stored: bool, pinnable: bool):
        self.name, self.env, self.purpose = name, env, purpose
        self.stored, self.pinnable = stored, pinnable

    def override_set(self) -> bool:
        return bool(os.environ.get(self.env, ""))

    def pinned(self) -> bool:
        return self.pinnable and os.environ.get(self.env, "").startswith(PINNED_KEY_PREFIX)

    def value_bytes(self, value: str) -> bytes:
        """Key bytes of an env value under this key's own rule."""
        return override_key_bytes(value) if self.pinnable else value.encode()

    def derived(self, bearer: str | None = None) -> bytes:
        return _derive(self.purpose, bearer)

    def effective(self, bearer: str | None = None) -> bytes:
        value = os.environ.get(self.env, "")
        return self.value_bytes(value) if value else self.derived(bearer)


# The bearer may rotate only once every env here is set (the stored ones with
# the CURRENT key: a pin for the address key, the value already in use for the
# audit key).
BEARER_DERIVED_KEYS: tuple[BearerDerivedKey, ...] = (
    BearerDerivedKey(
        "inbound_address",
        INBOUND_ADDRESS_SECRET_ENV,
        _INBOUND_ADDRESS_PURPOSE,
        stored=True,
        pinnable=True,
    ),
    BearerDerivedKey(
        "audit_email_hash",
        "AUDIT_EMAIL_HASH_SECRET",
        _AUDIT_EMAIL_PURPOSE,
        stored=True,
        pinnable=False,
    ),
    BearerDerivedKey(
        "dashboard_session",
        "DASHBOARD_SESSION_SECRET",
        _DASHBOARD_SESSION_PURPOSE,
        stored=False,
        pinnable=False,
    ),
    BearerDerivedKey(
        "oauth_state", "OAUTH_STATE_SECRET", _OAUTH_STATE_PURPOSE, stored=False, pinnable=False
    ),
    BearerDerivedKey(
        "mcp_consent", MCP_CONSENT_SECRET_ENV, _MCP_CONSENT_PURPOSE, stored=False, pinnable=False
    ),
)
BEARER_DERIVED_BY_NAME = {k.name: k for k in BEARER_DERIVED_KEYS}


def bearer_derived_flags() -> dict[str, bool]:
    """Booleans only: ``<name>_secret_set`` per key,
    ``inbound_address_secret_pinned`` and ``bearer_rotation_ready`` (every env set)."""
    flags = {f"{k.name}_secret_set": k.override_set() for k in BEARER_DERIVED_KEYS}
    flags["inbound_address_secret_pinned"] = inbound_address_override_pinned()
    flags["bearer_rotation_ready"] = all(k.override_set() for k in BEARER_DERIVED_KEYS)
    return flags


# #1173 sharing (read-only invitations): the invited address is stored only as
# a keyed hash of its canonical form (the lookup key) and AES-GCM (resend, the
# owner's list). Both keys derive from the MANDATORY ``HOLDING_STORE_SECRET``
# (never from the bearer), each with its own purpose string. Unset →
# ``HoldingStoreSecretMissingError``: no invitation is created and no viewer
# grant is found (fail closed).
_MEMBER_EMAIL_HASH_PURPOSE = b"oncofiles.sharing.member_email_hash.v1"
_MEMBER_EMAIL_ENC_PURPOSE = b"oncofiles.sharing.member_email_enc.v1"


def member_email_hash_key() -> bytes:
    """HMAC key of ``patient_members.email_hash`` (canonical invited address)."""
    return hmac.new(holding_store_key(), _MEMBER_EMAIL_HASH_PURPOSE, hashlib.sha256).digest()


def member_email_key() -> bytes:
    """32-byte AES-GCM key of ``patient_members.email_enc``."""
    return hmac.new(holding_store_key(), _MEMBER_EMAIL_ENC_PURPOSE, hashlib.sha256).digest()


# #1219: the Google account (ID token ``sub``) that accepted a read-only
# invitation is stored only as a keyed hash, with its own purpose string, from
# the same mandatory ``HOLDING_STORE_SECRET``. The same hash travels in the
# dashboard session token and on the MCP OAuth token row, so a later use of
# the grant by another Google account with the same address finds nothing.
_MEMBER_GOOGLE_SUB_PURPOSE = b"oncofiles.sharing.member_google_sub.v1"


def member_google_sub_key() -> bytes:
    """HMAC key of ``patient_members.google_sub_hash`` (Google ID token sub)."""
    return hmac.new(holding_store_key(), _MEMBER_GOOGLE_SUB_PURPOSE, hashlib.sha256).digest()


# #1173 slice B: public read-only links /s/<token>. Only a keyed HMAC of the
# 256-bit token is stored; the key derives from the MANDATORY
# ``HOLDING_STORE_SECRET`` with its own purpose string (unset = no link).
_PUBLIC_LINK_TOKEN_PURPOSE = b"oncofiles.sharing.public_link_token.v1"


def public_link_token_key() -> bytes:
    """HMAC key of ``public_links.token_hash``."""
    return hmac.new(holding_store_key(), _PUBLIC_LINK_TOKEN_PURPOSE, hashlib.sha256).digest()


# #1305 device connectors (Apple Health first): the per-patient ingest token a
# phone pushes with. Only a keyed HMAC is stored; the key derives from the
# MANDATORY ``HOLDING_STORE_SECRET`` (never from the bearer, never the MCP
# patient token's) with its own purpose string. Unset = no token is created
# and no push is accepted (fail closed).
_DEVICE_INGEST_TOKEN_PURPOSE = b"oncofiles.device_ingest_token.v1"


def device_ingest_token_key() -> bytes:
    """HMAC key of ``device_ingest_tokens.token_hash``."""
    return hmac.new(holding_store_key(), _DEVICE_INGEST_TOKEN_PURPOSE, hashlib.sha256).digest()


# #1306 Withings connector (personal use only): the OAuth state is signed and
# the Withings tokens are sealed with keys derived from the MANDATORY
# ``HOLDING_STORE_SECRET`` (never from the bearer, so not a BEARER_DERIVED_KEYS
# entry), each with its own purpose string. Unset = the connector is off.
_WITHINGS_STATE_PURPOSE = b"oncofiles.withings.oauth_state.v1"
_WITHINGS_TOKEN_PURPOSE = b"oncofiles.withings.token_enc.v1"


def withings_state_key() -> bytes:
    """HMAC key of the Withings OAuth ``state`` (single use, short-lived)."""
    return hmac.new(holding_store_key(), _WITHINGS_STATE_PURPOSE, hashlib.sha256).digest()


def withings_token_key() -> bytes:
    """32-byte AES-GCM key of ``withings_connections.tokens_enc``."""
    return hmac.new(holding_store_key(), _WITHINGS_TOKEN_PURPOSE, hashlib.sha256).digest()


# The Google tokens of ``oauth_tokens`` (``google_token_seal``), from the
# MANDATORY ``HOLDING_STORE_SECRET`` like the Withings ones. Replacing that
# secret makes sealed tokens unreadable: open them first (``google_tokens_convert``
# with the switch off).
_GOOGLE_TOKEN_PURPOSE = b"oncofiles.google.token_enc.v1"


def google_token_key() -> bytes:
    """32-byte AES-GCM key of the sealed ``oauth_tokens`` columns."""
    return hmac.new(holding_store_key(), _GOOGLE_TOKEN_PURPOSE, hashlib.sha256).digest()


# #1386 builder keys (ofk_live_ / ofk_test_): only a keyed HMAC of the key is
# stored (``patient_tokens.token_hash``). Source, in this order:
#   1. ``BUILDER_KEY_SECRET`` = ``hex:<64 hex>`` → those raw 32 bytes ARE the
#      HMAC key (pin: infra copies the CURRENT derived key there, so rotating
#      ``HOLDING_STORE_SECRET`` never silently revokes every key, #1221 rule);
#   2. ``BUILDER_KEY_SECRET`` = any other string → stretched with the purpose;
#   3. unset → derived from the MANDATORY ``HOLDING_STORE_SECRET`` with its own
#      purpose string. Never from the bearer, so not a BEARER_DERIVED_KEYS entry.
# Neither set → ``HoldingStoreSecretMissingError``: no key is created and no key
# is accepted (fail closed). Rotating the key revokes every builder key at once.
BUILDER_KEY_SECRET_ENV = "BUILDER_KEY_SECRET"
_BUILDER_KEY_HASH_PURPOSE = b"oncofiles.builder_key_hash.v1"


def builder_key_secret_set() -> bool:
    """True when a builder key hash key can be built (dedicated env or the holding secret)."""
    return bool(os.environ.get(BUILDER_KEY_SECRET_ENV, "")) or holding_store_secret_set()


def derived_builder_key_hash_key() -> bytes:
    """The key derived from ``HOLDING_STORE_SECRET``, ignoring ``BUILDER_KEY_SECRET``
    (what a pinned value must equal)."""
    return hmac.new(holding_store_key(), _BUILDER_KEY_HASH_PURPOSE, hashlib.sha256).digest()


def builder_key_hash_key() -> bytes:
    """HMAC key of ``patient_tokens.token_hash`` for builder keys (#1386)."""
    override = os.environ.get(BUILDER_KEY_SECRET_ENV, "")
    if override.startswith(PINNED_KEY_PREFIX):
        return _decode_pinned(override)
    if override:
        return hmac.new(override.encode(), _BUILDER_KEY_HASH_PURPOSE, hashlib.sha256).digest()
    return derived_builder_key_hash_key()


# #1408 artifact registry (epic #1386): the optional source text of an
# artifact version is sealed AES-GCM with a key derived from the MANDATORY
# ``HOLDING_STORE_SECRET`` (never from the bearer, so not a BEARER_DERIVED_KEYS
# entry) with its own purpose string. Unset = a version without source can
# still be recorded; a source is refused (fail closed, never stored in clear).
_ARTIFACT_SOURCE_PURPOSE = b"oncofiles.artifact_source.v1"


def artifact_source_key() -> bytes:
    """32-byte AES-GCM key of ``artifact_versions.source_enc``."""
    return hmac.new(holding_store_key(), _ARTIFACT_SOURCE_PURPOSE, hashlib.sha256).digest()


# #1455 / #1456 direct-to-consumer genetics (personal use): the whole uploaded
# capture (rsIDs and genotypes included, maintainer decision 2026-12-16) is kept
# only AES-GCM sealed in ``genetic_test_snapshots.payload_enc``. The key derives
# from the MANDATORY ``HOLDING_STORE_SECRET`` (never from the bearer, so not a
# BEARER_DERIVED_KEYS entry) with its own purpose string. Unset = the import is
# off (fail closed, nothing is ever stored in clear).
_DTC_GENETICS_PAYLOAD_PURPOSE = b"oncofiles.dtc_genetics.payload_enc.v1"


def dtc_genetics_payload_key() -> bytes:
    """32-byte AES-GCM key of ``genetic_test_snapshots.payload_enc``."""
    return hmac.new(holding_store_key(), _DTC_GENETICS_PAYLOAD_PURPOSE, hashlib.sha256).digest()


# #1558 (epic #1552) chat statements: every free-text field of a statement an
# assistant saved (name_as_said, said_span, unit_as_said, dose, symptom) is
# sealed AES-GCM with a key derived from the MANDATORY ``HOLDING_STORE_SECRET``
# (never from the bearer, so not a BEARER_DERIVED_KEYS entry); the payload and
# content hashes (idempotency, dedupe) use a second key of their own purpose.
# Unset = nothing is stored (``storage_key_missing``, fail closed).
_CHAT_STATEMENT_PURPOSE = b"oncofiles.chat_statement.text_enc.v1"
_CHAT_STATEMENT_HASH_PURPOSE = b"oncofiles.chat_statement.hash.v1"


def chat_statement_key() -> bytes:
    """32-byte AES-GCM key of ``chat_statements.text_enc``."""
    return hmac.new(holding_store_key(), _CHAT_STATEMENT_PURPOSE, hashlib.sha256).digest()


def chat_statement_hash_key() -> bytes:
    """HMAC key of ``chat_statements.payload_hash`` / ``content_hash``."""
    return hmac.new(holding_store_key(), _CHAT_STATEMENT_HASH_PURPOSE, hashlib.sha256).digest()


# #1674 administrative events: name, words said and issuer are sealed AES-GCM,
# repeats found by a keyed hash; both keys from the MANDATORY
# ``HOLDING_STORE_SECRET`` (never the bearer). Unset = nothing is stored.
_ADMIN_EVENT_PURPOSE = b"oncofiles.admin_event.text_enc.v1"
_ADMIN_EVENT_HASH_PURPOSE = b"oncofiles.admin_event.hash.v1"


def admin_event_key() -> bytes:
    """32-byte AES-GCM key of ``admin_events.text_enc``."""
    return hmac.new(holding_store_key(), _ADMIN_EVENT_PURPOSE, hashlib.sha256).digest()


def admin_event_hash_key() -> bytes:
    """HMAC key of ``admin_events.payload_hash`` / ``content_hash``."""
    return hmac.new(holding_store_key(), _ADMIN_EVENT_HASH_PURPOSE, hashlib.sha256).digest()


# #1562 the confirmation card's step-up: the nonce the page passes to Google
# Identity Services binds the fresh ID token to ONE decision (session, record,
# statement, action, version, corrections, expiry). From the MANDATORY
# ``HOLDING_STORE_SECRET`` (never the bearer, so not a BEARER_DERIVED_KEYS
# entry); unset = no nonce, the card answers ``step_up_unavailable``.
_HEALTH_FACT_STEP_UP_PURPOSE = b"oncofiles.health_facts.step_up_nonce.v1"


def health_fact_step_up_key() -> bytes:
    """HMAC key of the confirmation card's step-up nonce."""
    return hmac.new(holding_store_key(), _HEALTH_FACT_STEP_UP_PURPOSE, hashlib.sha256).digest()


# #1618: root secrets (values we generate ourselves that keys are derived from
# or that authenticate a caller) must be at least ``ROOT_VALUE_MIN_CHARS``
# long. A ``hex:`` pin is 64 characters, so it always passes. Checked at
# startup (one ERROR per short env, names only) and reported on operator
# readiness as booleans and a count; never a value or a length.
ROOT_VALUE_MIN_CHARS = 32
# Plain literals on purpose: CodeQL treats a read of a variable named like a
# secret as sensitive data, and these names are logged (a test keeps them
# equal to the *_ENV constants).
ROOT_ENV_NAMES: tuple[str, ...] = (
    "MCP_BEARER_TOKEN",
    "HOLDING_STORE_SECRET",
    "INBOUND_JOBS_SECRET",
    "INBOUND_BREVO_TOKEN",
    "INBOUND_MIME_HMAC_SECRET",
    "SIGNAL_SECRET",
    "CHAT_HISTORY_SECRET",
    "BUILDER_KEY_SECRET",
    "INBOUND_ADDRESS_SECRET",
    "AUDIT_EMAIL_HASH_SECRET",
    "DASHBOARD_SESSION_SECRET",
    "OAUTH_STATE_SECRET",
    "MCP_CONSENT_SECRET",
)


def _root_value(env: str) -> str:
    if env == "MCP_BEARER_TOKEN":
        # config reads it (also from .env); read fresh so patches are honored
        return config.MCP_BEARER_TOKEN or ""
    return os.environ.get(env, "")


def _too_short(env: str) -> bool:
    value = _root_value(env)
    return bool(value) and len(value) < ROOT_VALUE_MIN_CHARS


def short_root_env_names() -> list[str]:
    """Env names (constants of ``ROOT_ENV_NAMES``) of root values that are set
    but shorter than the minimum. The value never leaves ``_too_short``."""
    names: list[str] = []
    for env in ROOT_ENV_NAMES:
        if _too_short(env):
            names.append(env)
    return names


def root_value_flags() -> dict[str, bool | int]:
    """Operator readiness: ``root_values_long_enough`` + ``short_root_value_count``."""
    short = short_root_env_names()
    return {"root_values_long_enough": not short, "short_root_value_count": len(short)}

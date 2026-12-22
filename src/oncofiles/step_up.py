"""Step-up for a decision on the dashboard's confirmation card (#1562, epic #1552).

A decision that changes what the record says (confirming, correcting or
dismissing a value an AI assistant saved) needs, for that ONE decision, a fresh
Google sign-in in this browser: a Google ID token the page obtains from Google
Identity Services (the sign-in's library and client id) right after the
server issued a nonce for exactly that decision.

What it proves, honestly: that a fresh Google sign-in of the session's own
account happened in this browser, after the server was asked about this one
decision. It raises the bar for a script or browser agent riding the session
(it must complete a Google sign-in, which normally needs a click in Google's
own window), but it does NOT prove a person is at the keyboard against
software that controls the whole browser.

Two steps:

1. :func:`make_nonce` (route ``POST /api/health-facts/step-up``): an HMAC
   (``secrets_keys.health_fact_step_up_key``, from ``HOLDING_STORE_SECRET``)
   over the session's tid, the patient, the statement, the action, the
   statement's stored version, the digest of the canonical corrections and an
   expiry at most :data:`MAX_AGE_S` ahead. The page passes it as ``nonce`` to
   ``google.accounts.id.initialize``; Google puts it into the ID token.
2. :func:`check` (route ``POST /api/health-facts/confirm``) accepts the token
   only when ALL hold:

   * a cheap shape check first (:func:`shape_ok`: three base64url segments,
     at most :data:`TOKEN_MAX_CHARS`), before any verifier thread;
   * it verifies locally with ``google_id_token.verify`` (#530);
   * ``email_verified`` is true and the e-mail equals the session's
     canonically (``email_identity.canonical_email``);
   * when the session carries a keyed Google ``sub`` hash (#1219), the token's
     ``sub`` hashes to the same value (``sharing.sub_hash``);
   * its ``iat`` is at most :data:`MAX_AGE_S` old (the verifier's clock skew
     allowed) and not from the future;
   * its ``nonce`` claim is present and equals the nonce recomputed from the
     ACTUAL confirm request (:func:`nonce_ok`), unexpired: so a sign-in
     credential (no nonce), a token for another decision, session or record,
     a token minted before the step-up was asked, or one obtained on another
     origin of our client id never passes;
   * neither the token nor its nonce was used before in this process (a
     digest kept until it could no longer pass the age check, bounded).

``/dashboard/verify`` refuses any credential with a ``nonce`` claim, so a
step-up token can never start a session. Codes: ``None`` (passed),
:data:`REQUIRED` (any refusal but the next), :data:`OTHER_ACCOUNT` (the ONE
case the card explains: a token that would pass for this very decision (fresh,
this decision's nonce) but belongs to another Google account than the
session's; nothing is consumed, so the same nonce still takes a token of the
right account within its lifetime), :data:`UNAVAILABLE` (Google's
certificates or our key missing). The other account's address is never
returned or logged. The token and the nonce are never logged.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import threading
import time
from collections import OrderedDict

from oncofiles import google_id_token
from oncofiles.email_identity import canonical_email

logger = logging.getLogger(__name__)

MAX_AGE_S = 300
TOKEN_MAX_CHARS = 4096
USED_CAP = 10_000
NONCE_VERSION = "v1"
REQUIRED = "step_up_required"
OTHER_ACCOUNT = "step_up_other_account"
UNAVAILABLE = "step_up_unavailable"

_SHAPE = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")
_used: OrderedDict[str, float] = OrderedDict()  # digest -> forget after (epoch s)
_used_lock = threading.Lock()


class KeyUnavailableError(RuntimeError):
    """The nonce key cannot be derived (``HOLDING_STORE_SECRET`` unset)."""


def shape_ok(credential) -> bool:
    return (
        isinstance(credential, str)
        and 0 < len(credential) <= TOKEN_MAX_CHARS
        and _SHAPE.fullmatch(credential) is not None
    )


def corrections_digest(corrections: dict | None) -> str:
    """sha256 of the canonical corrections (non-empty stripped strings, sorted)."""
    clean = {k: v.strip() for k, v in sorted((corrections or {}).items()) if (v or "").strip()}
    raw = json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _key() -> bytes:
    from oncofiles.secrets_keys import HoldingStoreSecretMissingError, health_fact_step_up_key

    try:
        return health_fact_step_up_key()
    except HoldingStoreSecretMissingError as exc:
        raise KeyUnavailableError("step-up key unavailable") from exc


def _mac(binding: tuple, exp: int) -> str:
    msg = "|".join([NONCE_VERSION, *(str(x) for x in binding), str(exp)])
    return hmac.new(_key(), msg.encode("utf-8"), hashlib.sha256).hexdigest()


def make_nonce(binding: tuple, *, now: float | None = None) -> str:
    """The nonce of one decision: ``v1.<expiry>.<hmac>``. ``binding`` =
    (session tid, patient id, statement id, action, version, corrections
    digest). Raises :class:`KeyUnavailableError` without the key."""
    t = time.time() if now is None else now
    exp = int(t) + MAX_AGE_S
    return f"{NONCE_VERSION}.{exp}.{_mac(binding, exp)}"


def nonce_ok(claimed, binding: tuple, *, now: float) -> bool:
    """The claimed nonce was issued for exactly this binding and is unexpired."""
    if not isinstance(claimed, str) or len(claimed) > 200:
        return False
    parts = claimed.split(".")
    if len(parts) != 3 or parts[0] != NONCE_VERSION or not parts[1].isdigit():
        return False
    exp = int(parts[1])
    if exp < now or exp - now > MAX_AGE_S + google_id_token.CLOCK_SKEW_S:
        return False
    return hmac.compare_digest(parts[2], _mac(binding, exp))


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()


def _prune(now: float) -> None:
    while _used:
        _key_, until = next(iter(_used.items()))
        if until > now and len(_used) <= USED_CAP:
            break
        _used.popitem(last=False)


def _claim(digests: list[str], now: float) -> bool:
    """Mark every digest used; False (nothing marked) when one was used already."""
    with _used_lock:
        _prune(now)
        if any(d in _used for d in digests):
            return False
        for d in digests:
            _used[d] = now + MAX_AGE_S + 2 * google_id_token.CLOCK_SKEW_S
        return True


def reset_for_tests() -> None:
    with _used_lock:
        _used.clear()


def check(
    credential,
    session_email: str | None,
    client_id: str,
    *,
    binding: tuple,
    session_sub_hash: str | None = None,
    now: float | None = None,
):
    """The step-up code of *credential* for this decision (``None`` = passed).
    Blocking (the verifier may fetch certificates): call it in a worker thread."""
    if not shape_ok(credential) or not session_email or not client_id:
        return REQUIRED
    verified = google_id_token.verify(credential, client_id)
    if verified.code == "unavailable":
        return UNAVAILABLE
    claims = verified.claims
    if claims is None:
        return REQUIRED
    if claims.get("email_verified") not in (True, "true"):
        logger.info("step-up refused (email_not_verified)")
        return REQUIRED
    mine = canonical_email(session_email)
    if not mine:
        return REQUIRED
    other_account = canonical_email(str(claims.get("email") or "")) != mine
    if other_account:
        logger.info("step-up refused (other_account)")
    elif session_sub_hash:
        from oncofiles import sharing

        if sharing.sub_hash(claims.get("sub")) != session_sub_hash:
            logger.info("step-up refused (other_sub)")
            return REQUIRED
    iat = claims.get("iat")
    if isinstance(iat, bool) or not isinstance(iat, int | float):
        if not other_account:
            logger.info("step-up refused (no_iat)")
        return REQUIRED
    t = time.time() if now is None else now
    skew = google_id_token.CLOCK_SKEW_S
    if iat > t + skew or t - iat > MAX_AGE_S + skew:
        if not other_account:
            logger.info("step-up refused (stale)")
        return REQUIRED
    claimed = claims.get("nonce")
    try:
        if not nonce_ok(claimed, binding, now=t):
            if not other_account:
                logger.info("step-up refused (nonce)")
            return REQUIRED
    except KeyUnavailableError:
        return UNAVAILABLE
    if other_account:
        # A fresh sign-in for exactly this decision, with another account: the
        # one refusal the card can explain. Nothing is marked used.
        return OTHER_ACCOUNT
    if not _claim([_digest(credential), "n:" + _digest(str(claimed))], t):
        logger.info("step-up refused (reused)")
        return REQUIRED
    return None

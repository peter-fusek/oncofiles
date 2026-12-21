"""Step-up for a person's decision on the dashboard (#1562, epic #1552).

A browser agent can operate the dashboard as the signed-in person, so a
decision that changes what the record says (confirming, correcting or
dismissing a value an assistant saved) needs a FRESH proof that the person is
at the keyboard: a Google ID token the page just obtained from Google Identity
Services (the same library and client id as the sign-in), sent with the one
request it authorises.

:func:`check` accepts it only when ALL hold:

* it verifies locally with ``google_id_token.verify`` (#530: signature against
  Google's certificates, issuer, audience = our OAuth client id, expiry);
* ``email_verified`` is true;
* its ``iat`` is at most :data:`MAX_AGE_S` (five minutes) old, with the same
  clock skew the verifier allows (``google_id_token.CLOCK_SKEW_S``), and not
  from the future beyond it;
* its e-mail equals the session's e-mail canonically
  (``email_identity.canonical_email``);
* it was never used before in this process (one token = one decision; a
  digest of the token is kept until it could no longer pass the age check, in
  a bounded map; across a rolling deploy the age check still limits reuse to
  five minutes).

The answer is a code: ``None`` (passed), :data:`REQUIRED` (any refusal: the
page asks again) or :data:`UNAVAILABLE` (Google's certificates could not be
fetched). The token is never logged; logs carry the code only.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections import OrderedDict

from oncofiles import google_id_token
from oncofiles.email_identity import canonical_email

logger = logging.getLogger(__name__)

MAX_AGE_S = 300
TOKEN_MAX_CHARS = 4096
USED_CAP = 10_000
REQUIRED = "step_up_required"
UNAVAILABLE = "step_up_unavailable"

_used: OrderedDict[str, float] = OrderedDict()  # token digest -> forget after (epoch s)
_used_lock = threading.Lock()


def _digest(credential: str) -> str:
    return hashlib.sha256(credential.encode("utf-8", "replace")).hexdigest()


def _prune(now: float) -> None:
    while _used:
        key, until = next(iter(_used.items()))
        if until > now and len(_used) <= USED_CAP:
            break
        _used.popitem(last=False)


def _claim(digest: str, now: float) -> bool:
    """Mark the token used; False when it was used already."""
    with _used_lock:
        _prune(now)
        if digest in _used:
            return False
        _used[digest] = now + MAX_AGE_S + 2 * google_id_token.CLOCK_SKEW_S
        return True


def reset_for_tests() -> None:
    with _used_lock:
        _used.clear()


def check(credential, session_email: str | None, client_id: str, *, now: float | None = None):
    """The step-up code of *credential* for the signed-in *session_email*
    (``None`` = passed). Blocking (the verifier may fetch certificates): call
    it in a worker thread."""
    if not isinstance(credential, str) or not credential or len(credential) > TOKEN_MAX_CHARS:
        return REQUIRED
    if not session_email or not client_id:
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
    iat = claims.get("iat")
    if isinstance(iat, bool) or not isinstance(iat, int | float):
        logger.info("step-up refused (no_iat)")
        return REQUIRED
    t = time.time() if now is None else now
    skew = google_id_token.CLOCK_SKEW_S
    if iat > t + skew or t - iat > MAX_AGE_S + skew:
        logger.info("step-up refused (stale)")
        return REQUIRED
    mine = canonical_email(session_email)
    if not mine or canonical_email(str(claims.get("email") or "")) != mine:
        logger.info("step-up refused (other_account)")
        return REQUIRED
    if not _claim(_digest(credential), t):
        logger.info("step-up refused (reused)")
        return REQUIRED
    return None

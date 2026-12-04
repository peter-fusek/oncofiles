"""Local verification of the dashboard's Google ID token (#530).

``/dashboard/verify`` used to ask Google's ``tokeninfo`` endpoint about every
credential. Now the JWT is checked here with google-auth
(``google.oauth2.id_token.verify_oauth2_token``): RS256 signature against
Google's published certificates, issuer ``accounts.google.com`` (with or
without ``https://``), audience = our OAuth client id, expiry (a small clock
skew allowed). google-auth fetches the certificates over its requests
transport with its default behaviour; nothing else leaves the process.

``verify`` returns a code instead of raising, so the route keeps its old error
shapes: ``invalid`` (401 ``invalid Google token``), ``audience`` (401
``invalid token audience``), ``unavailable`` (500 ``token verification
failed``, the certificates could not be fetched).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from google.auth import exceptions as google_exceptions
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token

logger = logging.getLogger(__name__)

CLOCK_SKEW_S = 10
ISSUERS = frozenset({"accounts.google.com", "https://accounts.google.com"})


@dataclass(frozen=True)
class Verified:
    """Outcome of one verification: ``claims`` on success, else an error ``code``."""

    claims: dict | None = None
    code: str = ""


def verify(credential: str, client_id: str) -> Verified:
    """Verify *credential* (a Google ID token JWT) for *client_id*. Blocking (cert fetch)."""
    if not credential or not client_id:
        return Verified(code="invalid")
    try:
        claims = id_token.verify_oauth2_token(
            credential,
            google_requests.Request(),
            audience=client_id,
            clock_skew_in_seconds=CLOCK_SKEW_S,
        )
    except google_exceptions.TransportError as exc:
        logger.warning("Google ID token: certificates unavailable (%s)", type(exc).__name__)
        return Verified(code="unavailable")
    except ValueError as exc:
        # google-auth raises ValueError (and its subclasses) for a bad signature,
        # an expired token, a wrong audience, a malformed JWT.
        code = "audience" if "audience" in str(exc).lower() else "invalid"
        logger.warning("Google ID token rejected (%s)", code)
        return Verified(code=code)
    except google_exceptions.GoogleAuthError:
        # The library's wrong-issuer error is a plain GoogleAuthError.
        logger.warning("Google ID token rejected (issuer)")
        return Verified(code="invalid")
    except Exception as exc:  # never let a library surprise become a sign-in
        logger.warning("Google ID token verification failed (%s)", type(exc).__name__)
        return Verified(code="unavailable")
    if not isinstance(claims, dict):
        return Verified(code="invalid")
    # Belt and braces: the library checks both, a refactor must not lose them.
    if claims.get("iss") not in ISSUERS:
        logger.warning("Google ID token rejected (issuer)")
        return Verified(code="invalid")
    if claims.get("aud") != client_id:
        logger.warning("Google ID token rejected (audience)")
        return Verified(code="audience")
    return Verified(claims=claims)

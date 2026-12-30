"""The name of the dashboard session cookie (#1618), in one place.

``__Host-`` makes the browser itself enforce that the cookie is Secure, has
``Path=/`` and no ``Domain``, so a sibling host can neither read nor plant it.

A session lives one day. Sessions from before the rename keep their old cookie
until :data:`LEGACY_UNTIL`, so a deploy signs nobody out; from then on the old
name is ignored and :data:`LEGACY_NAME` can go. The new cookie always wins, also
when it does not verify: a planted old one never replaces it. Stdlib only.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from urllib.parse import unquote

NAME = "__Host-oncofiles_session"
LEGACY_NAME = "oncofiles_session"
LEGACY_UNTIL = datetime(2027, 1, 15, tzinfo=UTC)


def _now() -> datetime:
    return datetime.now(UTC)


def token(cookies: Mapping[str, str]) -> str:
    """The session token of a parsed cookie jar, percent-decoded (#495: it is
    written percent-encoded), or ``""``."""
    raw = cookies.get(NAME)
    if raw is None and _now() < LEGACY_UNTIL:
        raw = cookies.get(LEGACY_NAME)
    return unquote(raw.strip()) if isinstance(raw, str) else ""


def parse(headers: Iterable[str]) -> dict[str, str]:
    """``Cookie`` header values → the FIRST value of each session cookie name.
    Other cookies are left out."""
    found: dict[str, str] = {}
    for header in headers:
        for pair in header.split(";"):
            name, sep, value = pair.strip().partition("=")
            if sep and name in (NAME, LEGACY_NAME):
                found.setdefault(name, value)
    return found

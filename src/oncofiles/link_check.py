"""One rule for a web link an assistant stores (#1618).

A stored link is shown to a person later, so its host must be readable and be
the real target: an absolute http(s) URL with a host name, no credentials
(``https://bank.example@other.example`` leads to ``other.example``), no
whitespace, control characters or backslashes. Stdlib only.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_HOST_RE = re.compile(
    r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$"
)
HTTPS = ("https",)
WEB = ("https", "http")


def problem(value: str, *, schemes: tuple[str, ...] = HTTPS) -> str | None:
    """Why ``value`` is no acceptable link (English, never the value), or None."""
    if _CONTROL_RE.search(value) or any(c.isspace() for c in value) or "\\" in value:
        return "no spaces, control characters or backslashes in the link"
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return "not a link"
    if parts.scheme not in schemes or not parts.hostname:
        return f"an {schemes[0]} link is required" if len(schemes) == 1 else "http(s) URL expected"
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return "no credentials in the link"
    if not _HOST_RE.fullmatch(parts.hostname) or port == 0:
        return "no valid host name in the link"
    return None

"""Hash-based ``script-src`` for the landing, legal and demo pages (#1027).

The public HTML policy (``server._PUBLIC_HTML_CSP``) allows inline scripts
with ``'unsafe-inline'``. On the pages listed in ``HASHED_PATHS`` that is
replaced by the ``'sha256-…'`` hash of every inline ``<script>`` block of the
EXACT HTML the response carries, computed from that HTML (never a hand-kept
constant), so a changed block can never run without its hash nor silently
lose it:

* the route computes the policy from the HTML it returns and sets the header
  itself (``SecurityHeadersMiddleware`` leaves a route's own CSP alone);
* ``site_lang.SiteLangMiddleware`` (Zdravomat) re-renders some pages; for a
  path in ``HASHED_PATHS`` it recomputes the hashes from the rendered body.

Inline event-handler attributes stay blocked (a hash never allows one without
``'unsafe-hashes'``); the pages use the data-action dispatcher. Analytics after
consent are unaffected: ``consent.js`` is same-origin and injects
``gtag/js`` as an external script from the allowlisted Google host, with no
inline script of its own.

Fail closed: an inline block without ``src`` is hashed unless it is a known
data block (JSON-LD / JSON), which a browser never executes; hashing a block
the browser would not run is harmless, missing one is not. Stdlib only, no
oncofiles import.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import re

# Pages served with the hashed policy (route path after any Zdravomat rewrite).
HASHED_PATHS: frozenset[str] = frozenset(
    {"/", "/privacy", "/terms", "/sk/privacy", "/sk/terms", "/demo"}
    # landing-v2: the subpages of the shared shell (site_lang.PAGES keys
    # start, how_it_works, ask, use_cases, your_data, faq, about), both paths
    | {
        "/start",
        "/zacat",
        "/how-it-works",
        "/ako-to-funguje",
        "/ask",
        "/pytajte-sa",
        "/use-cases",
        "/pouzitie",
        "/your-data",
        "/vase-udaje",
        "/faq",
        "/otazky",
        "/about",
        "/o-nas",
    }
    # #1645: the topic pages and the one-language pages (site_pages.render_article)
    | {
        "/oncoteam",
        "/oncology",
        "/onkologia",
        "/eu",
        "/sk",
        "/guides/ezk",
        "/navody/ezk",
        "/docs/builders",
        "/dokumentacia/pre-tvorcov",
        "/changelog",
        "/novinky",
        "/use-cases/movement-atlas",
        "/pouzitie/pohybovy-atlas",
    }
)

# Script types a browser never executes (data blocks).
DATA_TYPES: frozenset[str] = frozenset({"application/ld+json", "application/json"})

# The end tag as an HTML parser reads it: "</script", then ">" or whitespace or
# "/" followed by anything up to ">" ("</script >", "</script\t\n bar>").
_SCRIPT_RE = re.compile(
    r"<script\b([^>]*)>(.*?)</script(?:[\s/][^>]*)?>", re.IGNORECASE | re.DOTALL
)
_SRC_ATTR_RE = re.compile(r"(?:^|\s)src\s*=", re.IGNORECASE)
_TYPE_ATTR_RE = re.compile(r"""(?:^|\s)type\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""", re.I)


def _is_executable_inline(attrs: str) -> bool:
    if _SRC_ATTR_RE.search(attrs):
        return False
    m = _TYPE_ATTR_RE.search(attrs)
    if m is None:
        return True
    value = next(g for g in m.groups() if g is not None)
    return value.strip().lower() not in DATA_TYPES


def script_hash(text: str) -> str:
    """The CSP source for one inline block: sha256 of its UTF-8 text."""
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return "'sha256-" + base64.b64encode(digest).decode("ascii") + "'"


def inline_script_hashes(html: str) -> list[str]:
    """Hashes of every inline (executable) ``<script>`` block, in page order,
    without repeats."""
    out: list[str] = []
    for m in _SCRIPT_RE.finditer(html):
        if not _is_executable_inline(m.group(1)):
            continue
        h = script_hash(m.group(2))
        if h not in out:
            out.append(h)
    return out


@functools.lru_cache(maxsize=32)
def with_script_hashes(policy: str, html: str) -> str:
    """``policy`` with its ``script-src`` rebuilt for ``html``: no
    ``'unsafe-inline'``, the old ``'sha256-…'`` sources dropped and the hashes
    of ``html``'s inline blocks added after ``'self'``. Idempotent; every other
    directive is kept byte for byte. A policy without ``script-src`` is
    returned unchanged."""
    hashes = inline_script_hashes(html)
    parts = policy.split(";")
    for i, part in enumerate(parts):
        tokens = part.split()
        if not tokens or tokens[0].lower() != "script-src":
            continue
        kept = [
            t
            for t in tokens[1:]
            if t.lower() != "'unsafe-inline'" and not t.lower().startswith("'sha256-")
        ]
        at = kept.index("'self'") + 1 if "'self'" in kept else 0
        kept[at:at] = hashes
        lead = part[: len(part) - len(part.lstrip())]
        parts[i] = lead + " ".join(["script-src", *kept])
        return ";".join(parts)
    return policy

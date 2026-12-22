"""What ``initialize`` says about the server: version, website, icons (#1256).

The connector directories read ``serverInfo`` (``name``, ``version``,
``websiteUrl``, ``icons``) and fetch the icons from outside, so:

* ``version`` is the app version (``config.VERSION``, the same as ``/health``),
  never the library's;
* ``websiteUrl`` and the icon URLs are absolute and name the host the client
  connected to: ``oncofiles.com`` for Oncofiles, the Slovak site for
  Zdravomat (``sk_connector`` swaps them per request);
* the icon routes (:data:`SERVER_ICON_PATHS`) answer with
  ``Cross-Origin-Resource-Policy: cross-origin`` (``SecurityHeadersMiddleware``),
  so a directory page on another origin can show them. No other route gets it.

The same two English icons are listed in the registry entry ``server.json``
(lock: ``tests/test_1256_server_info.py``).
"""

from __future__ import annotations

from mcp.types import Icon

# path, mime type, sizes
EN_ICONS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("/icon-256.png", "image/png", ("256x256",)),
    ("/favicon.svg", "image/svg+xml", ("any",)),
)
# The Zdravomat mark (served by site_lang only while the Slovak site is on).
SK_SVG_ICON = "/favicon-sk.svg"

SERVER_ICON_PATHS: frozenset[str] = frozenset({p for p, _m, _s in EN_ICONS} | {SK_SVG_ICON})


def icons(base: str, *, sk: bool = False) -> list[Icon]:
    """Absolute icon list for ``base`` (``scheme://host``)."""
    out = []
    for path, mime, sizes in EN_ICONS:
        if sk and path == "/favicon.svg":
            from oncofiles import site_lang

            if site_lang.favicon_sk_exists():
                path = SK_SVG_ICON
        out.append(Icon(src=base + path, mime_type=mime, sizes=list(sizes)))
    return out


def icon_dicts(base: str, *, sk: bool = False) -> list[dict]:
    """:func:`icons` as the wire dump (the ``serverInfo`` ``_meta`` stamp)."""
    return [i.model_dump(by_alias=True, mode="json", exclude_none=True) for i in icons(base, sk=sk)]


def en_base() -> str:
    from oncofiles import site_lang

    return site_lang.en_base()


def version() -> str:
    from oncofiles import config

    return config.VERSION

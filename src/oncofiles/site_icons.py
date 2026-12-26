"""Icons and the web app manifest of the two brands (#1645, U-095).

One address, two marks: on the Slovak host ``/favicon.ico``,
``/apple-touch-icon.png`` and ``/icon-*.png`` answer with the Zdravomat mark,
elsewhere with the Oncofiles one. The ``-sk`` names exist for the dashboard's
manifest: the dashboard lives on oncofiles.com in both languages, so there the
host does not tell the brand. Files are rendered by ``scripts/site_icons``.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

_PKG = Path(__file__).parent
THEME = "#000059"

# Fixed allowlist: served name -> media type (no path reaches the file system
# otherwise). Every name has a Slovak twin ``<stem>-sk.<ext>``.
ICONS = {
    "favicon.ico": "image/x-icon",
    "apple-touch-icon.png": "image/png",
    "icon-192.png": "image/png",
    "icon-256.png": "image/png",
    "icon-512.png": "image/png",
}


@lru_cache(maxsize=16)
def _read(name: str) -> bytes:
    return (_PKG / name).read_bytes()


def _sk_name(name: str) -> str:
    stem, _, ext = name.rpartition(".")
    return f"{stem}-sk.{ext}"


def icon(request: Request, name: str, *, sk: bool | None = None) -> Response:
    """The icon ``name`` of the site the request came to (``sk`` forces it)."""
    from oncofiles import sk_connector

    media_type = ICONS[name]
    if sk or (sk is None and sk_connector.scope_is_sk(request.scope)):
        name = _sk_name(name)
    return Response(
        _read(name), media_type=media_type, headers={"Cache-Control": "public, max-age=86400"}
    )


def manifest(request: Request) -> JSONResponse:
    """The dashboard's manifest in the page's language (``?lang=sk``)."""
    from oncofiles import sk_connector

    sk = request.query_params.get("lang") == "sk" or sk_connector.scope_is_sk(request.scope)
    name, tail = ("Zdravomat", "-sk") if sk else ("Oncofiles", "")
    pngs = [
        {
            "src": f"/icon-{size}{tail}.png",
            "sizes": f"{size}x{size}",
            "type": "image/png",
            "purpose": purpose,
        }
        for size in (192, 512)
        for purpose in ("any", "maskable")
    ]
    return JSONResponse(
        {
            "name": name,
            "short_name": name,
            "lang": "sk" if sk else "en",
            "start_url": "/dashboard?lang=sk" if sk else "/dashboard",
            "display": "standalone",
            "background_color": THEME,
            "theme_color": THEME,
            "icons": pngs,
        }
    )

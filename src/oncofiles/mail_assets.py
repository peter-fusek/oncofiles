"""Pictures of the lifecycle e-mails, served from our own domain.

A fixed allowlist (like the atlas assets): JPEG crops of our own public pages
(the landing's Drive mock, values with their source page, the chat example,
the dashboard sign-in) and of the ``/demo`` dashboard chat answering one
scripted question (citation chips, disclaimer), rendered by ``scripts/mail_images/render.py``. They
show the INVENTED demo patient only, never a real document.

URL rule (:func:`url`): the same URL for every recipient, no query string, no
tracking: ``{site}/mail-assets/<name>`` where the site is the Slovak site
(``SK_SITE_URL``) for a Slovak mail while it is set, else ``EN_SITE_URL``.
``GET /mail-assets/<name>`` answers 404 for any name outside the allowlist.
"""

from __future__ import annotations

from pathlib import Path

DIR = Path(__file__).parent / "mail_images"
STEPS = ("step-signin", "step-folder", "step-values", "step-chat", "step-ask")
MAIL_IMAGES: frozenset[str] = frozenset(f"{s}-{lang}.jpg" for s in STEPS for lang in ("sk", "en"))
WIDTH = 520  # px, every picture
ROUTE = "/mail-assets/"


def name(step: str, lang: str) -> str:
    lang = "sk" if lang == "sk" else "en"
    out = f"{step}-{lang}.jpg"
    if out not in MAIL_IMAGES:
        raise ValueError(f"not a mail image: {out!r}")
    return out


def url(step: str, lang: str) -> str:
    from oncofiles import site_lang

    base = site_lang.sk_base() if lang == "sk" and site_lang.enabled() else site_lang.en_base()
    return base + ROUTE + name(step, lang)


def asset_response(filename: str):
    from starlette.responses import FileResponse, Response

    if filename not in MAIL_IMAGES:
        return Response("not found", status_code=404)
    path = DIR / filename
    if not path.is_file():
        return Response("not found", status_code=404)
    return FileResponse(
        path,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=604800", "X-Content-Type-Options": "nosniff"},
    )

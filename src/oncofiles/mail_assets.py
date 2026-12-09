"""Pictures of the lifecycle e-mails, served from our own domain.

The header wordmark (``logo-<lang>.png``, white Outfit with the coral dot on
navy, #1262) and the welcome's step pictures.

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
STEP_IMAGES: frozenset[str] = frozenset(f"{s}-{lang}.jpg" for s in STEPS for lang in ("sk", "en"))
# the header wordmarks (#1262 phase 2), drawn at twice LOGO_SIZE by
# scripts/mail_images/wordmark.py; the size is what the mail shows (CSS px)
LOGO_SIZE = {"sk": (148, 36), "en": (124, 36)}
LOGO_IMAGES: frozenset[str] = frozenset(f"logo-{lang}.png" for lang in LOGO_SIZE)
MAIL_IMAGES: frozenset[str] = STEP_IMAGES | LOGO_IMAGES
MEDIA_TYPES = {"jpg": "image/jpeg", "png": "image/png"}
WIDTH = 520  # px, every picture
ROUTE = "/mail-assets/"


def name(step: str, lang: str) -> str:
    lang = "sk" if lang == "sk" else "en"
    out = f"{step}-{lang}.jpg"
    if out not in STEP_IMAGES:
        raise ValueError(f"not a mail image: {out!r}")
    return out


def _base(lang: str) -> str:
    from oncofiles import site_lang

    return site_lang.sk_base() if lang == "sk" and site_lang.enabled() else site_lang.en_base()


def logo(lang: str) -> tuple[str, int, int]:
    """(URL, width, height) of the header wordmark of a mail in ``lang``."""
    lang = "sk" if lang == "sk" else "en"
    width, height = LOGO_SIZE[lang]
    return f"{_base(lang)}{ROUTE}logo-{lang}.png", width, height


def url(step: str, lang: str) -> str:
    return _base(lang) + ROUTE + name(step, lang)


def asset_response(filename: str):
    from starlette.responses import FileResponse, Response

    if filename not in MAIL_IMAGES:
        return Response("not found", status_code=404)
    path = DIR / filename
    if not path.is_file():
        return Response("not found", status_code=404)
    return FileResponse(
        path,
        media_type=MEDIA_TYPES[filename.rpartition(".")[2]],
        headers={"Cache-Control": "public, max-age=604800", "X-Content-Type-Options": "nosniff"},
    )

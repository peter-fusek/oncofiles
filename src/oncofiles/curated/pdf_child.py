"""PDF / image work in a short-lived child process (security review
2026-12-15).

PyMuPDF holds the GIL for a whole ``get_pixmap`` / ``get_text``: one crafted
page (hundreds of thousands of vector paths) froze the server's event loop for
over a minute, so ``/health`` failed, Coolify restarted the container and the
file was read again (a crash loop). Every MuPDF call of ingest, the holding
reader, the thumbnail fallback and the quarantine preview now runs here,
behind a wall-clock timeout and resource limits; the server only waits on a
pipe.

Protocol: ``python -m oncofiles.curated.pdf_child`` reads ONE JSON header line
(``{"op": "layer" | "render" | "image" | "thumb", ...}``) and then the file bytes on stdin, and
writes ONE JSON object on stdout. The child gets no secret (``child_env``:
PATH / HOME / LANG only), never touches the DB, Drive or the network.

Parent side: ``run(op, content, **params)`` → the decoded result, or raises
``IsolatedRenderError`` with a code: ``timeout`` | ``killed`` | ``failed`` |
``bad_output`` | the child's own refusal code (``too_many_pages``, …).
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import resource
import subprocess
import sys

TIMEOUT_S = 180  # one document: up to MAX_VISION_PAGES renders + the text layer
THUMB_TIMEOUT_S = 20
MEMORY_LIMIT_BYTES = 3 * 1024 * 1024 * 1024  # RLIMIT_AS of the child (Linux)
MAX_PDF_PAGES = 300  # the text layer of more pages is never walked
ENV_ALLOW = ("PATH", "HOME", "LANG", "LC_ALL", "PYTHONPATH", "VIRTUAL_ENV", "TMPDIR")
# Tests (and a rollback) run the same functions in-process: ``off``.
ISOLATION_ENV = "PDF_RENDER_ISOLATION"


class IsolatedRenderError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def enabled() -> bool:
    """On unless ``PDF_RENDER_ISOLATION=off`` (tests, rollback)."""
    return os.environ.get(ISOLATION_ENV, "") != "off"


def child_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k in ENV_ALLOW}


def run(op: str, content: bytes, *, timeout: float | None = None, **params) -> dict:
    """Run ``op`` on ``content`` in the child; the decoded JSON answer."""
    header = json.dumps({"op": op, **params}).encode() + b"\n"
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "oncofiles.curated.pdf_child"],
            input=header + content,
            capture_output=True,
            env=child_env(),
            check=False,
            timeout=timeout or (THUMB_TIMEOUT_S if op == "thumb" else TIMEOUT_S),
        )
    except subprocess.TimeoutExpired:
        raise IsolatedRenderError("timeout") from None
    except OSError:
        raise IsolatedRenderError("failed") from None
    if proc.returncode < 0:
        raise IsolatedRenderError("killed")  # a signal: memory / CPU limit
    try:
        out = json.loads(proc.stdout or b"{}")
    except ValueError:
        raise IsolatedRenderError("bad_output") from None
    if proc.returncode != 0 or not isinstance(out, dict):
        raise IsolatedRenderError("failed")
    if out.get("error"):
        raise IsolatedRenderError(str(out["error"])[:40])
    return out


# ── child side ──────────────────────────────────────────────────────────────


def _limits() -> None:
    # macOS does not enforce RLIMIT_AS; the parent's timeout still holds there
    with contextlib.suppress(ValueError, OSError):
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT_BYTES, MEMORY_LIMIT_BYTES))
    cpu = int(TIMEOUT_S) + 5
    with contextlib.suppress(ValueError, OSError):
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _page_count_refusal(content: bytes) -> dict | None:
    import pymupdf

    with pymupdf.open(stream=content, filetype="pdf") as doc:
        if doc.page_count > MAX_PDF_PAGES:
            return {"error": "too_many_pages", "pages": doc.page_count}
    return None


def _layer(content: bytes) -> dict:
    """The PDF's text layer (``extract.pdf_text_layer``), never more than
    ``MAX_PDF_PAGES`` pages walked."""
    from oncofiles.curated import extract

    refusal = _page_count_refusal(content)
    if refusal:
        return refusal
    layer = extract.pdf_text_layer(content)
    return {"pages": layer.pages, "born_digital": layer.born_digital}


def _render(content: bytes) -> dict:
    """The rendered pages + rotation hints + blank flags (the in-process
    functions of ``extract``)."""
    from oncofiles.curated import extract

    refusal = _page_count_refusal(content)
    if refusal:
        return refusal
    pngs = extract._render_pdf_pages(content)
    out: dict = {"pngs": [_b64(p) for p in pngs]}
    if pngs:
        hints = extract._pdf_hints(content)
        out["hints"] = [None if h is None else [h.rotation, h.source, h.local] for h in hints]
        out["blanks"] = extract._pdf_blanks(content)
    return out


def _image(content: bytes, ext: str) -> dict:
    from oncofiles.curated import extract

    png = extract._render_image(content, ext)
    hint = extract._image_hint(content, ext, png)
    return {
        "png": _b64(png),
        "hint": None if hint is None else [hint.rotation, hint.source, hint.local],
    }


def _thumb(content: bytes, mime: str, width_px: int) -> dict:
    from oncofiles import doc_thumbnails

    image = doc_thumbnails.render_first_page_inprocess(content, mime, width_px)
    return {"jpeg": _b64(image) if image else None}


def main() -> int:
    _limits()
    data = sys.stdin.buffer.read()
    nl = data.find(b"\n")
    if nl < 0:
        sys.stdout.write(json.dumps({"error": "no_header"}))
        return 2
    header = json.loads(data[:nl])
    content = data[nl + 1 :]
    op = header.get("op")
    try:
        if op == "layer":
            out = _layer(content)
        elif op == "render":
            out = _render(content)
        elif op == "image":
            out = _image(content, str(header.get("ext") or ""))
        elif op == "thumb":
            out = _thumb(content, str(header.get("mime") or ""), int(header.get("width") or 320))
        else:
            out = {"error": "unknown_op"}
    except MemoryError:
        out = {"error": "memory"}
    except Exception as exc:  # noqa: BLE001 - the parent maps it to a code
        out = {"error": f"render_{type(exc).__name__}"[:40]}
    sys.stdout.write(json.dumps(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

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
(``{"op": "layer" | "render" | "image" | "thumb" | "count" | "cut" | "text" |
"jpegs" | "shrink", ...}``) and then the file bytes on stdin, and writes ONE
JSON object on stdout, never more than the output cap (the child answers
``output_too_large`` instead, and the parent stops reading at the same cap).
The child gets no secret (``child_env``: PATH / HOME / LANG only), never
touches the DB, Drive or the network.

Memory: the child's address-space limit and the output cap are derived from
the container's cgroup memory limit at call time (``limits``): the child may
use about half of it, one answer about a twelfth. Rendered pages come back in
several answers (``render``, ``page_jpegs``: each child call renders pages
until ``page_budget`` bytes and says where to go on), so a normal long scan
never meets the output cap; ``output_too_large`` is left for a single
abnormal page.

Parent side: ``run(op, content, **params)`` → the decoded result, or raises
``IsolatedRenderError`` with a code: ``timeout`` | ``killed`` | ``failed`` |
``bad_output`` | ``output_too_large`` | the child's own refusal code
(``too_many_pages``, …).

The helpers below ``call`` (``page_count``, ``cut``, ``page_texts``,
``page_jpegs``, ``shrink_jpeg``) are what the other readers of user files use
(the holding reader, the document view helpers, the legacy OCR path): the
child when isolation is on, the same function in-process only with
``PDF_RENDER_ISOLATION=off``. No other module opens a user file with MuPDF
(lock: ``tests/test_pdf_isolation_lock.py``).
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import resource
import subprocess
import sys
import threading

TIMEOUT_S = 180  # one document: up to MAX_VISION_PAGES renders + the text layer
THUMB_TIMEOUT_S = 20
MAX_PDF_PAGES = 300  # the text layer of more pages is never walked
_MIB = 1024 * 1024
# RLIMIT_AS of the child (enforced on Linux; macOS refuses the call). It counts
# VIRTUAL memory: the interpreter with MuPDF and the extract module mapped is
# a few hundred MiB before any page is rendered, so the limit never goes below
# the floor (tests/test_pdf_child_limits.py measures the real minimum on Linux).
AS_LIMIT_MAX = 3 * 1024 * _MIB
AS_LIMIT_FLOOR = 768 * _MIB
AS_LIMIT_SHARE = 0.5  # of the container's memory limit
AS_LIMIT_DEFAULT = 1536 * _MIB  # no cgroup limit readable
# One answer of the child (the JSON on stdout, base64 included): the child
# refuses to write more and the parent stops reading there.
OUTPUT_MAX = 384 * _MIB
OUTPUT_FLOOR = 32 * _MIB
OUTPUT_DIVISOR = 12  # of the container's memory limit
OUTPUT_DEFAULT = 160 * _MIB  # no cgroup limit readable
# Rendered page bytes per child call: a quarter of the output cap, so the
# base64 answer of a full call stays near a third of it.
PAGE_BUDGET_DIVISOR = 4
MAX_RENDER_CALLS = 64  # more answers than pages can never be needed
# Pages as JPEG for a person's own view of a document (``page_jpegs``).
VIEW_DPI = 200
VIEW_MAX_PAGES = 40  # further pages are not rendered (the answer says how many exist)
VIEW_PAGE_PIXELS = 8_000_000  # per page; a larger page box is rendered at a lower zoom
VIEW_TOTAL_PIXELS = 160_000_000  # all rendered pages of one document together
ENV_ALLOW = ("PATH", "HOME", "LANG", "LC_ALL", "PYTHONPATH", "VIRTUAL_ENV", "TMPDIR")
# Every child's env carries this: ``config`` then reads no ``.env`` (#1618).
NO_DOTENV = {"ONCOFILES_NO_DOTENV": "1"}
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
    env = {k: v for k, v in os.environ.items() if k in ENV_ALLOW}
    return {**env, **NO_DOTENV}


def limits(limit_bytes: int | None) -> tuple[int, int]:
    """``(child address-space limit, output cap)`` for a container memory limit
    of ``limit_bytes`` (None = unknown: the conservative defaults)."""
    if not limit_bytes or limit_bytes <= 0:
        return AS_LIMIT_DEFAULT, OUTPUT_DEFAULT
    address_space = min(AS_LIMIT_MAX, max(AS_LIMIT_FLOOR, int(limit_bytes * AS_LIMIT_SHARE)))
    output = min(OUTPUT_MAX, max(OUTPUT_FLOOR, limit_bytes // OUTPUT_DIVISOR))
    return address_space, output


def current_limits() -> tuple[int, int]:
    """``limits`` of this container, read from its cgroup now (one small file)."""
    from oncofiles import cgroup_memory

    try:
        limit = cgroup_memory.cgroup_limit_bytes()
    except Exception:  # noqa: BLE001 - an unreadable cgroup is an unknown limit
        limit = None
    return limits(limit)


def page_budget(output_cap: int) -> int:
    """Rendered page bytes one child call may return before it stops."""
    return max(1, output_cap // PAGE_BUDGET_DIVISOR)


def _read_capped(stream, limit: int) -> tuple[bytes, bool]:
    """Up to ``limit`` bytes of ``stream``; (data, more was coming)."""
    chunks: list[bytes] = []
    size = 0
    while True:
        chunk = stream.read(1024 * 1024)
        if not chunk:
            return b"".join(chunks), False
        size += len(chunk)
        if size > limit:
            return b"", True
        chunks.append(chunk)


def _feed(stream, data: bytes) -> None:
    # a child that died or was killed closes the pipe: its exit code says why
    with contextlib.suppress(OSError, ValueError):
        stream.write(data)
    with contextlib.suppress(OSError, ValueError):
        stream.close()


def run(op: str, content: bytes, *, timeout: float | None = None, **params) -> dict:
    """Run ``op`` on ``content`` in the child; the decoded JSON answer."""
    address_space, cap = current_limits()
    header = json.dumps({"op": op, **params, "cap": cap}).encode() + b"\n"
    limit = timeout or (THUMB_TIMEOUT_S if op == "thumb" else TIMEOUT_S)
    try:
        proc = subprocess.Popen(  # noqa: S603 - our own module, fixed arguments
            [sys.executable, "-m", "oncofiles.curated.pdf_child", str(address_space)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=child_env(),
        )
    except OSError:
        raise IsolatedRenderError("failed") from None
    timed_out = threading.Event()

    def _expire() -> None:
        timed_out.set()
        with contextlib.suppress(OSError):
            proc.kill()

    timer = threading.Timer(limit, _expire)
    timer.daemon = True
    feeder = threading.Thread(target=_feed, args=(proc.stdin, header + content), daemon=True)
    timer.start()
    feeder.start()
    try:
        stdout, too_large = _read_capped(proc.stdout, cap)
        if too_large:
            with contextlib.suppress(OSError):
                proc.kill()
        proc.wait()
    finally:
        timer.cancel()
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(OSError, ValueError):
            proc.stdout.close()
        feeder.join(timeout=5)
    if timed_out.is_set():
        raise IsolatedRenderError("timeout")
    if too_large:
        raise IsolatedRenderError("output_too_large")
    if proc.returncode < 0:
        raise IsolatedRenderError("killed")  # a signal: memory / CPU limit
    try:
        out = json.loads(stdout or b"{}")
    except ValueError:
        raise IsolatedRenderError("bad_output") from None
    del stdout
    if proc.returncode != 0 or not isinstance(out, dict):
        raise IsolatedRenderError("failed")
    if out.get("error"):
        raise IsolatedRenderError(str(out["error"])[:40])
    return out


def call(op: str, content: bytes, **params) -> dict:
    """``op`` in the child, or (``PDF_RENDER_ISOLATION=off`` only) the same
    function in this process; a refusal raises ``IsolatedRenderError`` either
    way."""
    if enabled():
        return run(op, content, **params)
    try:
        out = _dispatch(op, content, params)
    except MemoryError:
        raise IsolatedRenderError("memory") from None
    except Exception as exc:  # noqa: BLE001 - the same code the child would answer
        raise IsolatedRenderError(f"render_{type(exc).__name__}"[:40]) from None
    if out.get("error"):
        raise IsolatedRenderError(str(out["error"])[:40])
    return out


def page_count(content: bytes) -> int:
    """A PDF's page count (nothing is rendered or walked)."""
    return int(call("count", content)["pages"])


def cut(content: bytes, start: int, count: int, *, max_bytes: int = 0) -> bytes:
    """Pages ``start`` … ``start + count - 1`` (zero-based) as a PDF of their
    own; ``batch_too_large`` when it is longer than ``max_bytes`` (0 = no cap)."""
    out = call("cut", content, start=int(start), count=int(count), max_bytes=int(max_bytes))
    return base64.b64decode(out["pdf"])


def page_texts(content: bytes) -> list[str]:
    """The stripped text layer per page (``too_many_pages`` above
    ``MAX_PDF_PAGES``)."""
    return [str(t) for t in call("text", content)["pages"]]


def _paged(op: str, content: bytes, key: str) -> tuple[list[bytes], dict]:
    """Every page of ``op`` (``render`` / ``jpegs``), asked in as many child
    calls as the page budget needs; (decoded pages, the answers' other keys
    with list values joined)."""
    pages: list[bytes] = []
    rest: dict = {}
    start = 0
    budget = page_budget(current_limits()[1])
    for _ in range(MAX_RENDER_CALLS):
        out = call(op, content, start=start, budget=budget)
        pages.extend(base64.b64decode(item) for item in out.pop(key, None) or [])
        following = out.pop("next", None)
        for name, value in out.items():
            if isinstance(value, list):
                rest.setdefault(name, []).extend(value)
            else:
                rest[name] = value
        del out
        if not isinstance(following, int) or following <= start:
            return pages, rest
        start = following
    raise IsolatedRenderError("too_many_calls")


def render(content: bytes) -> dict:
    """A PDF's pages for the model: ``{"pngs": [bytes], "hints": [...],
    "blanks": [...]}`` (no pages above ``extract.MAX_VISION_PAGES``)."""
    pngs, rest = _paged("render", content, "pngs")
    return {"pngs": pngs, "hints": rest.get("hints") or [], "blanks": rest.get("blanks") or []}


def page_jpegs(content: bytes) -> tuple[list[bytes], int]:
    """The first ``VIEW_MAX_PAGES`` pages as JPEG within the view pixel caps,
    and the document's page count."""
    jpegs, rest = _paged("jpegs", content, "jpegs")
    return jpegs, int(rest.get("total") or len(jpegs))


def shrink_jpeg(content: bytes, scale: float) -> bytes:
    """An image scaled by ``scale`` (0–1) as JPEG; ``image_too_large`` when its
    header size is unknown or above ``image_header.MAX_DECODE_PIXELS``."""
    return base64.b64decode(call("shrink", content, scale=float(scale))["jpeg"])


# ── child side ──────────────────────────────────────────────────────────────


def _limits(address_space: int = AS_LIMIT_DEFAULT, cpu_s: int = TIMEOUT_S) -> None:
    # macOS does not enforce RLIMIT_AS; the parent's timeout still holds there
    address_space = min(AS_LIMIT_MAX, max(AS_LIMIT_FLOOR, int(address_space)))
    with contextlib.suppress(ValueError, OSError):
        resource.setrlimit(resource.RLIMIT_AS, (address_space, address_space))
    cpu = int(cpu_s) + 5
    with contextlib.suppress(ValueError, OSError):
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _drop_page_cache() -> None:
    """Empty MuPDF's store of decoded images after a page (it would keep up
    to 256 MiB of earlier pages' pixels alive inside the child)."""
    import pymupdf

    with contextlib.suppress(Exception):
        pymupdf.TOOLS.store_shrink(100)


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


def _render(content: bytes, start: int = 0, budget: int = 0) -> dict:
    """Rendered pages from ``start`` on, with their rotation hints and blank
    flags (the per-page work of ``extract._render_pdf_pages`` / ``_pdf_hints``
    / ``_pdf_blanks``), until ``budget`` bytes of PNG (0 = all); ``next`` is
    the first page not rendered."""
    import pymupdf

    from oncofiles.curated import extract, orientation

    refusal = _page_count_refusal(content)
    if refusal:
        return refusal
    pngs: list[str] = []
    hints: list = []
    blanks: list[bool] = []
    size = 0
    following = None
    with pymupdf.open(stream=content, filetype="pdf") as doc:
        total = int(doc.page_count)
        if total > extract.MAX_VISION_PAGES:
            return {"pngs": []}
        for index in range(max(0, start), total):
            if budget > 0 and pngs and size >= budget:
                following = index
                break
            page = doc[index]
            png = extract._pixmap_png(page)
            size += len(png)
            pngs.append(_b64(png))
            del png
            hint = orientation.pdf_hint(page)
            hints.append(None if hint is None else [hint.rotation, hint.source, hint.local])
            try:
                blank = extract.is_blank(extract.page_ink(page), bool(page.get_text().strip()))
            except Exception:  # noqa: BLE001 - unknown ink is never blank
                blank = False
            blanks.append(blank)
            _drop_page_cache()
    out: dict = {"pngs": pngs, "hints": hints, "blanks": blanks}
    if following is not None:
        out["next"] = following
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


def _count(content: bytes) -> dict:
    import pymupdf

    with pymupdf.open(stream=content, filetype="pdf") as doc:
        return {"pages": int(doc.page_count)}


def _cut(content: bytes, start: int, count: int, max_bytes: int) -> dict:
    import pymupdf

    with pymupdf.open(stream=content, filetype="pdf") as src:
        if start < 0 or count < 1 or start >= src.page_count:
            return {"error": "bad_range"}
        with pymupdf.open() as part:
            part.insert_pdf(src, from_page=start, to_page=min(start + count, src.page_count) - 1)
            data = part.tobytes()
    if max_bytes > 0 and len(data) > max_bytes:
        return {"error": "batch_too_large"}
    return {"pdf": _b64(data)}


def _text(content: bytes) -> dict:
    import pymupdf

    refusal = _page_count_refusal(content)
    if refusal:
        return refusal
    with pymupdf.open(stream=content, filetype="pdf") as doc:
        return {"pages": [page.get_text().strip() for page in doc]}


def _jpegs(content: bytes, start: int = 0, budget: int = 0) -> dict:
    """View pages from ``start`` on as JPEG, until ``budget`` bytes (0 = all
    of the first ``VIEW_MAX_PAGES``); ``next`` is the first page not rendered."""
    import pymupdf

    with pymupdf.open(stream=content, filetype="pdf") as doc:
        total = int(doc.page_count)
        zooms: list[float] = []
        planned = 0.0
        for index in range(min(total, VIEW_MAX_PAGES)):
            rect = doc[index].rect
            area = max(1.0, rect.width * rect.height)
            zoom = min(VIEW_DPI / 72, (VIEW_PAGE_PIXELS / area) ** 0.5)
            zooms.append(zoom)
            planned += area * zoom * zoom
        shrink = min(1.0, (VIEW_TOTAL_PIXELS / planned) ** 0.5) if planned else 1.0
        jpegs: list[str] = []
        size = 0
        following = None
        for index in range(max(0, start), len(zooms)):
            if budget > 0 and jpegs and size >= budget:
                following = index
                break
            zoom = zooms[index] * shrink
            pix = doc[index].get_pixmap(matrix=pymupdf.Matrix(zoom, zoom))
            try:
                jpeg = pix.tobytes("jpeg")
            finally:
                del pix
            size += len(jpeg)
            jpegs.append(_b64(jpeg))
            _drop_page_cache()
    out: dict = {"jpegs": jpegs, "total": total}
    if following is not None:
        out["next"] = following
    return out


def _shrink(content: bytes, scale: float) -> dict:
    import pymupdf

    from oncofiles import image_header

    size = image_header.dimensions(content)
    if not size or size[0] * size[1] > image_header.MAX_DECODE_PIXELS:
        return {"error": "image_too_large"}
    scale = min(1.0, max(0.01, scale))
    pix = pymupdf.Pixmap(content)
    small = pymupdf.Pixmap(pix, max(1, int(pix.width * scale)), max(1, int(pix.height * scale)))
    return {"jpeg": _b64(small.tobytes("jpeg"))}


def _dispatch(op, content: bytes, header: dict) -> dict:
    if op == "layer":
        return _layer(content)
    if op == "render":
        return _render(content, int(header.get("start") or 0), int(header.get("budget") or 0))
    if op == "image":
        return _image(content, str(header.get("ext") or ""))
    if op == "thumb":
        return _thumb(content, str(header.get("mime") or ""), int(header.get("width") or 320))
    if op == "count":
        return _count(content)
    if op == "cut":
        return _cut(
            content,
            int(header.get("start") or 0),
            int(header.get("count") or 0),
            int(header.get("max_bytes") or 0),
        )
    if op == "text":
        return _text(content)
    if op == "jpegs":
        return _jpegs(content, int(header.get("start") or 0), int(header.get("budget") or 0))
    if op == "shrink":
        return _shrink(content, float(header.get("scale") or 1.0))
    return {"error": "unknown_op"}


def _int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def main() -> int:
    _limits(_int(sys.argv[1] if len(sys.argv) > 1 else None, AS_LIMIT_DEFAULT))
    data = sys.stdin.buffer.read()
    nl = data.find(b"\n")
    if nl < 0:
        sys.stdout.write(json.dumps({"error": "no_header"}))
        return 2
    header = json.loads(data[:nl])
    content = data[nl + 1 :]
    del data  # one copy of the file, not two
    try:
        out = _dispatch(header.get("op"), content, header)
    except MemoryError:
        out = {"error": "memory"}
    except Exception as exc:  # noqa: BLE001 - the parent maps it to a code
        out = {"error": f"render_{type(exc).__name__}"[:40]}
    cap = min(OUTPUT_MAX, max(1, _int(header.get("cap"), OUTPUT_DEFAULT)))
    answer = json.dumps(out)
    del out
    if len(answer) > cap:
        answer = json.dumps({"error": "output_too_large"})
    sys.stdout.write(answer)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

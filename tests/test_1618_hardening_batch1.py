"""#1618 hardening, batch 1: input checks, logging hygiene, response texts.

Synthetic values only.
"""

from __future__ import annotations

import ast
import copy
import struct
from pathlib import Path

import pytest

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
SRC = Path(__file__).resolve().parent.parent / "src" / "oncofiles"


# ── 1. anchored validation regexes use fullmatch ───────────────────────────

_ANCHORED = {
    "inbound_email.py": (
        "_TOKEN_RE",
        "_GMAIL_LOCAL_RE",
        "_DOWNLOAD_TOKEN_RE",
        "_DELIVERY_ID_RE",
        "_HOSTNAME_RE",
        "FIELD_NAME_RE",
    ),
    "inbound_quarantine.py": ("_TOKEN_RE",),
    "inbound_dkim.py": ("_DOWNLOAD_TOKEN_RE",),
}


def test_anchored_regexes_are_never_used_with_match():
    bad = []
    for module, names in _ANCHORED.items():
        tree = ast.parse((SRC / module).read_text())
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("match", "search")
            ):
                target = node.func.value
                name = getattr(target, "attr", getattr(target, "id", None))
                if name in names:
                    bad.append(f"{module}:{node.lineno}")
    assert bad == []


def test_a_trailing_newline_is_refused():
    from oncofiles import inbound_email, inbound_quarantine

    assert inbound_email.gmail_prefix("jana.testova@gmail.com") == "jana.testova"
    assert inbound_email._TOKEN_RE.fullmatch("kmnpqr")
    assert not inbound_email._TOKEN_RE.fullmatch("kmnpqr\n")
    assert not inbound_email._GMAIL_LOCAL_RE.fullmatch("zuzka\n")
    assert inbound_email._DOWNLOAD_TOKEN_RE.fullmatch("abc_DEF-123")
    assert not inbound_email._DOWNLOAD_TOKEN_RE.fullmatch("abc_DEF-123\n")
    assert not inbound_email.FIELD_NAME_RE.fullmatch("X-Name\n")
    token = "A" * 43
    assert inbound_quarantine._TOKEN_RE.fullmatch(token)
    assert not inbound_quarantine._TOKEN_RE.fullmatch(token + "\n")


# ── 3. an empty or short tkhd box ─────────────────────────────────────────


def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def _video_trak(tkhd_payload: bytes) -> bytes:
    hdlr = _box(b"hdlr", bytes(4) + bytes(4) + b"vide" + bytes(12) + b"\x00")
    # the tkhd box last, so an empty one ends exactly at the end of the buffer
    return _box(b"trak", _box(b"mdia", hdlr) + _box(b"tkhd", tkhd_payload))


@pytest.mark.parametrize("payload", [b"", b"\x00", bytes(12)])
def test_empty_or_short_tkhd_is_unreadable_not_an_exception(payload):
    from oncofiles.curated import video

    info = video.parse_moov(_video_trak(payload))
    assert not info.width and not info.height
    assert video.too_many_pixels(info.width, info.height)  # the fail-closed path


# ── 4. HEIC / HEIF header sizes ───────────────────────────────────────────


def _full(kind: bytes, payload: bytes) -> bytes:
    return _box(kind, bytes(4) + payload)


def _heic(sizes: list[tuple[int, int]], brand: bytes = b"heic", compat: bytes = b"mif1") -> bytes:
    ftyp = _box(b"ftyp", brand + bytes(4) + compat + brand)
    ipco = _box(b"ipco", b"".join(_full(b"ispe", struct.pack(">II", w, h)) for w, h in sizes))
    meta = _full(b"meta", _full(b"hdlr", bytes(4) + b"pict" + bytes(13)) + _box(b"iprp", ipco))
    return ftyp + meta + _box(b"mdat", bytes(16))


def test_heic_dimensions_from_ispe():
    from oncofiles import image_header

    assert image_header.dimensions(_heic([(4032, 3024)])) == (4032, 3024)
    assert not image_header.too_large(_heic([(4032, 3024)]))


def test_heic_grid_takes_the_largest_declared_size():
    from oncofiles import image_header

    data = _heic([(512, 512), (512, 512), (8064, 6048), (320, 240)], brand=b"mif1")
    assert image_header.dimensions(data) == (8064, 6048)


def test_heic_over_the_limit_or_without_a_size_is_refused():
    from oncofiles import image_header

    assert image_header.too_large(_heic([(20000, 20000)]))
    assert image_header.too_large(_heic([]))  # no ispe: unknown size
    assert image_header.too_large(_heic([(0, 3024)]))
    # not a HEIF brand (an ordinary MP4 container)
    assert image_header.too_large(_heic([(4032, 3024)], brand=b"isom", compat=b"mp42"))
    assert image_header.too_large(_heic([(4032, 3024)])[:40])  # truncated


def test_heif_is_an_image_extension():
    from oncofiles.curated import extract

    assert {"heic", "heif"} <= extract.IMAGE_EXTS


# ── 5. log lines carry a name length, never a file or folder name ─────────

_LOG_MODULES = (
    "sync.py",
    "gdrive_client.py",
    "backfill_splits.py",
    "enhance.py",
    "files_api.py",
    "curated/extract.py",
)
_NAME_WORDS = {
    "filename",
    "name",
    "folder_name",
    "file_name",
    "title",
    "original_name",
    "new_name",
    "old_name",
    "new_filename",
    "old_filename",
    "sanitized",
}
_SAFE_CALLS = {"name_len", "_name_len", "_drive_ref", "len", "type"}
_LOG_METHODS = {"debug", "info", "warning", "error", "exception", "critical"}


class _DropSafe(ast.NodeTransformer):
    def visit_Call(self, node):
        name = getattr(node.func, "attr", getattr(node.func, "id", None))
        if name in _SAFE_CALLS:
            return ast.Constant(0)
        return self.generic_visit(node)


def _name_in(node) -> str | None:
    node = _DropSafe().visit(copy.deepcopy(node))
    for n in ast.walk(node):
        if isinstance(n, ast.Name) and n.id in _NAME_WORDS:
            return n.id
        if isinstance(n, ast.Attribute) and n.attr in _NAME_WORDS:
            return n.attr
        if isinstance(n, ast.Subscript) and getattr(n.slice, "value", None) in _NAME_WORDS:
            return n.slice.value
    return None


def test_log_calls_never_pass_a_file_or_folder_name():
    bad = []
    for module in _LOG_MODULES:
        tree = ast.parse((SRC / module).read_text())
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _LOG_METHODS
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in ("logger", "log", "logging")
            ):
                continue
            parts = list(node.args[1:]) + [k.value for k in node.keywords]
            if node.args and isinstance(node.args[0], ast.JoinedStr):
                parts.append(node.args[0])
            for part in parts:
                if found := _name_in(part):
                    bad.append(f"{module}:{node.lineno} ({found})")
    assert bad == []


def test_extract_failure_logs_the_exception_class_only(caplog, monkeypatch):
    import logging

    from oncofiles.curated import extract

    def boom(*_a, **_k):
        raise RuntimeError("secret-detail JanaTestova")

    monkeypatch.setattr(extract, "_prepare_image", boom)
    side = 17
    ihdr = struct.pack(">I4sII", 13, b"IHDR", side, side)
    png = PNG_SIGNATURE + ihdr + bytes(5)
    with caplog.at_level(logging.WARNING, logger=extract.logger.name):
        out = extract.extract("20270101_JanaTestova_Scan.png", png, "image/png")
    assert out.error == "RuntimeError"
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "RuntimeError" in text
    assert "JanaTestova" not in text and "secret-detail" not in text
    assert all(r.exc_info is None for r in caplog.records)


# ── 6. reason codes instead of exception text ─────────────────────────────


@pytest.mark.parametrize(
    ("module", "pattern"),
    [
        ("drive_folder_link.py", "{exc}"),
        ("drive_folder_link.py", "str(exc)"),
        ("tools/_helpers.py", "failed: {e}]"),
        ("tools/fact_review.py", "str(exc)"),
        ("tools/fhir.py", "str(exc)"),
    ],
)
def test_no_exception_text_in_responses(module, pattern):
    assert pattern not in (SRC / module).read_text()


def test_fhir_search_error_outcome_carries_a_reason_code():
    from oncofiles.fhir.search import SearchError, search_error_outcome
    from oncofiles.mcp_errors import REASONS

    for code in ("invalid", "not-supported", "not-found", "security"):
        outcome = search_error_outcome(SearchError("written here", code))
        issue = outcome["issue"][0]
        assert issue["code"] == code and issue["diagnostics"] == "written here"
        reason = issue["details"]["coding"][0]["code"]
        assert reason in REASONS


def test_fact_review_hint_is_fixed():
    from oncofiles.tools import fact_review

    assert "Check the arguments" in fact_review.INVALID_INPUT_HINT

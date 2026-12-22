"""Lock: a user's file is opened with MuPDF only in the isolated child
(``curated/pdf_child.py``, security review 2026-12-15) or in a function listed
here with its reason. A new reader goes through ``pdf_child``; the allowlists
may only shrink."""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "oncofiles"
CHILD = "curated/pdf_child.py"
LIBRARIES = {"pymupdf", "fitz"}
OPENERS = {"open", "Pixmap", "Document"}

# (file, function) -> why MuPDF may run there.
ALLOWED_CALLS: dict[tuple[str, str], str] = {
    # the bodies the child runs (``pdf_child._layer`` / ``_render`` / ``_image``);
    # in the server process only with PDF_RENDER_ISOLATION=off (tests, rollback)
    ("curated/extract.py", "pdf_text_layer"): "child body of op layer",
    ("curated/extract.py", "_render_pdf_pages"): "child body of op render",
    ("curated/extract.py", "_pdf_hints"): "child body of op render",
    ("curated/extract.py", "_pdf_blanks"): "child body of op render",
    ("curated/extract.py", "_render_image"): "child body of op image",
    ("doc_thumbnails.py", "render_first_page_inprocess"): "child body of op thumb",
    # not a user's file: a PNG the child (or the re-OCR child) rendered itself
    ("curated/orientation.py", "_render"): "turns / scales a PNG we rendered",
    ("curated/reocr.py", "split_png"): "cuts a PNG we rendered",
    # the re-OCR read runs in its own child process (reocr.reread_isolated)
    ("curated/reocr.py", "_page_count"): "runs in reocr_child",
    ("curated/reocr.py", "_vision_passes"): "runs in reocr_child",
    # not a file at all
    ("curated/video.py", "_png_from_frame"): "encodes decoded frame samples",
    ("doc_thumbnails.py", "render_text_preview"): "draws our own stored text on a new page",
}
# Modules that may import the library at all (the files of ALLOWED_CALLS + the child).
ALLOWED_IMPORTERS = {CHILD} | {path for path, _ in ALLOWED_CALLS}


def _calls(tree: ast.AST):
    def walk(node, fn):
        for child in ast.iter_child_nodes(node):
            name = fn
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef) and fn is None:
                name = child.name
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and isinstance(child.func.value, ast.Name)
                and child.func.value.id in LIBRARIES
                and child.func.attr in OPENERS
            ):
                yield fn or "<module>"
            yield from walk(child, name)

    yield from walk(tree, None)


def _imports(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(
            a.name.split(".")[0] in LIBRARIES for a in node.names
        ):
            return True
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in LIBRARIES:
            return True
    return False


def _scan():
    calls: set[tuple[str, str]] = set()
    importers: set[str] = set()
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if _imports(tree):
            importers.add(rel)
        if rel != CHILD:
            calls.update((rel, fn) for fn in _calls(tree))
    return calls, importers


def test_only_the_child_and_the_listed_functions_open_files_with_mupdf():
    calls, _ = _scan()
    assert calls - set(ALLOWED_CALLS) == set(), "open user files through curated.pdf_child"
    assert set(ALLOWED_CALLS) - calls == set(), "stale allowlist entry: remove it"


def test_only_the_listed_modules_import_the_pdf_library():
    _, importers = _scan()
    assert importers - ALLOWED_IMPORTERS == set()
    assert ALLOWED_IMPORTERS - importers == set(), "stale allowlist entry: remove it"


def test_the_readers_fixed_here_import_no_pdf_library():
    _, importers = _scan()
    for rel in ("holding_extract.py", "tools/_helpers.py", "tools/analysis.py", "sync.py"):
        assert (SRC / rel).is_file() and rel not in importers


def test_every_allowlist_entry_has_a_reason():
    assert all(reason.strip() for reason in ALLOWED_CALLS.values())

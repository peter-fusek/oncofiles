"""The remaining readers of user files go through the isolated child
(``curated.pdf_child``): the document view helpers, the holding reader's page
count and batch cut, and the child's answer is bounded on both sides."""

from __future__ import annotations

import io
import json
import os
import struct
import sys
import zlib
from unittest.mock import MagicMock

import pymupdf
import pytest
from fastmcp.utilities.types import Image

from oncofiles import holding_extract, mcp_errors
from oncofiles.curated import extract, pdf_child
from oncofiles.database import Database
from oncofiles.gdrive_client import DownloadTooLargeError, GDriveClient
from oncofiles.tools import _helpers as helpers
from oncofiles.tools.analysis import view_document
from tests.helpers import PRIMARY_TEST_UUID, make_doc

PDF = "application/pdf"
# IHDR tail: bit depth, colour type (RGB), compression, filter, interlace
RGB_EIGHT_BIT = bytes.fromhex("0802000000")


@pytest.fixture
def isolated(monkeypatch):
    monkeypatch.setenv(pdf_child.ISOLATION_ENV, "on")


@pytest.fixture
def no_mupdf_here(monkeypatch, isolated):
    """Isolation on, and any MuPDF call in THIS process fails the test."""

    def _refuse(*_a, **_k):
        raise AssertionError("MuPDF was called in the server process")

    monkeypatch.setattr(pymupdf, "open", _refuse)
    monkeypatch.setattr(pymupdf, "Pixmap", _refuse)


@pytest.fixture(autouse=True)
def _no_cloud_ocr(monkeypatch):
    monkeypatch.setattr(helpers, "extract_text_from_image", lambda *a, **k: "OCR text")


def _pdf(pages: int = 1, text: str = "") -> bytes:
    doc = pymupdf.open()
    for i in range(pages):
        page = doc.new_page(width=200, height=120)
        if text:
            page.insert_text((10, 50), f"{text} {i}", fontsize=3)
    data = doc.tobytes()
    doc.close()
    return data


def _shared_image_pdf(pages: int, side: int = 300) -> bytes:
    """Every page shows the SAME embedded image (one object, many uses)."""
    pix = pymupdf.Pixmap(pymupdf.csRGB, side, side, os.urandom(side * side * 3), False)
    doc = pymupdf.open()
    xref = 0
    for _ in range(pages):
        page = doc.new_page(width=200, height=200)
        xref = page.insert_image(page.rect, pixmap=pix, xref=xref)
    data = doc.tobytes(deflate=True)
    doc.close()
    return data


def _png_header(width: int, height: int) -> bytes:
    """A PNG that only declares its canvas (never decodable)."""
    ihdr = struct.pack(">II", width, height) + RGB_EIGHT_BIT
    chunk = b"IHDR" + ihdr
    return (
        b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + chunk + struct.pack(">I", zlib.crc32(chunk))
    )


def _ctx(db: Database, files=None, gdrive=None) -> MagicMock:
    ctx = MagicMock()
    ctx.request_context.lifespan_context = {
        "db": db,
        "files": files or MagicMock(),
        "gdrive": gdrive,
        "primary_patient_id": PRIMARY_TEST_UUID,
    }
    return ctx


# ── the view tool: refused on the stored row, before any download ────────────


@pytest.mark.parametrize(
    ("mime", "size", "reason"),
    [
        ("video/quicktime", 1000, "document_type_not_viewable"),
        ("application/zip", 1000, "document_type_not_viewable"),
        ("application/octet-stream", 1000, "document_type_not_viewable"),
        ("", 1000, "document_type_not_viewable"),
        (PDF, helpers.INLINE_MAX_BYTES + 1, "document_too_large"),
        ("image/png", helpers.INLINE_MAX_BYTES + 1, "document_too_large"),
    ],
)
async def test_view_refuses_by_stored_type_and_size_before_any_download(
    db: Database, mime, size, reason
):
    doc = make_doc(file_id="file_refused", gdrive_id="gd_synth_refused", mime_type=mime)
    doc.size_bytes = size
    await db.insert_document(doc, patient_id=PRIMARY_TEST_UUID)
    files, gdrive = MagicMock(), MagicMock()
    with pytest.raises(mcp_errors.McpError) as exc:
        await view_document(_ctx(db, files, gdrive), file_id="file_refused")
    assert exc.value.reason == reason
    assert exc.value.code == mcp_errors.REASONS[reason]
    files.download.assert_not_called()
    gdrive.download.assert_not_called()
    gdrive.export_google_doc.assert_not_called()


async def test_the_shared_helper_refuses_the_same_rows_for_every_caller():
    doc = make_doc(file_id="file_video", gdrive_id="gd_synth_video", mime_type="video/mp4")
    files, gdrive = MagicMock(), MagicMock()
    ok, content, raw = await helpers._try_download(files, doc, gdrive)
    assert (ok, raw) == (False, None) and "document_type_not_viewable" in content[0]
    files.download.assert_not_called()
    gdrive.download.assert_not_called()


async def test_bytes_longer_than_the_cap_are_refused_whatever_size_was_stored(monkeypatch):
    monkeypatch.setattr(helpers, "INLINE_MAX_BYTES", 10)
    doc = make_doc(file_id="file_lying_size", mime_type="text/plain")  # stored size 0
    files = MagicMock()
    files.download.return_value = b"x" * 11
    ok, content, raw = await helpers._try_download(files, doc, None)
    assert (ok, raw) == (False, None) and "document_too_large" in content[0]


async def test_a_capped_drive_download_that_runs_over_is_a_refusal():
    doc = make_doc(file_id="gdrive:gd_synth_big", gdrive_id="gd_synth_big")
    gdrive = MagicMock()
    gdrive.download.side_effect = DownloadTooLargeError("gd_synth_big")
    ok, content, raw = await helpers._try_download(MagicMock(), doc, gdrive)
    assert (ok, raw) == (False, None) and "document_too_large" in content[0]
    gdrive.download.assert_called_once_with("gd_synth_big", max_bytes=helpers.INLINE_MAX_BYTES)
    gdrive.export_google_doc.assert_not_called()


def test_drive_download_stops_at_the_cap(monkeypatch):
    import googleapiclient.http as ghttp

    class _Chunks:
        def __init__(self, buf, _request):
            self.buf, self.calls = buf, 0

        def next_chunk(self):
            self.calls += 1
            self.buf.write(b"x" * 100)
            return None, self.calls >= 50

    made: list[_Chunks] = []

    def _factory(buf, request):
        made.append(_Chunks(buf, request))
        return made[-1]

    monkeypatch.setattr(ghttp, "MediaIoBaseDownload", _factory)
    client = GDriveClient.__new__(GDriveClient)
    monkeypatch.setattr(GDriveClient, "_service", MagicMock(), raising=False)
    with pytest.raises(DownloadTooLargeError):
        client.download("gd_synth_1", max_bytes=250)
    assert made[-1].calls == 3  # stopped right after the cap, not after 50 chunks
    assert len(client.download("gd_synth_1")) == 5000  # no cap: as before


def test_the_two_reasons_are_contract_reasons():
    for reason in (helpers.TOO_LARGE, helpers.NOT_VIEWABLE):
        assert mcp_errors.REASONS[reason] is mcp_errors.ErrorCode.PRECONDITION_FAILED


# ── the view tool: MuPDF only in the child ───────────────────────────────────


async def test_view_of_a_long_pdf_makes_no_mupdf_call_in_this_process(db: Database, monkeypatch):
    data = _pdf(pages=pdf_child.VIEW_MAX_PAGES + 5, text="Synthetic born digital page text " * 3)
    monkeypatch.setenv(pdf_child.ISOLATION_ENV, "on")

    def _refuse(*_a, **_k):
        raise AssertionError("MuPDF was called in the server process")

    monkeypatch.setattr(pymupdf, "open", _refuse)
    monkeypatch.setattr(pymupdf, "Pixmap", _refuse)

    await db.insert_document(make_doc(file_id="file_long_pdf"), patient_id=PRIMARY_TEST_UUID)
    files = MagicMock()
    files.download.return_value = data
    result = await view_document(_ctx(db, files), file_id="file_long_pdf")

    images = [item for item in result if isinstance(item, Image)]
    assert len(images) == pdf_child.VIEW_MAX_PAGES  # the page cap
    total = pdf_child.VIEW_MAX_PAGES + 5
    assert f"[Pages {pdf_child.VIEW_MAX_PAGES + 1}-{total} of {total} are not rendered]" in result
    assert "--- Extracted Text ---" in result  # the text layer, read in the child
    assert any("Synthetic born digital" in item for item in result if isinstance(item, str))


async def test_stored_page_text_is_used_without_parsing_the_file_again(db: Database, monkeypatch):
    doc = await db.insert_document(make_doc(file_id="file_cached"), patient_id=PRIMARY_TEST_UUID)
    await db.save_ocr_page(doc.id, 1, "Stored synthetic page text 2027", "curated-sidecar")

    def _never(*_a, **_k):
        raise AssertionError("the file was parsed although its text is stored")

    monkeypatch.setattr(helpers, "_extract_pdf_text", _never)
    monkeypatch.setattr(pdf_child, "page_texts", _never)
    texts = await helpers._ensure_ocr_text(db, doc, [], _pdf(text="Other"))
    assert texts == ["Stored synthetic page text 2027"]


def test_a_refused_render_is_a_note_not_an_exception(monkeypatch):
    def _refused(_content):
        raise pdf_child.IsolatedRenderError("timeout")

    monkeypatch.setattr(pdf_child, "page_jpegs", _refused)
    monkeypatch.setattr(pdf_child, "page_texts", _refused)
    assert helpers._pdf_to_images(b"%PDF-synthetic") == ["[PDF pages not rendered: timeout]"]
    assert helpers._extract_pdf_text(b"%PDF-synthetic") is None


@pytest.mark.usefixtures("isolated")
def test_view_pages_stay_inside_the_pixel_caps():
    doc = pymupdf.open()
    doc.new_page(width=20000, height=20000)  # a huge page box
    data = doc.tobytes()
    doc.close()
    jpegs, total = pdf_child.page_jpegs(data)
    assert total == 1 and len(jpegs) == 1
    pix = pymupdf.Pixmap(jpegs[0])
    assert pix.width * pix.height <= pdf_child.VIEW_PAGE_PIXELS * 1.01


def test_view_pages_share_one_total_pixel_cap(monkeypatch):
    monkeypatch.setattr(pdf_child, "VIEW_TOTAL_PIXELS", 40_000)
    jpegs, total = pdf_child.page_jpegs(_pdf(pages=4))
    assert total == 4
    pixels = sum(p.width * p.height for p in map(pymupdf.Pixmap, jpegs))
    assert pixels <= 40_000 * 1.05


# ── image shrink: header first, decode in the child ──────────────────────────


@pytest.mark.usefixtures("no_mupdf_here")
def test_an_image_with_an_unknown_or_huge_canvas_is_never_decoded():
    huge = _png_header(60_000, 60_000) + b"\0" * 4_000_000
    with pytest.raises(ValueError, match="image_too_large"):
        helpers._resize_image_if_needed(Image(data=huge, format="png"))
    with pytest.raises(ValueError, match="image_too_large"):
        helpers._resize_image_if_needed(Image(data=b"\0" * 4_000_000, format="png"))
    small = Image(data=b"small", format="png")
    assert helpers._resize_image_if_needed(small) is small


def test_a_large_image_is_shrunk_in_the_child(monkeypatch):
    side = 1300
    png = pymupdf.Pixmap(pymupdf.csRGB, side, side, os.urandom(side * side * 3), False).tobytes(
        "png"
    )
    assert len(png) > 4_000_000
    monkeypatch.setenv(pdf_child.ISOLATION_ENV, "on")
    real_pixmap = pymupdf.Pixmap

    def _refuse(*_a, **_k):
        raise AssertionError("MuPDF was called in the server process")

    monkeypatch.setattr(pymupdf, "Pixmap", _refuse)
    out = helpers._resize_image_if_needed(Image(data=png, format="png"))
    monkeypatch.setattr(pymupdf, "Pixmap", real_pixmap)
    assert out._format == "jpeg" and out.data[:2] == b"\xff\xd8"
    pix = real_pixmap(out.data)
    assert pix.width < side and len(out.data) < len(png)


# ── the holding reader: count and cut in the child ───────────────────────────


def test_page_count_comes_from_the_child(monkeypatch):
    data = _pdf(pages=7)
    monkeypatch.setenv(pdf_child.ISOLATION_ENV, "on")
    monkeypatch.setattr(pymupdf, "open", MagicMock(side_effect=AssertionError("in-process")))
    assert holding_extract.count_pages(data, PDF) == 7
    assert holding_extract.count_pages(b"not a pdf", PDF) == 1  # the extractor decides
    assert holding_extract.count_pages(b"x", "image/png") == 1
    assert holding_extract.count_pages(b"x", "text/plain") == 0


def test_batches_are_cut_one_at_a_time_with_the_right_pages(isolated):
    pages = 2 * holding_extract.PAGE_BATCH + 1
    data = _pdf(pages=pages, text="Invented held page")
    assert holding_extract.batch_count(PDF, pages) == 3
    assert holding_extract.batch_count(PDF, holding_extract.PAGE_BATCH) == 1
    assert holding_extract.batch_count("image/png", 1) == 1
    counts = []
    for index in range(3):
        part = holding_extract._batch(data, PDF, pages, index, 10**9)
        with pymupdf.open(stream=part, filetype="pdf") as doc:
            counts.append(doc.page_count)
            assert f"Invented held page {index * holding_extract.PAGE_BATCH}" in doc[0].get_text()
    assert counts == [holding_extract.PAGE_BATCH, holding_extract.PAGE_BATCH, 1]
    short = _pdf(pages=2)
    first = none_left = 0
    one = holding_extract._batch(short, PDF, holding_extract.PAGE_BATCH, first, none_left)
    assert one is short  # one batch: never cut


def test_batches_of_a_pdf_with_shared_resources_stop_at_the_allowance(isolated, monkeypatch):
    """Each batch carries its own copy of what its pages share: the sum is
    capped instead of growing with the page count."""
    pages = 60
    data = _shared_image_pdf(pages)
    monkeypatch.setattr(holding_extract, "BATCH_BYTES_FLOOR", 0)
    allowance = holding_extract.batch_allowance(len(data))
    assert allowance == holding_extract.BATCH_BYTES_RATIO * len(data)
    cut = 0
    with pytest.raises(holding_extract.BatchError) as exc:
        for index in range(holding_extract.batch_count(PDF, pages)):
            part = holding_extract._batch(data, PDF, pages, index, allowance)
            allowance -= len(part)
            cut += len(part)
    assert exc.value.code == "batches_too_large"
    assert cut <= holding_extract.BATCH_BYTES_RATIO * len(data)


def test_a_small_pdf_keeps_the_floor_allowance():
    assert holding_extract.batch_allowance(1000) == holding_extract.BATCH_BYTES_FLOOR


def test_a_cut_the_child_refuses_is_a_code(monkeypatch):
    def _refused(*_a, **_k):
        raise pdf_child.IsolatedRenderError("timeout")

    monkeypatch.setattr(pdf_child, "cut", _refused)
    with pytest.raises(holding_extract.BatchError) as exc:
        holding_extract._batch(b"%PDF-synthetic", PDF, 12, 0, 100)
    assert exc.value.code == "pdf_split_timeout"
    assert holding_extract.error_code(exc.value.code) == "pdf_split_timeout"


def test_cut_refuses_a_range_outside_the_document(isolated):
    with pytest.raises(pdf_child.IsolatedRenderError) as exc:
        pdf_child.cut(_pdf(pages=2), start=9, count=holding_extract.PAGE_BATCH)
    assert exc.value.code == "bad_range"


# ── the child's answer is bounded on both sides ──────────────────────────────


def test_the_parent_stops_reading_at_the_cap(isolated, monkeypatch):
    data = _pdf(pages=3)
    assert len(pdf_child.run("render", data)["pngs"]) == 3  # normal answer unchanged
    real_read = pdf_child._read_capped  # the parent's read only: the child keeps its cap
    monkeypatch.setattr(pdf_child, "_read_capped", lambda stream, _cap: real_read(stream, 200))
    with pytest.raises(pdf_child.IsolatedRenderError) as exc:
        pdf_child.run("render", data)
    assert exc.value.code == "output_too_large"
    out = extract._pdf_render(data)
    assert isinstance(out, extract.Extraction) and out.error == "pdf_render_output_too_large"


def test_the_child_refuses_to_write_more_than_the_cap(monkeypatch):
    class _Stdin:
        buffer = io.BytesIO(
            json.dumps({"op": "render", "cap": 200}).encode() + b"\n" + _pdf(pages=2)
        )

    written = io.StringIO()
    monkeypatch.setattr(sys, "stdin", _Stdin)
    monkeypatch.setattr(sys, "stdout", written)
    monkeypatch.setattr(pdf_child, "_limits", lambda *_a: None)
    monkeypatch.setattr(sys, "argv", ["pdf_child"])
    assert pdf_child.main() == 0
    assert json.loads(written.getvalue()) == {"error": "output_too_large"}


def test_a_child_that_dies_early_is_a_code_not_a_hang(isolated, monkeypatch):
    monkeypatch.setattr(sys, "executable", "/usr/bin/false")
    with pytest.raises(pdf_child.IsolatedRenderError) as exc:
        pdf_child.run("count", b"x" * 5_000_000)
    assert exc.value.code == "failed"


def test_in_process_call_gives_the_same_refusal_codes():
    """Isolation off (tests, rollback): the same function, the same codes."""
    assert not pdf_child.enabled()
    assert pdf_child.page_count(_pdf(pages=3)) == 3
    with pytest.raises(pdf_child.IsolatedRenderError) as exc:
        pdf_child.page_count(b"not a pdf")
    assert exc.value.code.startswith("render_")
    with pytest.raises(pdf_child.IsolatedRenderError) as exc:
        pdf_child.call("nope", b"")
    assert exc.value.code == "unknown_op"

"""PDF / image renders in a child process (security review 2026-12-15): a
crafted page must never freeze the server's process."""

from __future__ import annotations

import asyncio
import time

import pymupdf
import pytest

from oncofiles import doc_thumbnails
from oncofiles.curated import extract, pdf_child


@pytest.fixture
def isolated(monkeypatch):
    monkeypatch.setenv(pdf_child.ISOLATION_ENV, "on")


def _pdf(text: str = "", pages: int = 1) -> bytes:
    doc = pymupdf.open()
    for _ in range(pages):
        page = doc.new_page()
        if text:
            page.insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


def test_isolation_is_on_by_default_and_off_only_by_the_switch(monkeypatch):
    monkeypatch.delenv(pdf_child.ISOLATION_ENV, raising=False)
    assert pdf_child.enabled()
    monkeypatch.setenv(pdf_child.ISOLATION_ENV, "off")
    assert not pdf_child.enabled()


def test_child_env_carries_no_secret(monkeypatch):
    monkeypatch.setenv("MCP_BEARER_TOKEN", "synthetic-secret")
    monkeypatch.setenv("LOCAL_LLM_API_KEY", "synthetic-secret")
    env = pdf_child.child_env()
    assert "MCP_BEARER_TOKEN" not in env and "LOCAL_LLM_API_KEY" not in env


@pytest.mark.usefixtures("isolated")
def test_text_layer_comes_back_from_the_child():
    layer = extract._pdf_layer(_pdf("Synthetic born digital text " * 10))
    assert "Synthetic born digital" in layer.text and layer.born_digital


@pytest.mark.usefixtures("isolated")
def test_a_scan_like_pdf_is_rendered_in_the_child():
    pages, hints, blanks = extract._pdf_render(_pdf())
    assert len(pages) == 1
    assert b"PNG" in pages[0][:8]
    assert len(hints) == 1 and len(blanks) == 1


def test_too_many_pages_is_refused_before_any_walk(monkeypatch):
    monkeypatch.setattr(pdf_child, "MAX_PDF_PAGES", 2)
    refused = {"error": "too_many_pages", "pages": 3}
    assert pdf_child._layer(_pdf(pages=3)) == refused
    assert pdf_child._render(_pdf(pages=3)) == refused


@pytest.mark.usefixtures("isolated")
def test_a_timeout_is_an_error_extraction_not_a_hang(monkeypatch):
    def slow(*_a, **_k):
        raise pdf_child.IsolatedRenderError("timeout")

    monkeypatch.setattr(pdf_child, "run", slow)
    for out in (extract._pdf_layer(_pdf()), extract._pdf_render(_pdf())):
        assert isinstance(out, extract.Extraction) and out.error == "pdf_render_timeout"


@pytest.mark.usefixtures("isolated")
def test_a_real_child_timeout_is_reported(monkeypatch):
    with pytest.raises(pdf_child.IsolatedRenderError) as exc:
        pdf_child.run("render", _pdf(), timeout=0.001)
    assert exc.value.code == "timeout"


@pytest.mark.usefixtures("isolated")
async def test_the_event_loop_keeps_running_during_a_render():
    """The server only waits on a pipe: a concurrent coroutine keeps ticking."""
    ticks: list[float] = []

    async def ticker():
        for _ in range(20):
            ticks.append(time.monotonic())
            await asyncio.sleep(0.02)

    data = _pdf(pages=3)
    await asyncio.gather(asyncio.to_thread(extract._pdf_render, data), ticker())
    gaps = [b - a for a, b in zip(ticks, ticks[1:], strict=False)]
    assert max(gaps) < 0.5


@pytest.mark.usefixtures("isolated")
def test_thumbnail_renders_in_the_child_and_unknown_is_none():
    jpeg = doc_thumbnails.render_first_page(_pdf("Synthetic"), "application/pdf", 120)
    assert jpeg and jpeg[:2] == b"\xff\xd8"
    assert doc_thumbnails.render_first_page(b"not a pdf", "application/pdf", 120) is None


@pytest.mark.usefixtures("isolated")
def test_whole_extract_through_the_child_excludes_raw_exports_before_rendering(monkeypatch):
    calls = []
    real = pdf_child.run

    def spy(op, content, **kw):
        calls.append(op)
        return real(op, content, **kw)

    monkeypatch.setattr(pdf_child, "run", spy)
    out = extract.extract("23andMe_export.pdf", _pdf("rs1234 rs5678 rs9012"), "application/pdf")
    assert out.excluded and calls == ["layer"]  # never rendered

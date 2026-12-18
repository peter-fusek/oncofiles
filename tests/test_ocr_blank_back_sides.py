"""A duplex scan's empty reverse is a blank page, never an orientation review.

Production (2026-12-02): a four-page scan whose pages 2 and 4 were the empty
back sides went to review with "orientation unsure on page 2, 4": a portrait
page read near-empty looked doubtful, the model was unsure, both directions
were read and both were empty. Now a PDF page that MEASURES blank (ink below
``BLANK_INK_MAX``, no text layer; the re-OCR rule) and whose upright reading
is near-empty is ``blank``: no direction question, no review. A low-ink page
that still reads as text takes the normal path; images are never measured.

Synthetic only: pages rendered here from invented lines (2031 dates), the
"vision model" is a stub, no network.
"""

from __future__ import annotations

import base64
import json

import pymupdf
import pytest

from oncofiles import config
from oncofiles.curated import extract, llm, orientation, reocr

TEXT = (
    "Ambulantna sprava\nDatum: 14.03.2031\nPacientka bez tazkosti, pokracuje v liecbe.\n"
    "Odporucanie: kontrola o tri mesiace."
)
BLANK_ANSWER = "[blank page]"
UNSURE = json.dumps({"orientation": "upright", "confident": False})


@pytest.fixture(autouse=True)
def _prefilter(monkeypatch):
    monkeypatch.setattr(config, "OCR_ORIENTATION", "prefilter")  # the production default


def _pdf(pages: list[str | None]) -> bytes:
    """Portrait pages; None = an empty page (a duplex scan's reverse)."""
    doc = pymupdf.open()
    for lines in pages:
        page = doc.new_page(width=300, height=420)
        if lines:
            y = 40
            for line in lines.split("\n"):
                page.insert_text((20, y), line, fontsize=11)
                y += 18
    data = doc.tobytes()
    doc.close()
    return data


def _ink(content) -> float:
    part = next(p for p in content if p.get("type") == "image_url")
    png = base64.b64decode(part["image_url"]["url"].split(",", 1)[1])
    with pymupdf.open(stream=png, filetype="png") as doc:
        return extract.page_ink(doc[0])


class Fake:
    """Stub model: an inked image reads as ``TEXT`` (or ``faint`` for a page
    with almost no ink), an empty one as ``BLANK_ANSWER``; the direction
    question is always unsure."""

    def __init__(self, faint: str | None = None):
        self.faint = faint
        self.orientation_calls = 0
        self.reads = 0

    def __call__(self, system, content, **kw):
        if system == orientation.ORIENTATION_PROMPT:
            self.orientation_calls += 1
            return UNSURE
        self.reads += 1
        ink = _ink(content)
        if ink >= extract.BLANK_INK_MAX:
            return TEXT
        return self.faint or BLANK_ANSWER


def _no_text_layer(monkeypatch):
    # the synthetic pages carry real text; the scans this rule is for have none
    monkeypatch.setattr(extract, "pdf_text_layer", lambda content: _NoLayer(content))


class _NoLayer:
    def __init__(self, content):
        with pymupdf.open(stream=content, filetype="pdf") as doc:
            self.pages = ["" for _ in doc]
        self.text, self.chars, self.born_digital = "", 0, False

    def is_own_text(self, _min):
        return False


def test_blank_back_sides_are_not_an_orientation_review(monkeypatch):
    _no_text_layer(monkeypatch)
    monkeypatch.setattr(extract, "_pdf_blanks", lambda c: [False, True, False, True])
    fake = Fake()
    monkeypatch.setattr(llm, "chat", fake)
    ex = extract.extract("scan.pdf", _pdf([TEXT, None, TEXT, None]), "application/pdf")
    assert ex.method == "vision"
    assert ex.rotation_source == ["prefilter", "blank", "prefilter", "blank"]
    assert set(ex.rotation) == {0} and len(ex.rotation) == len(ex.rotation_source)
    assert fake.orientation_calls == 0  # nothing to ask about an empty page
    assert fake.reads == 4  # each page read once
    assert ex.review_notes() == []
    assert ex.orientation["by_source"] == {"prefilter": 2, "blank": 2}
    assert extract.OCR_VERSION == "ocr-v7"


def test_measured_blank_pages_of_a_real_pdf():
    blanks = extract._pdf_blanks(_pdf([None, TEXT]))
    # page 1 has neither ink nor text; page 2 has a text layer, so never blank
    assert blanks == [True, False]


def test_a_low_ink_page_that_reads_as_text_takes_the_normal_path(monkeypatch):
    _no_text_layer(monkeypatch)
    monkeypatch.setattr(extract, "_pdf_blanks", lambda c: [True])
    fake = Fake(faint="Poznamka vzoroveho testu: slabo vytlaceny riadok, ziadne hodnoty.")
    monkeypatch.setattr(llm, "chat", fake)
    ex = extract.extract("scan.pdf", _pdf([None]), "application/pdf")
    assert ex.rotation_source != ["blank"]  # not blank: a page with text is decided as usual
    assert "Poznamka" in ex.text


def test_orientation_off_never_marks_blank(monkeypatch):
    monkeypatch.setattr(config, "OCR_ORIENTATION", "off")
    _no_text_layer(monkeypatch)
    monkeypatch.setattr(extract, "_pdf_blanks", lambda c: [True])
    monkeypatch.setattr(llm, "chat", Fake())
    ex = extract.extract("scan.pdf", _pdf([None]), "application/pdf")
    assert ex.rotation_source == ["off"]


def test_images_are_never_measured(monkeypatch):
    called = []
    monkeypatch.setattr(extract, "_pdf_blanks", lambda c: called.append(1) or [True])
    monkeypatch.setattr(llm, "chat", Fake())
    doc = pymupdf.open()
    doc.new_page(width=300, height=420)
    png = doc[0].get_pixmap(dpi=72).tobytes("png")
    doc.close()
    ex = extract.extract("photo.png", png, "image/png")
    assert called == [] and "blank" not in ex.rotation_source


def test_reocr_shares_the_one_ink_measure():
    assert reocr.page_ink is extract.page_ink and reocr.is_blank is extract.is_blank
    assert reocr.BLANK_INK_MAX == extract.BLANK_INK_MAX
    assert reocr.INK_DPI == extract.INK_DPI and reocr.INK_NEAR_WHITE == extract.INK_NEAR_WHITE
    assert not extract.is_blank(None, False)  # unknown ink is never blank
    assert not extract.is_blank(0.0, True)  # a text layer is never blank

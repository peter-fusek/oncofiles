"""A rotated region is read with the page turned (maintainer request 2026-12-08).

Synthetic only: invented lines dated 2031, pages rendered in the test, the
"vision model" is a stub that answers by how the image it gets is turned.
"""

from __future__ import annotations

import base64

import pymupdf
import pytest

from oncofiles import config
from oncofiles.curated import extract, llm, ocr_cache, ocr_markers, orientation, turned_read
from oncofiles.curated.indexer import parse_sidecar
from oncofiles.curated.runner import RunOptions, _held_for_unturned_region, run_curated
from tests.test_curated_runner import INBOX, NOW, FakeDrive, fake_propose

REGION = ocr_markers.ROTATED_REGION
MAIN = (
    "Prepúšťacia správa\n"
    "Dátum: 14.03.2031\n"
    "Pacientka prijatá na plánovanú kontrolu, stav stabilný.\n"
    "Odporúčanie: kontrola o tri mesiace."
)
MARGIN = "Poznámka na okraji: priniesť výsledky z ambulancie"
STAMP = "Oddelenie vnútorného lekárstva, ambulancia číslo sedem"
GARBLED = "ʎʇʎɔ [?] l/ꓨ\nuᴉqolƃ [?]"
NOTHING = f"{REGION}\n{REGION}"
QUARTER, THREE_QUARTERS = turned_read.SIDEWAYS  # clockwise turns of the page image
HALF = turned_read.UPSIDE_DOWN
PAIR = list(turned_read.SIDEWAYS)
ALL_TURNS = [*PAIR, HALF]


@pytest.fixture(autouse=True)
def _orientation_on(monkeypatch):
    monkeypatch.setattr(config, "OCR_ORIENTATION", "prefilter")  # the production default


def _reader(monkeypatch, by_angle: dict[int, str]):
    """``read`` for ``read_turned``: the answer scripted per turn; the list of
    angles asked comes back too."""
    asked: list[int] = []
    monkeypatch.setattr(orientation, "rotate_png", lambda png, deg: b"turn:%d" % deg)

    def read(image: bytes) -> str:
        angle = int(image.split(b":")[1])
        asked.append(angle)
        return by_angle.get(angle, NOTHING)

    return read, asked


# ── the turned read itself ───────────────────────────────────────────────


def test_a_sideways_region_is_read_and_replaces_the_marker(monkeypatch):
    read, asked = _reader(monkeypatch, {90: f"{REGION}\n{MARGIN}"})
    out = turned_read.read_turned(b"page", f"{MAIN}\n{REGION}", read)
    assert out.read and out.angles == [QUARTER] and out.calls == len(PAIR) and asked == PAIR
    assert not ocr_markers.has_rotated_region(out.text)
    assert out.text == f"{MAIN}\n{turned_read.OPEN}\n{MARGIN}\n{turned_read.CLOSE}"


def test_an_upside_down_region_is_found_at_the_third_turn(monkeypatch):
    read, asked = _reader(monkeypatch, {180: f"{REGION}\n{STAMP}"})
    out = turned_read.read_turned(b"page", f"{REGION}\n{MAIN}", read)
    assert out.read and out.angles == [HALF] and asked == ALL_TURNS
    assert out.text.startswith(f"{turned_read.OPEN}\n{STAMP}\n{turned_read.CLOSE}")


def test_nothing_readable_keeps_the_page_as_it_was(monkeypatch):
    read, asked = _reader(monkeypatch, {})
    answer = f"{MAIN}\n{REGION}"
    out = turned_read.read_turned(b"page", answer, read)
    assert not out.read and out.text == answer and out.angles == [] and asked == [90, 270, 180]


def test_a_turned_reading_that_fences_nothing_is_not_trusted(monkeypatch):
    # it read the (now sideways) rest of the page too: exactly what OCR must not do
    read, _ = _reader(monkeypatch, {90: f"{GARBLED}\n{MARGIN}", 270: GARBLED, 180: GARBLED})
    answer = f"{MAIN}\n{REGION}"
    out = turned_read.read_turned(b"page", answer, read)
    assert not out.read and out.text == answer


def test_lines_the_upright_reading_holds_are_not_added_again(monkeypatch):
    again = MAIN.replace("stav stabilný", "stav stabilny")  # the same lines, read once more
    read, _ = _reader(monkeypatch, {90: f"{REGION}\n{again}\n{MARGIN}\n{MARGIN}"})
    out = turned_read.read_turned(b"page", f"{MAIN}\n{REGION}", read)
    block = out.text.split(turned_read.OPEN)[1].split(turned_read.CLOSE)[0].strip()
    assert block == MARGIN  # once, and nothing of the page's own text


def test_a_turned_reading_of_only_known_lines_adds_nothing(monkeypatch):
    read, _ = _reader(monkeypatch, {90: f"{REGION}\n{MAIN}", 270: NOTHING, 180: NOTHING})
    out = turned_read.read_turned(b"page", f"{MAIN}\n{REGION}", read)
    assert not out.read


def test_of_the_two_sideways_turns_only_the_better_one_is_kept(monkeypatch):
    read, asked = _reader(monkeypatch, {90: f"{REGION}\nab cd [?] [?]", 270: f"{REGION}\n{MARGIN}"})
    out = turned_read.read_turned(b"page", f"{MAIN}\n{REGION}", read)
    assert out.angles == [270] and asked == [90, 270]
    assert MARGIN in out.text and "ab cd" not in out.text


def test_several_markers_are_also_read_upside_down(monkeypatch):
    read, asked = _reader(monkeypatch, {90: f"{REGION}\n{MARGIN}", 180: f"{REGION}\n{STAMP}"})
    out = turned_read.read_turned(b"page", f"{REGION}\n{MAIN}\n{REGION}", read)
    assert out.angles == [QUARTER, HALF] and asked == ALL_TURNS
    assert MARGIN in out.text and STAMP in out.text
    assert not ocr_markers.has_rotated_region(out.text)
    assert out.text.count(turned_read.OPEN) == 2 == out.text.count(turned_read.CLOSE)


def test_a_page_that_is_all_region_needs_no_fence_in_the_turned_reading(monkeypatch):
    read, _ = _reader(monkeypatch, {270: MAIN})
    out = turned_read.read_turned(b"page", REGION, read)
    assert out.read and out.angles == [270] and MAIN.splitlines()[2] in out.text


def test_the_handwriting_line_charts_and_markers_never_count_as_new_text(monkeypatch):
    noise = f"[handwritten]\n{REGION}\n[chart: os x 0 5 10]\n[rotated stamp]"
    read, _ = _reader(monkeypatch, {90: noise, 270: noise, 180: noise})
    assert not turned_read.read_turned(b"page", f"{MAIN}\n{REGION}", read).read


def test_a_few_stray_characters_are_not_a_reading(monkeypatch):
    read, _ = _reader(monkeypatch, {90: f"{REGION}\n7 [?]", 270: f"{REGION}\n- 12", 180: NOTHING})
    assert not turned_read.read_turned(b"page", f"{MAIN}\n{REGION}", read).read


def test_block_markers_are_no_rotation_marker_and_no_chart():
    block = f"{turned_read.OPEN}\n{MARGIN}\n{turned_read.CLOSE}"
    assert not ocr_markers.has_rotated_region(block)
    assert not ocr_markers.has_rotated_stamp(block) and not ocr_markers.has_chart(block)
    assert ocr_markers.strip_charts(block) == block
    # no rotated-region penalty in the readability score
    assert orientation.score_reading(block) >= orientation.score_reading(MARGIN)


# ── ingest ───────────────────────────────────────────────────────────────


def _portrait_png() -> bytes:
    doc = pymupdf.open()
    page = doc.new_page(width=220, height=300)
    for n, line in enumerate(("Sprava", "14.03.2031", "Kontrola o tri mesiace")):
        page.insert_text((20, 30 + 18 * n), line, fontsize=11)
    page.insert_text((200, 280), "okraj", fontsize=9, rotate=90)
    png = page.get_pixmap(dpi=80).tobytes("png")
    doc.close()
    return png


class TurnedVision:
    """The upright page reads as MAIN plus a marker; turned by ``region_at``
    the margin note is readable; any other way nothing is."""

    def __init__(self, upright: bytes, region_at: int | None = 90):
        self.sizes = {
            k: self._key(orientation.rotate_png(upright, k)) for k in orientation.ROTATIONS
        }
        self.region_at = region_at
        self.turns: list[int] = []
        self.prompts: set[str] = set()

    @staticmethod
    def _key(png: bytes):
        pix = pymupdf.Pixmap(png)
        return pix.width, pix.height, pix.samples

    def __call__(self, system, content, **kw):
        assert system != orientation.ORIENTATION_PROMPT, "no direction question expected"
        self.prompts.add(system)
        part = next(p for p in content if p.get("type") == "image_url")
        got = self._key(base64.b64decode(part["image_url"]["url"].split(",", 1)[1]))
        turn = next(k for k, v in self.sizes.items() if v == got)
        self.turns.append(turn)
        if turn == 0:
            return f"{MAIN}\n{REGION}"
        return f"{REGION}\n{MARGIN}" if turn == self.region_at else NOTHING


def test_ingest_reads_the_region_turned_and_needs_no_review(monkeypatch):
    png = _portrait_png()
    vision = TurnedVision(png)
    monkeypatch.setattr(llm, "chat", vision)
    ex = extract._vision_extraction([png], 1)
    assert vision.turns == [0, 90, 270]
    assert len(vision.prompts) == 1  # the turned readings are the same request
    assert ex.rotated_region_pages == [] and ex.review_notes() == []
    assert ex.turned_tried_pages == [1] and ex.turned_read_pages == [1]
    assert ex.turned_calls == 2
    assert ex.rotation == [0] and ex.rotation_source == [orientation.SOURCE_PREFILTER]
    assert MARGIN in ex.text and REGION not in ex.text
    assert ex.ocr_version == "ocr-v7" == extract.OCR_VERSION
    front = ex.front_matter()
    assert front["rotated_region"] is False
    assert front["turned_tried_pages"] == [1] and front["turned_read_pages"] == [1]


def test_an_unreadable_region_still_goes_to_review_and_records_the_try(monkeypatch):
    png = _portrait_png()
    vision = TurnedVision(png, region_at=None)
    monkeypatch.setattr(llm, "chat", vision)
    ex = extract._vision_extraction([png], 1)
    assert vision.turns == [0, 90, 270, 180]
    assert ex.rotated_region_pages == [1] and ex.turned_read_pages == []
    assert ex.review_notes() == ["rotated region on page 1: not read"]
    front = ex.front_matter()
    assert front["rotated_region"] is True and front["turned_tried_pages"] == [1]
    assert "turned_read_pages" not in front


def test_the_rollback_env_restores_the_previous_reading(monkeypatch):
    monkeypatch.setattr(config, "OCR_TURNED_READ", False)
    png = _portrait_png()
    vision = TurnedVision(png)
    monkeypatch.setattr(llm, "chat", vision)
    ex = extract._vision_extraction([png], 1)
    assert vision.turns == [0]
    assert ex.rotated_region_pages == [1] and ex.turned_tried_pages == []
    assert ex.ocr_version == "ocr-v6" == extract.OCR_VERSION_NO_TURNED_READ
    assert not {"turned_tried_pages", "turned_read_pages"} & set(ex.front_matter())
    assert extract.ingest_config()["ocr_version"] == "ocr-v6"


def test_orientation_off_skips_the_turned_read(monkeypatch):
    monkeypatch.setattr(config, "OCR_ORIENTATION", "off")
    png = _portrait_png()
    vision = TurnedVision(png)
    monkeypatch.setattr(llm, "chat", vision)
    ex = extract._vision_extraction([png], 1)
    assert vision.turns == [0] and ex.rotated_region_pages == [1]


def test_a_page_without_a_marker_costs_no_extra_call(monkeypatch):
    png = _portrait_png()
    calls: list[int] = []

    def chat(system, content, **kw):
        calls.append(1)
        return MAIN

    monkeypatch.setattr(llm, "chat", chat)
    ex = extract._vision_extraction([png], 1)
    assert len(calls) == 1 and ex.turned_tried_pages == [] and ex.text.endswith(MAIN)
    assert not {"turned_tried_pages", "turned_read_pages"} & set(ex.front_matter())


def test_the_ocr_cache_keeps_the_new_fields():
    ex = extract.Extraction(
        "text", "vision", len(PAIR), "qwen-test", rotation=[0] * len(PAIR),
        rotation_source=["prefilter"] * len(PAIR),
        ocr_version=extract.OCR_VERSION, turned_tried_pages=[2], turned_read_pages=[2],
    )  # fmt: skip
    back = ocr_cache.from_cached("text", ocr_cache.meta_of(ex))
    assert back.turned_tried_pages == [2] and back.turned_read_pages == [2]
    old = {k: v for k, v in ocr_cache.meta_of(ex).items() if not k.startswith("turned_")}
    assert ocr_cache.from_cached("text", old).turned_tried_pages == []  # a reading stored before


# ── inbox files held before the turned read existed ──────────────────────

HELD = "rotated region on page 2, 4: not read"


def test_only_a_region_only_hold_without_a_try_is_read_again(monkeypatch):
    front = 'ocr_version: "ocr-v6"\nreview_needed: true\n'
    assert _held_for_unturned_region([HELD], front)
    assert not _held_for_unturned_region([HELD], front + "turned_tried_pages: [2, 4]\n")
    assert not _held_for_unturned_region([HELD, "no valid clinical date"], front)
    assert not _held_for_unturned_region([], front)
    monkeypatch.setattr(config, "OCR_TURNED_READ", False)
    assert not _held_for_unturned_region([HELD], front)
    monkeypatch.setattr(config, "OCR_TURNED_READ", True)
    monkeypatch.setattr(config, "OCR_ORIENTATION", "off")
    assert not _held_for_unturned_region([HELD], front)


def _vision(**fields):
    def vision_extract(name, content, mime="", *, min_text_chars=100):
        base = {"rotation": [0], "rotation_source": ["prefilter"]}
        kw = {**base, **fields, "ocr_version": extract.ocr_version()}
        return extract.Extraction(content.decode(), "vision", 1, "qwen-test", **kw)

    return vision_extract


def _run(d, vision_extract):
    r = run_curated(d, d.root, RunOptions(now=NOW, run_id="t", dry_run=False),
                    extract_fn=vision_extract, propose_fn=fake_propose)  # fmt: skip
    docs = [x for x in r.documents if x["source"] == "scan_001.pdf"]
    return r, (docs[0] if docs else None)


def _sidecar_front(d):
    text = d.items[d.find(d.folder[INBOX], "scan_001.pdf.md")]["content"].decode()
    return parse_sidecar(text)[0]


def test_a_file_held_before_is_read_again_and_filed(monkeypatch):
    d = FakeDrive()
    d.add("scan_001.pdf", d.folder[INBOX], b"VYSLEDKY 05.08.2026")
    monkeypatch.setattr(config, "OCR_TURNED_READ", False)  # how it was read before
    _, doc = _run(d, _vision(rotated_region_pages=[1]))
    assert doc["result"] == "review_needed"
    assert "turned_tried_pages" not in _sidecar_front(d)
    r, doc = _run(d, _vision(rotated_region_pages=[1]))
    assert doc is None and len(r.awaiting_review) == 1  # switched off: it waits

    monkeypatch.setattr(config, "OCR_TURNED_READ", True)
    calls = len(PAIR)
    r, doc = _run(d, _vision(turned_tried_pages=[1], turned_read_pages=[1], turned_calls=calls))
    assert doc["result"] == "filed" and r.awaiting_review == []
    assert r.ocr["turned_tried_pages"] == 1 == r.ocr["turned_read_pages"]
    assert r.ocr["turned_read_calls"] == calls


def test_a_region_nothing_could_be_read_from_waits_after_one_try(monkeypatch):
    d = FakeDrive()
    d.add("scan_001.pdf", d.folder[INBOX], b"VYSLEDKY 05.08.2026")
    monkeypatch.setattr(config, "OCR_TURNED_READ", False)
    _run(d, _vision(rotated_region_pages=[1]))
    monkeypatch.setattr(config, "OCR_TURNED_READ", True)
    calls: list[int] = []
    tried = _vision(rotated_region_pages=[1], turned_tried_pages=[1])

    def counting(name, content, mime="", *, min_text_chars=100):
        calls.append(1)
        return tried(name, content, mime, min_text_chars=min_text_chars)

    _, doc = _run(d, counting)
    assert doc["result"] == "review_needed" and calls == [1]
    assert _sidecar_front(d)["turned_tried_pages"] == [1]
    r, doc = _run(d, counting)
    assert doc is None and calls == [1] and len(r.awaiting_review) == 1  # never read twice for it


def test_a_reocr_rewrite_drops_the_keys_of_the_earlier_reading():
    from datetime import UTC, datetime

    from oncofiles.curated import reocr

    old = (
        "---\nrotated_region: false\nturned_tried_pages: [1]\nturned_read_pages: [1]\n---\n\n"
        f"<!-- page 1 -->\n{MAIN}\n{turned_read.OPEN}\n{MARGIN}\n{turned_read.CLOSE}\n"
    )
    rr = reocr.Reread([MAIN], "vision2", "m")
    new = reocr.rewrite_sidecar(old, rr, previous_engine="", now=datetime(2031, 1, 2, tzinfo=UTC))
    assert "turned_tried_pages" not in new and "turned_read_pages" not in new


# ── a model echo of our control token is never page text (2026-12-15) ─────


def test_an_echoed_reasoning_marker_is_never_a_turned_reading(monkeypatch):
    # A turned page with nothing to read: the model echoed the last line of its
    # system message. Before the fix it passed both guards and was stored.
    echo = f"{REGION}\n{llm.REASONING_OFF_MARKER}"
    read, _ = _reader(monkeypatch, {90: echo, 270: echo, 180: echo})
    answer = f"{MAIN}\n{REGION}"
    out = turned_read.read_turned(b"page", answer, read)
    assert not out.read and out.text == answer
    assert llm.REASONING_OFF_MARKER not in out.text


def test_strip_think_drops_an_echoed_reasoning_marker():
    assert llm.strip_think(f"{llm.REASONING_OFF_MARKER}\nText strany") == "Text strany"
    assert llm.strip_think(f"Riadok {llm.REASONING_OFF_MARKER}") == "Riadok"


def test_a_turned_reading_holding_the_marker_is_refused_even_with_text(monkeypatch):
    # (a) a reading that carries the echoed marker is never trusted, whatever
    # else it holds; the upright page stays as it was.
    tainted = f"{REGION}\n{llm.REASONING_OFF_MARKER}\n{MARGIN}"
    read, _ = _reader(monkeypatch, {90: tainted, 270: tainted, 180: tainted})
    answer = f"{MAIN}\n{REGION}"
    out = turned_read.read_turned(b"page", answer, read)
    assert not out.read and out.text == answer

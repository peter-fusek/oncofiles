"""A rotated region is read with the page turned (maintainer request 2026-12-08).

The OCR prompt tells the local model never to read text printed sideways or
upside down relative to the rest of the page (it invents digits there, #609)
and to write ``[rotated region]`` instead. Until now such a page went to a
person's review with the region unread, although a person would simply turn
the sheet. ``read_turned`` does that: the SAME page image is turned locally
and read again by the same local model with the same request, so the region
is upright in the turned reading (and the rest of the page is what the model
now fences).

Per page with a ``[rotated region]`` marker:

1. The page is read turned by 90° and by 270° (a sideways region is upright
   in one of them); the better reading is kept (``orientation.score_reading``
   of its new text, then its length). When neither adds text, or the page has
   several markers, it is also read turned by 180° (an upside-down region).
2. From a turned reading only NEW text counts: the handwriting line, chart
   blocks and rotation markers are dropped, and so is every line the upright
   reading already holds (compared folded, ``SAME_LINE_RATIO``).
3. Guards (all must hold, else that angle adds nothing):
   - the new text has at least ``MIN_NEW_CHARS`` letters / digits and a
     ``score_reading`` of at least ``MIN_NEW_SCORE``;
   - when the upright reading holds real text of its own (at least
     ``FENCE_MIN_UPRIGHT_CHARS``), the turned reading must fence it with a
     ``[rotated region]`` marker of its own: a reading that fences nothing
     read the sideways rest of the page too, which is exactly what the rule
     above forbids, so nothing of it is trusted.
4. Accepted text replaces the first marker as a block
   ``[turned text]`` … ``[/turned text]``; the page's other markers are
   dropped (the turned readings covered the whole page). Nothing accepted:
   the page text is unchanged and the page goes to review as before.

Pure functions around one callable (``read(png) -> text``, one transcription
call); no I/O of its own, no DB, nothing logged but counts by the caller.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field

from oncofiles.curated import llm, ocr_markers, orientation

SIDEWAYS = (90, 270)
UPSIDE_DOWN = 180
MIN_NEW_CHARS = 8  # letters and digits a turned reading must add
MIN_NEW_SCORE = 1  # ``orientation.score_reading`` of the added text
SAME_LINE_RATIO = 0.85  # a turned line this close to an upright line is not new
SAME_LINE_MIN_CHARS = 8  # shorter lines are compared exactly only
FENCE_MIN_UPRIGHT_CHARS = 40  # upright text of its own that a turned reading must fence
OPEN = "[turned text]"
CLOSE = "[/turned text]"

_ALNUM = re.compile(r"[^\W_]")
_FOLD = re.compile(r"[\W_]+")


@dataclass
class Turned:
    text: str  # the page text: with the block when ``read``, else unchanged
    read: bool = False  # some turned reading added text
    calls: int = 0  # transcription calls made (turned readings)
    angles: list[int] = field(default_factory=list)  # clockwise degrees whose text was kept


def _fold(line: str) -> str:
    """A line as compared: NFC, case folded, ``[?]`` dropped, punctuation and
    spacing collapsed."""
    body = unicodedata.normalize("NFC", line or "").replace("[?]", " ").casefold()
    return _FOLD.sub(" ", body).strip()


def _own_text(reading: str | None) -> str:
    """A reading without the handwriting line, chart blocks and rotation markers."""
    text = reading or ""
    if text.lower().startswith("[handwritten]"):
        text = text.split("\n", 1)[1] if "\n" in text else ""
    text = ocr_markers.strip_charts(text).replace(ocr_markers.CHART_PLACEHOLDER, "")
    # a model echo of our own control token is never page text (2026-12-15)
    text = text.replace(llm.REASONING_OFF_MARKER, "")
    return ocr_markers.strip_rotation_markers(text)


def _alnum(text: str) -> int:
    return len(_ALNUM.findall(text or ""))


def new_lines(turned: str | None, known: list[str]) -> list[str]:
    """Lines of a turned reading that ``known`` (folded lines) does not hold,
    in reading order, each once."""
    seen = set(known)
    long_known = [k for k in seen if len(k) >= SAME_LINE_MIN_CHARS]
    out: list[str] = []
    for raw in _own_text(turned).splitlines():
        folded = _fold(raw)
        if not folded or folded in seen:
            continue
        if len(folded) >= SAME_LINE_MIN_CHARS and difflib.get_close_matches(
            folded, long_known, n=1, cutoff=SAME_LINE_RATIO
        ):
            continue
        seen.add(folded)
        long_known.append(folded)
        out.append(raw.rstrip())
    return out


def _candidate(reading: str | None, known: list[str], upright_chars: int) -> list[str]:
    """The lines one turned reading adds, or [] when a guard refuses it."""
    if llm.REASONING_OFF_MARKER in (reading or ""):
        return []  # the model echoed its system message: nothing of it is a reading
    if upright_chars >= FENCE_MIN_UPRIGHT_CHARS and not ocr_markers.has_rotated_region(reading):
        return []  # it read the sideways rest of the page too: nothing is trusted
    lines = new_lines(reading, known)
    text = "\n".join(lines)
    if _alnum(text) < MIN_NEW_CHARS or orientation.score_reading(text) < MIN_NEW_SCORE:
        return []
    return lines


def read_turned(png: bytes, answer: str, read: Callable[[bytes], str]) -> Turned:
    """Read the rotated region(s) of one page. ``png``: the page image as it
    was read; ``answer``: its reading (without the handwriting line), holding
    at least one ``[rotated region]`` marker; ``read``: one transcription call."""
    markers = ocr_markers.count_rotated_regions(answer)
    if not markers:
        return Turned(answer)
    upright = _own_text(answer)
    known = [f for f in (_fold(line) for line in upright.splitlines()) if f]
    upright_chars = _alnum(upright)
    out = Turned(answer)
    kept: list[list[str]] = []

    def attempt(angle: int) -> list[str]:
        out.calls += 1
        return _candidate(read(orientation.rotate_png(png, angle)), known, upright_chars)

    best: tuple[tuple[int, int], int, list[str]] | None = None
    for angle in SIDEWAYS:
        lines = attempt(angle)
        if not lines:
            continue
        text = "\n".join(lines)
        rank = (orientation.score_reading(text), _alnum(text))
        if best is None or rank > best[0]:
            best = (rank, angle, lines)
    if best is not None:
        out.angles.append(best[1])
        kept.append(best[2])
        known = known + [_fold(line) for line in best[2]]
    if best is None or markers > 1:
        lines = attempt(UPSIDE_DOWN)
        if lines:
            out.angles.append(UPSIDE_DOWN)
            kept.append(lines)
    if not kept:
        return out
    block = "\n".join(f"{OPEN}\n" + "\n".join(lines) + f"\n{CLOSE}" for lines in kept)
    out.text = ocr_markers.replace_rotated_regions(answer, block)
    out.read = True
    return out

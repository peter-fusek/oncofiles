"""Text extraction ladder for curated folders (#562, OCR decision #565).

1. **Text layer** — PDF text via PyMuPDF, only when every page is
   born-digital (``born_digital``: no invisible text, no page-sized raster
   image; the same rule as re-OCR, #931) and it holds ``>= min_text_chars``
   → done. A scanner's own OCR layer over a scan is OCR of unknown quality,
   so such a PDF is read like any scan.
2. **Vision** — every page rendered to PNG and read by the *local* vision
   model (no tesseract, no cloud OCR). Handwriting and photos always land here.
   Each page's orientation is decided first and the image rotated locally
   (``orientation``, #609; an explicit EXIF / PDF rotation or a portrait page
   needs no model call, #882); charts are fenced as ``[chart: …]`` and never read
   as data (``ocr_markers``). A chart, a rotated region or an unsure
   orientation sends the document to review (``review_notes``); a confident
   rotation alone does not. A page answering near-empty although nearly all
   its completion was reasoning is asked once more with thinking off
   (``retry_near_empty``, #806 shared with re-OCR, #931). Every call is sent
   with thinking off through the reasoning marker (``ocr_mode``, #1044;
   rollback ``LOCAL_LLM_OCR_REASONING_MARKER=false``).

Plain-text sources (``.md``, ``.txt``, ``.csv``, ``.json``) are decoded as-is.
Google Docs and Slides are exported by Drive as plain text, Sheets as CSV
(``NATIVE_EXPORT``); other Google-native types (Forms, Drawings…) get no
extraction and stay in the inbox.
Anything else is reported as unsupported so the file stays in the inbox.
"""

from __future__ import annotations

import base64
import logging
import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field

from oncofiles import cloud_guard, config
from oncofiles.curated import (
    call_budget,
    llm,
    llm_input,
    ocr_markers,
    ocr_mode,
    orientation,
    turned_read,
)

logger = logging.getLogger(__name__)

TEXT_EXTS = {"md", "txt", "csv", "json"}
IMAGE_EXTS = {"jpg", "jpeg", "png", "heic", "heif", "tif", "tiff", "webp", "bmp", "gif"}
GOOGLE_NATIVE_PREFIX = "application/vnd.google-apps."
# Google-native type → the format Drive exports it to (a read, never a write).
NATIVE_EXPORT = {
    "application/vnd.google-apps.document": "text/plain",
    "application/vnd.google-apps.presentation": "text/plain",
    "application/vnd.google-apps.spreadsheet": "text/csv",
}
MAX_VISION_PAGES = 40
RENDER_DPI = 150

# Bump on ANY change to OCR_SYSTEM_PROMPT or to how a page is prepared for the
# model (orientation, #609). Written to the sidecar as ``ocr_version``; a
# sidecar without it was read before #609 (``ocr-v1``). ocr-v3: the #882
# orientation pre-filter (EXIF / PDF rotation, portrait = upright). ocr-v4
# (#931): a PDF whose text layer is not born-digital is vision-read, and a
# near-empty reasoning-heavy page answer is retried once with thinking off.
# ocr-v5 (#1044): every OCR call is sent with thinking off through the
# reasoning marker (ocr_mode); the request changed, so transcripts may.
# ocr-v6: a measured blank PDF page (``is_blank``) whose upright reading is
# near-empty is a blank back side: no direction question, never a review.
# A prompt variant behind a switch (default off, default request unchanged) is
# recorded as a suffix instead of a bump: ``+stamp`` (#1092), ``+hand`` (#1096).
# ocr-v7 (maintainer request 2026-12-08): a page whose reading holds a
# ``[rotated region]`` is read again turned (``turned_read``) and the text
# found there is added. With the rollback ``LOCAL_LLM_OCR_TURNED_READ=false``
# a reading is the ocr-v6 one and is recorded as such (``ocr_version``).
OCR_VERSION = "ocr-v7"
OCR_VERSION_NO_TURNED_READ = "ocr-v6"

# #806, shared by ingest and re-OCR (#931); thresholds may only become stricter
NEAR_EMPTY_CHARS = 50  # a page answer with fewer stripped characters is near-empty
# #806 ink density (shared by ingest and re-OCR): a page rendered in grey at
# ``INK_DPI``; a pixel at or above ``INK_NEAR_WHITE`` is paper. A page with less
# ink than ``BLANK_INK_MAX`` and no text layer is a likely blank back side.
INK_DPI = 36  # render dpi of the ink-density measure (cheap, never sent to the model)
INK_NEAR_WHITE = 230  # grey level (0-255) at or above which a pixel counts as paper
BLANK_INK_MAX = 0.005  # a page with less ink (share of pixels) and no text layer is blank
RETRY_REASONING_RATIO = 0.8  # near-empty answer with reasoning/completion above this → 1 retry
# the retry's per-call mode: thinking off through the reasoning marker, nothing global
RETRY_MODE = dict(ocr_mode.MARKER_MODE)
MIN_OWN_TEXT_CHARS = 100  # re-OCR's floor for a born-digital text layer

OCR_SYSTEM_PROMPT = (
    "You are an OCR engine for Slovak and Czech medical documents. Transcribe ALL text "
    "on the page exactly as written, in the original language, including headers, "
    "dates, names, stamps, values, units and reference ranges. Preserve line breaks and "
    "table rows. Mark uncertain readings with [?]. Do not summarise, translate or "
    "interpret. If the page is handwritten, start your answer with the line "
    "'[handwritten]'. Output only the transcription.\n\n"
    "Digits: never guess. A wrong digit is worse than a gap: when any digit of a value "
    "is not clearly legible, write the value followed by [?].\n"
    "Charts and graphs (trend plots, ECG or monitor strips, growth curves, bar charts): "
    "put everything that belongs to the chart into ONE block [chart: ...] with its title, "
    "axis labels and axis tick labels exactly as printed. Never read a value off a plotted "
    "line, bar or point, and never write such a value anywhere. Tables, results and "
    "captions printed outside the chart stay normal text.\n"
    "Text turned sideways or upside down relative to the rest of the page: do not read "
    "it; write the line [rotated region] in its place.\n"
    "Examples:\n"
    "A trend plot of a tumour marker with tick marks 0, 5 and 10 and months under it:\n"
    "[chart: Vývoj CEA; y: ug/l 0 5 10; x: 03/2027 06/2027 09/2027]\n"
    "An ECG strip with the time printed above it:\n"
    "Záznam 14.03.2027 10:12\n"
    "[chart: EKG; y: mV; waveform trace]\n"
    "A results table next to a chart (the table is normal text):\n"
    "Leukocyty 6,37 G/l 4,0 - 11\n"
    "[chart: Leukocyty v čase; y: G/l 0 5 10 15]\n"
    "A smudged digit:\n"
    "Hemoglobín 132 [?] g/l 120 - 160\n"
    "A stamp printed upside down in a corner:\n"
    "[rotated region]"
)


# The stamp variant of the OCR prompt (``config.OCR_STAMP_MARKER``, maintainer
# 2026-12-02): a turned stamp is not content. The default prompt above stays
# byte-identical; ``ocr_system_prompt`` picks one per call.
_REGION_RULE = (
    "Text turned sideways or upside down relative to the rest of the page: do not read "
    "it; write the line [rotated region] in its place.\n"
)
_STAMP_RULE = (
    "A stamp, signature, logo, barcode or QR code printed turned or slanted: do not read "
    "it; write the line [rotated stamp] in its place (never [rotated region]).\n"
)
_STAMP_EXAMPLE_OLD = "A stamp printed upside down in a corner:\n[rotated region]"
_STAMP_EXAMPLE_NEW = (
    "A stamp printed upside down in a corner:\n[rotated stamp]\n"
    "A paragraph printed sideways along the margin:\n[rotated region]"
)
assert OCR_SYSTEM_PROMPT.count(_REGION_RULE) == 1
assert OCR_SYSTEM_PROMPT.count(_STAMP_EXAMPLE_OLD) == 1
OCR_SYSTEM_PROMPT_STAMP = OCR_SYSTEM_PROMPT.replace(
    _REGION_RULE, _REGION_RULE + _STAMP_RULE
).replace(_STAMP_EXAMPLE_OLD, _STAMP_EXAMPLE_NEW)


# The strict handwriting variant (``config.OCR_STRICT_HANDWRITING``, #1096): a
# printed report in a typewriter-style font was flagged ``[handwritten]`` as a
# whole. Only the MAIN text counts; the default prompt stays byte-identical.
_HAND_RULE = "If the page is handwritten, start your answer with the line '[handwritten]'. "
_HAND_RULE_STRICT = (
    "If the MAIN text of the page is handwritten, start your answer with the line "
    "'[handwritten]'. A handwritten signature, initials, a date or a short note beside "
    "printed or typed text, and a stamp, do not count. Typewriter and other monospace "
    "fonts are printed text, not handwriting. "
)
assert OCR_SYSTEM_PROMPT.count(_HAND_RULE) == 1

# #1516 (maintainer 2026-12-20, LLM-first): the script rule, one sentence after
# the digits rule (``config.OCR_SCRIPT_RULE``); the default prompt stays
# byte-identical. The model is asked; code never rewrites a letter.
_DIGITS_RULE_END = "write the value followed by [?].\n"
_SCRIPT_RULE = (
    "Letters: write every word only with the letters of its own alphabet. A Slovak or "
    "Czech word is written in Latin letters only, never with a look-alike Cyrillic or "
    "Greek letter inside it.\n"
)
assert OCR_SYSTEM_PROMPT.count(_DIGITS_RULE_END) == 1


def stamp_marker_on(stamp: bool | None = None) -> bool:
    return config.OCR_STAMP_MARKER if stamp is None else bool(stamp)


def strict_handwriting_on(hand: bool | None = None) -> bool:
    return config.OCR_STRICT_HANDWRITING if hand is None else bool(hand)


def script_rule_on(script: bool | None = None) -> bool:
    return config.OCR_SCRIPT_RULE if script is None else bool(script)


def script_retry_on(retry: bool | None = None) -> bool:
    return config.OCR_SCRIPT_RETRY if retry is None else bool(retry)


def ocr_system_prompt(
    stamp: bool | None = None, hand: bool | None = None, script: bool | None = None
) -> str:
    """The OCR system prompt: the stamp variant when ``stamp`` (None = the
    runtime env ``LOCAL_LLM_OCR_STAMP_MARKER``), with the strict handwriting
    rule when ``hand`` (None = ``LOCAL_LLM_OCR_STRICT_HANDWRITING``) and the
    script rule when ``script`` (None = ``LOCAL_LLM_OCR_SCRIPT_RULE``, #1516);
    with all off the default, unchanged."""
    prompt = OCR_SYSTEM_PROMPT_STAMP if stamp_marker_on(stamp) else OCR_SYSTEM_PROMPT
    if strict_handwriting_on(hand):
        prompt = prompt.replace(_HAND_RULE, _HAND_RULE_STRICT)
    if script_rule_on(script):
        prompt = prompt.replace(_DIGITS_RULE_END, _DIGITS_RULE_END + _SCRIPT_RULE)
    return prompt


def turned_read_on() -> bool:
    """Rotated regions are read turned (``config.OCR_TURNED_READ``, default on)."""
    return bool(config.OCR_TURNED_READ)


def ocr_version(
    stamp: bool | None = None,
    hand: bool | None = None,
    script: bool | None = None,
    script_retry: bool | None = None,
) -> str:
    """``OCR_VERSION`` (``OCR_VERSION_NO_TURNED_READ`` while the turned read is
    switched off), with ``+stamp`` when the stamp variant read the page,
    ``+hand`` when the strict handwriting rule did, ``+script`` when the
    script rule did and ``+script-retry`` when a mixed-script page may be read
    again (#1516)."""
    return (
        (OCR_VERSION if turned_read_on() else OCR_VERSION_NO_TURNED_READ)
        + ("+stamp" if stamp_marker_on(stamp) else "")
        + ("+hand" if strict_handwriting_on(hand) else "")
        + ("+script" if script_rule_on(script) else "")
        + ("+script-retry" if script_retry_on(script_retry) else "")
    )


def ingest_config() -> dict:
    """What an ingest reading made NOW depends on besides the file (#1137 OCR
    cache key): the OCR version with its variant suffixes, the per-call
    request mode (with the #1044 rollback env folded in), the retry mode, the
    orientation mode, the model and the render dpi; plus, only when set, the
    OCR answer budget and the truncation guard (#1589, ``call_budget``).
    JSON-serialisable.
    #1162: ``model`` is the ingest transcription's model (``llm.model_for``:
    LOCAL_LLM_MODEL unless ``LOCAL_LLM_MODEL_OCR`` routes it); an
    ``orientation_model`` key is added only when the direction question goes
    to another model, so the key is unchanged while nothing is routed."""
    model = llm.model_for("ocr_ingest")
    orient = llm.model_for("orientation")
    return {
        "ocr_version": ocr_version(),
        "ingest_mode": ocr_mode.ingest_mode(),
        "retry_mode": dict(RETRY_MODE),
        "orientation": orientation.mode(),
        "model": model,
        **({"orientation_model": orient} if orient != model else {}),
        "dpi": RENDER_DPI,
        # #1589: a set OCR answer budget and the truncation guard, each only
        # when set (the key is unchanged while both are unset)
        **call_budget.cache_config(),
    }


# #1096 sanity check of a page the model flagged ``[handwritten]``: a long page
# that reads as ordinary words with (almost) no uncertain line is far more
# likely print (a typewriter font) than handwriting, which the local model
# reads with gaps. Thresholds are a first guess, to be benched with
# ``curated_reocr_compare`` (they only ever decide whether a flag is trusted).
HAND_DOUBT_MIN_CHARS = 1200  # stripped characters of the page's reading
HAND_DOUBT_MIN_SCORE = 120  # ``orientation.score_reading`` of that reading
HAND_DOUBT_MAX_UNCERTAIN = 2  # ``[?]`` marks at most


def handwriting_doubtful(text: str | None) -> bool:
    """Is a page the model flagged as handwritten more likely print (#1096)?
    ``text``: the page's reading without the ``[handwritten]`` line. Pure."""
    body = ocr_markers.strip_charts(text or "").strip()
    return (
        len(body) >= HAND_DOUBT_MIN_CHARS
        and body.count("[?]") <= HAND_DOUBT_MAX_UNCERTAIN
        and orientation.score_reading(body) >= HAND_DOUBT_MIN_SCORE
    )


def split_handwriting(
    flagged: list[int], texts: list[str], hand: bool | None = None
) -> tuple[list[int], list[int]]:
    """(trusted, doubtful) 1-based handwritten pages. Doubtful pages
    (``handwriting_doubtful``) are only set apart while the strict rule is on
    (``hand``, None = the runtime env); with it off every flag is trusted, as
    before. ``texts``: 0-based page readings."""
    if not strict_handwriting_on(hand):
        return list(flagged), []
    doubtful = [i for i in flagged if 0 < i <= len(texts) and handwriting_doubtful(texts[i - 1])]
    return [i for i in flagged if i not in doubtful], doubtful


@dataclass
class Extraction:
    text: str
    method: str  # text_layer | vision | plain | none
    pages: int
    engine: str
    handwritten: bool = False
    error: str | None = None
    # 1-based pages the model reported as handwritten (vision only): the
    # unreliable-transcription rule applies to these pages, not the whole
    # document (a printed report with a handwritten signature page)
    handwritten_pages: list[int] = field(default_factory=list)
    # #609, vision only (empty / False otherwise): per page, the clockwise
    # rotation applied before reading and how it was decided
    # (``orientation.SOURCE_*``); 1-based pages with a chart block or a
    # rotated region; the OCR prompt version.
    rotation: list[int] = field(default_factory=list)
    rotation_source: list[str] = field(default_factory=list)
    chart_pages: list[int] = field(default_factory=list)
    rotated_region_pages: list[int] = field(default_factory=list)
    ocr_version: str | None = None
    # pages with a ``[rotated stamp]`` (stamp variant only): recorded, never a review
    rotated_stamp_pages: list[int] = field(default_factory=list)
    # #1096 (strict handwriting rule only): pages the model flagged handwritten
    # that read like print (``handwriting_doubtful``); recorded, not trusted
    handwritten_doubtful_pages: list[int] = field(default_factory=list)
    # #882: ``orientation.tally`` of this extraction (model direction questions
    # vs pages decided without one) plus ``timing`` (seconds, tokens, p50 /
    # p95) and the per-page ``calls`` of the questions asked; counts only,
    # never the answer text, never written to a sidecar.
    orientation: dict = field(default_factory=dict)
    # Set when ``error`` came from the local model: ``llm.LocalLLMError.failure``
    # (transport | answer | unknown). None = not a model error (corrupt file, …).
    llm_failure: str | None = None
    # #931 (#806 at ingest): 1-based pages asked once more with thinking off;
    # counts only, never written to a sidecar.
    retried_pages: list[int] = field(default_factory=list)
    # #931: the PDF had a text layer of enough characters that was not
    # born-digital (a scanner's OCR layer), so it was vision-read instead.
    text_layer_ignored: bool = False
    # #950 phase 2: the #815 exclusion code when the file was refused before
    # any model call (``_excluded``), so callers never match the error text.
    excluded: str | None = None
    # ``turned_read``: 1-based pages whose rotated region was read with the page
    # turned (``turned_tried_pages``) and, of those, the pages where that added
    # text (``turned_read_pages``; no longer in ``rotated_region_pages``).
    turned_read_pages: list[int] = field(default_factory=list)
    turned_tried_pages: list[int] = field(default_factory=list)
    # the turned readings' transcription calls of THIS extraction (telemetry,
    # counts only: never written to a sidecar, zero for a reused reading)
    turned_calls: int = 0
    # #1516: pages read once more for a word mixing scripts (each one extra
    # transcription call, counted against the daily page budget), the mixed
    # words before / after and the extra seconds; telemetry only, zero for a
    # reused reading, never written to a sidecar
    script_retry_pages: list[int] = field(default_factory=list)
    script_mixed_before: int = 0
    script_mixed_after: int = 0
    script_seconds: float = 0.0
    # #1589: 1-based pages whose kept transcription was cut at the answer
    # budget (``finish_reason=length``). Telemetry of THIS extraction, counts
    # only: never written to a sidecar, empty for a reused reading. With the
    # guard on (``call_budget.truncation_guard_on``) such a document carries
    # no text and ``error`` = ``call_budget.TRUNCATED_CODE``.
    truncated_pages: list[int] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.error is None

    def review_notes(self) -> list[str]:
        """Why a vision reading must go to review (#609): a chart, a rotated
        region, or an unsure orientation. A page the model confidently reported
        as turned and that was read upright after local rotation is NOT a
        review reason (maintainer: review only real ambiguity); it is recorded
        in ``rotation`` / ``rotation_source`` only."""
        notes = []
        if self.chart_pages:
            notes.append(f"chart on page {_pages(self.chart_pages)}: values never read as data")
        if self.rotated_region_pages:  # still unread after the turned read, when it ran
            notes.append(f"rotated region on page {_pages(self.rotated_region_pages)}: not read")
        unsure = [i for i, s in enumerate(self.rotation_source, start=1)
                  if s in orientation.UNSURE_SOURCES]  # fmt: skip
        if unsure:
            notes.append(f"orientation unsure on page {_pages(unsure)}: read both ways")
        return notes

    def front_matter(self) -> dict:
        """Optional sidecar keys of a vision reading (readers tolerate their absence)."""
        if self.method != "vision":
            return {}
        keys = {
            "ocr_version": self.ocr_version,
            "rotation": list(self.rotation),
            "rotation_source": list(self.rotation_source),
            "has_chart": bool(self.chart_pages),
            "rotated_region": bool(self.rotated_region_pages),
        }
        if self.handwritten_pages:  # only then: other sidecars stay byte-identical
            keys["handwritten_pages"] = list(self.handwritten_pages)
        if self.rotated_stamp_pages:  # only then: every other sidecar stays byte-identical
            keys["rotated_stamp"] = True
        if self.handwritten_doubtful_pages:  # only then (strict handwriting rule, #1096)
            keys["handwritten_doubtful_pages"] = list(self.handwritten_doubtful_pages)
        if self.turned_tried_pages:  # only then: a page with a rotated region
            keys["turned_tried_pages"] = list(self.turned_tried_pages)
        if self.turned_read_pages:
            keys["turned_read_pages"] = list(self.turned_read_pages)
        return keys


def page_ink(page, *, dpi: int = INK_DPI) -> float:
    """Share of non-near-white pixels of a page rendered in grey at ``dpi``
    (#806). A number only: nothing of the page leaves this function."""
    import pymupdf

    pix = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY, alpha=False)
    samples = pix.samples
    total = pix.width * pix.height
    del pix
    if not total:
        return 0.0
    paper = bytes(range(INK_NEAR_WHITE, 256))
    return len(samples.translate(None, paper)) / total


def is_blank(ink: float | None, text_layer: bool | None) -> bool:
    """A likely blank back side: measured ink below ``BLANK_INK_MAX`` and no
    text layer. Unknown ink (not measured) is never blank."""
    return isinstance(ink, int | float) and ink < BLANK_INK_MAX and not text_layer


def _pages(numbers: list[int]) -> str:
    return ", ".join(str(n) for n in numbers)


def _ext(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def needs_retry(text: str | None, reasoning_tokens, completion_tokens) -> bool:
    """A near-empty answer from a call that spent nearly all its tokens on
    reasoning (#806). Unknown counts never trigger a retry."""
    if len((text or "").strip()) >= NEAR_EMPTY_CHARS:
        return False
    if not all(isinstance(v, int) and not isinstance(v, bool)
               for v in (reasoning_tokens, completion_tokens)):  # fmt: skip
        return False
    return completion_tokens > 0 and reasoning_tokens / completion_tokens > RETRY_REASONING_RATIO


def retry_near_empty(
    text: str | None, tokens: tuple, again: Callable[[], str | None], *, where: str = ""
) -> tuple[str | None, bool]:
    """The #806 retry, shared by ingest and re-OCR (#931).

    When ``needs_retry`` holds (``tokens`` = (reasoning_tokens,
    completion_tokens) of the first call), ``again()`` makes ONE more call for
    the same image and prompt with ``RETRY_MODE``; its text stands only when
    longer. A failed retry keeps the first answer (it is a bonus). Returns
    (answer, retried); ``retried`` is True whenever the retry was attempted.
    Only answer texts are compared: the reasoning channel is never a
    transcript. ``where`` (page / pass numbers, no content) goes to the log."""
    if not needs_retry(text, *tokens):
        return text, False
    try:
        retry_text = again()
    except Exception as exc:
        logger.warning("OCR retry failed: %s %s", where, type(exc).__name__)
        return text, True
    if len((retry_text or "").strip()) > len((text or "").strip()):
        return retry_text, True
    return text, True


_WORD = re.compile(r"[^\W\d_]+")
# #1516: a retried reading stands only when it keeps at least this share of the
# first reading's characters (a short answer never wins by having fewer words)
SCRIPT_RETRY_MIN_LENGTH = 0.9


def _script(ch: str) -> str:
    """The script of one letter by its Unicode name (LATIN, CYRILLIC, GREEK…)."""
    name = unicodedata.name(ch, "")
    return name.split(" ", 1)[0] if name else ""


def mixed_script_words(text: str | None) -> int:
    """#1516: words whose letters come from more than one script (a Cyrillic
    look-alike letter inside a Latin word). A Unicode property, no word list;
    counted only, never a value or a word."""
    return sum(1 for w in _WORD.findall(text or "") if len({_script(c) for c in w}) > 1)


@dataclass
class ScriptRetry:
    """One page's #1516 re-read (counts and seconds only, never a word)."""

    tried: bool = False
    before: int = 0
    after: int = 0
    seconds: float = 0.0


def retry_mixed_script(
    text: str | None, again: Callable[[], str | None], *, where: str = ""
) -> tuple[str | None, ScriptRetry]:
    """#1516, shared by ingest and re-OCR: when the reading holds a word whose
    letters mix scripts, ``again()`` reads the page ONCE more with the same
    model and request. The re-read stands only with fewer such words and at
    least ``SCRIPT_RETRY_MIN_LENGTH`` of the first reading's characters; a tie,
    a shorter answer or a failed call keeps the first reading. The model does
    the reading; code never changes a letter."""
    before = mixed_script_words(text)
    if not before:
        return text, ScriptRetry()
    t0 = time.monotonic()
    try:
        other = again()
    except Exception as exc:
        logger.warning("OCR script re-read failed: %s %s", where, type(exc).__name__)
        return text, ScriptRetry(True, before, before, round(time.monotonic() - t0, 1))
    seconds = round(time.monotonic() - t0, 1)
    after = mixed_script_words(other)
    long_enough = len((other or "").strip()) >= SCRIPT_RETRY_MIN_LENGTH * len((text or "").strip())
    if after < before and long_enough:
        return other, ScriptRetry(True, before, after, seconds)
    return text, ScriptRetry(True, before, before, seconds)


@dataclass
class VisionRead:
    text: str
    handwritten: bool
    rotation: list[int]
    rotation_source: list[str]
    chart_pages: list[int]
    rotated_region_pages: list[int]
    orientation_calls: int = 0
    # #882: ``orientation.usage_entry`` per direction question (counts only)
    orientation_usage: list[dict] = field(default_factory=list)
    retried_pages: list[int] = field(default_factory=list)
    # #1162: models that answered routed transcription calls (model -> calls);
    # empty when nothing is routed (the engine is then LOCAL_LLM_MODEL)
    routed_models: dict[str, int] = field(default_factory=dict)
    handwritten_pages: list[int] = field(default_factory=list)
    rotated_stamp_pages: list[int] = field(default_factory=list)
    handwritten_doubtful_pages: list[int] = field(default_factory=list)
    turned_read_pages: list[int] = field(default_factory=list)
    turned_tried_pages: list[int] = field(default_factory=list)
    turned_calls: int = 0
    # #1516: pages read once more for a mixed-script word, with counts / seconds
    script_retry_pages: list[int] = field(default_factory=list)
    script_mixed_before: int = 0
    script_mixed_after: int = 0
    script_seconds: float = 0.0
    # #1589: pages whose kept transcription was cut at ``finish_reason=length``
    truncated_pages: list[int] = field(default_factory=list)


def _vision_pages(
    png_pages: list[bytes], hints: list | None = None, blanks: list | None = None
) -> VisionRead:
    """Each page: orientation decided first (``orientation.decide``: an
    explicit EXIF / PDF rotation or a portrait page needs no model call,
    #882; otherwise the model only reports the direction and the image is
    rotated locally), then the upright image is transcribed. A doubtful first
    reading of a page decided without the model gets one direction question
    (``orientation.settle``) and is read again when the model reports a turn.
    Every transcription call gets the #806 near-empty retry
    (``retry_near_empty``, #931); the retried pages are reported.
    ``hints``: per page an ``orientation.Hint`` or None. ``blanks``: per page
    True when the PDF page measured blank (``is_blank``: ink below
    ``BLANK_INK_MAX``, no text layer). Such a page is read upright once; a
    near-empty reading makes it a blank back side (``SOURCE_BLANK``: no
    direction question, never an unsure orientation, so never a review; the
    duplex scan's empty reverse, maintainer 2026-12-02); a reading with text
    takes the normal path. Images are never measured (unknown = not blank).
    A page whose reading holds a ``[rotated region]`` is read again turned
    (``turned_read.read_turned``, same request, ``turned_read_on``); the text
    found there replaces the marker and the page is no review reason.
    #1589: every transcription call's ``finish_reason`` is read; a page whose
    KEPT reading was cut at the answer budget is reported in
    ``truncated_pages`` (the near-empty retry: the finish of the answer that
    stands counts, so a cut first answer replaced by a whole retry is not a
    truncation; a discarded orientation probe never counts). With the guard on
    (``call_budget.truncation_guard_on``) reading stops at the first such page
    (the caller turns it into a per-document error) and a cut turned reading
    adds nothing, so the page stays a rotated-region review as before the
    turned read; with the guard off a page that took turned text while one of
    its turned readings was cut is counted too. Budget and timeout:
    ``call_budget.ocr_kwargs`` (nothing while unset)."""
    guard = call_budget.truncation_guard_on()
    budget_kw = call_budget.ocr_kwargs()  # {} while unset: the request unchanged
    cut: set[str] = set()  # this page's answers cut at the budget (never stored)
    truncated: list[int] = []
    calls = 0
    usage: list[dict] = []  # #882: one counts-only record per direction question
    page_no = [0]  # the page the next question belongs to
    retried: set[int] = set()
    routed: dict[str, int] = {}  # #1162: model that answered -> transcription calls
    # #1044 log code: the holding reader shares this ingest path
    ingest = (
        "holding_extract" if cloud_guard.local_only_job() == "holding_extract" else "ocr_ingest"
    )

    def ask(image: bytes, *, client=None, recheck: bool = False):
        nonlocal calls
        calls += 1
        record: dict = {}
        try:
            return orientation.ask_rotation(image, client=client, record=record)
        finally:
            if record:  # seconds and tokens, never the answer text
                usage.append(orientation.usage_entry(page_no[0], record, recheck=recheck))

    def ask_again(image: bytes, *, client=None):
        return ask(image, client=client, recheck=True)  # the safety net's question

    system_prompt = ocr_system_prompt()  # one variant for the whole document
    texts: list[str] = []
    readings: list[str] = []  # 0-based page answers without the handwriting line
    hand_pages: list[int] = []
    stamps: list[int] = []
    rotation: list[int] = []
    sources: list[str] = []
    charts: list[int] = []
    regions: list[int] = []
    turned_tried: list[int] = []
    turned_done: list[int] = []
    turned_calls = 0
    script_pages: list[int] = []
    script_before = script_after = 0
    script_seconds = 0.0
    for i, png in enumerate(png_pages, start=1):
        page_no[0] = i
        cut.clear()  # per page: another page with the same text is not cut

        def read(image: bytes, i=i) -> str:
            content = [{"type": "text", "text": f"Page {i} of {len(png_pages)}."},
                       llm.image_part(image)]  # fmt: skip

            def once(retry: bool = False) -> tuple[str, tuple, bool]:
                # #1044: thinking off through the marker (ocr_mode), per call
                mode = dict(RETRY_MODE) if retry else ocr_mode.ingest_mode()
                info: dict = {}
                try:
                    text = llm.chat(system_prompt, content, info=info,
                                    caller="ocr_retry" if retry else ingest,
                                    **mode, **budget_kw)  # fmt: skip
                    if isinstance(used := info.get("model_used"), str):  # routed only
                        routed[used] = routed.get(used, 0) + 1
                    return (
                        text,
                        (info.get("reasoning_tokens"), info.get("completion_tokens")),
                        info.get("finish_reason") == "length",  # #1589
                    )
                finally:
                    info.clear()  # the raw answer channels never outlive the call

            text, tokens, was_cut = once()
            second: dict = {}

            def retry_once() -> str | None:
                second["text"], _, second["cut"] = once(retry=True)
                return second["text"]

            answer, again = retry_near_empty(text, tokens, retry_once, where=f"page={i}")
            if again:
                retried.add(i)
                if "text" in second and answer is second["text"]:
                    was_cut = second["cut"]  # the retry's answer stands
            if was_cut and (answer or "").strip():
                cut.add(answer)
            return answer or ""

        hint = hints[i - 1] if hints and i - 1 < len(hints) else None
        blank = bool(blanks and i - 1 < len(blanks) and blanks[i - 1])
        page = None
        if blank and orientation.enabled():
            upright = read(png)
            if len(ocr_markers.strip_charts(upright).strip()) < NEAR_EMPTY_CHARS:
                page = orientation.Oriented(0, orientation.SOURCE_BLANK, png, upright)
                answer = upright
        if page is None:
            page = orientation.decide(png, read, hint=hint, ask=ask)
            answer = page.text if page.text is not None else read(page.png)
            if (again := orientation.settle(page, answer, read, ask=ask_again)) is not None:
                page = again
                answer = again.text if again.text is not None else read(again.png)
        if script_retry_on():
            answer, sr = retry_mixed_script(answer, lambda p=page: read(p.png), where=f"page={i}")
            if sr.tried:
                script_pages.append(i)
                script_before += sr.before
                script_after += sr.after
                script_seconds += sr.seconds
        if answer in cut:  # #1589: the page's kept reading was cut at the budget
            truncated.append(i)
            if guard:  # the document fails: no further page is read
                break
        rotation.append(page.rotation)
        sources.append(page.source)
        if answer.lower().startswith("[handwritten]"):
            hand_pages.append(i)
            answer = answer.split("\n", 1)[1] if "\n" in answer else ""
        if ocr_markers.has_rotated_region(answer) and turned_read_on() and orientation.enabled():
            turned_tried.append(i)
            turn_cut = [False]

            def read_turn(image: bytes, turn_cut=turn_cut) -> str:
                # #1589: a cut turned reading adds nothing while the guard is on
                reading = read(image)
                if reading not in cut:
                    return reading
                turn_cut[0] = True
                return "" if guard else reading

            turned = turned_read.read_turned(page.png, answer, read_turn)
            turned_calls += turned.calls
            if turned.read:
                answer = turned.text
                turned_done.append(i)
                if (
                    turn_cut[0] and i not in truncated
                ):  # guard off: text of a cut turned reading may be in
                    truncated.append(i)
        if ocr_markers.has_chart(answer):
            charts.append(i)
        if ocr_markers.has_rotated_region(answer):
            regions.append(i)
        if ocr_markers.has_rotated_stamp(answer):
            stamps.append(i)
        readings.append(answer)
        texts.append(f"<!-- page {i} -->\n{answer.strip()}")
    # #1096: with the strict rule a long, readable flagged page is recorded only
    hand_pages, doubtful = split_handwriting(hand_pages, readings)
    return VisionRead("\n\n".join(texts), bool(hand_pages), rotation, sources, charts,
                      regions, orientation_calls=calls, orientation_usage=usage,
                      retried_pages=sorted(retried),
                      handwritten_pages=hand_pages, rotated_stamp_pages=stamps,
                      handwritten_doubtful_pages=doubtful, routed_models=routed,
                      turned_read_pages=turned_done, turned_tried_pages=turned_tried,
                      turned_calls=turned_calls, script_retry_pages=script_pages,
                      script_mixed_before=script_before, script_mixed_after=script_after,
                      script_seconds=round(script_seconds, 1),
                      truncated_pages=truncated)  # fmt: skip


def vision_engine(routed: dict[str, int] | None) -> str:
    """The ``engine`` of an ingest vision read (#1162): LOCAL_LLM_MODEL when
    no transcription was routed (as before); else ``llm.engine_name`` of the
    model that answered most of them (a tie goes to LOCAL_LLM_MODEL)."""
    if not routed:
        return llm.model_id()
    production = llm.model_id()
    best = max(routed.items(), key=lambda kv: (kv[1], kv[0] == production))[0]
    return llm.engine_name(best)


def _vision_extraction(
    png_pages: list[bytes],
    pages: int,
    hints: list | None = None,
    *,
    layer_ignored: bool = False,
    blanks: list | None = None,
) -> Extraction:
    v = _vision_pages(png_pages, hints, blanks)
    if v.truncated_pages and call_budget.truncation_guard_on():
        # #1589: a cut transcription is never kept as page text. A
        # per-document answer failure (review), never "model down"; an error
        # extraction is never cached. Page numbers only, never text.
        logger.info("extract: transcription cut at the answer budget (pages=%d)",
                    len(v.truncated_pages))  # fmt: skip
        return Extraction(
            "", "none", pages, vision_engine(v.routed_models),
            error=f"{call_budget.TRUNCATED_CODE}: page {_pages(v.truncated_pages)}",
            llm_failure=llm.ANSWER,
            orientation=orientation.tally(v.rotation_source, v.orientation_calls,
                                          v.orientation_usage),
            retried_pages=v.retried_pages, truncated_pages=v.truncated_pages,
        )  # fmt: skip
    return Extraction(
        v.text, "vision", pages, vision_engine(v.routed_models), handwritten=v.handwritten,
        handwritten_pages=v.handwritten_pages,
        rotation=v.rotation, rotation_source=v.rotation_source, chart_pages=v.chart_pages,
        rotated_region_pages=v.rotated_region_pages, ocr_version=ocr_version(),
        rotated_stamp_pages=v.rotated_stamp_pages,
        handwritten_doubtful_pages=v.handwritten_doubtful_pages,
        orientation=orientation.tally(v.rotation_source, v.orientation_calls,
                                      v.orientation_usage),
        retried_pages=v.retried_pages, text_layer_ignored=layer_ignored,
        turned_read_pages=v.turned_read_pages, turned_tried_pages=v.turned_tried_pages,
        turned_calls=v.turned_calls, script_retry_pages=v.script_retry_pages,
        script_mixed_before=v.script_mixed_before, script_mixed_after=v.script_mixed_after,
        script_seconds=v.script_seconds, truncated_pages=v.truncated_pages,
    )  # fmt: skip


MAX_PAGE_PIXELS = 25_000_000  # per rendered page; larger pages are rendered at lower dpi
MAX_FILE_BYTES = 50 * 1024 * 1024  # checked by the runner before download


def _pixmap_png(page, dpi: int | None = None) -> bytes:
    """Render one page at up to RENDER_DPI, never above MAX_PAGE_PIXELS.

    The zoom is fractional (an absurd MediaBox gets a tiny zoom, not 1 dpi), and
    the final bitmap size is checked before rendering — over the cap is refused.
    """
    import pymupdf

    area_pt = max(page.rect.width * page.rect.height, 1e-6)
    zoom = min((dpi or RENDER_DPI) / 72, (MAX_PAGE_PIXELS / area_pt) ** 0.5)
    w, h = int(page.rect.width * zoom) + 1, int(page.rect.height * zoom) + 1
    if w * h > MAX_PAGE_PIXELS * 1.01 or w < 8 or h < 8:
        raise ValueError(f"page {page.rect.width:.0f}x{page.rect.height:.0f} pt cannot be rendered")
    return page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom)).tobytes("png")


def born_digital(page, *, image_cover: float = 0.8) -> bool:
    """Is this PDF page's text its own (born-digital), not OCR laid over a scan?
    False when any text is invisible (render mode 3 or opacity 0, how OCR layers are added)
    or a raster image covers most of the page. Shared by ingest and re-OCR (#931)."""
    try:
        if any(span.get("type") == 3 or span.get("opacity", 1) == 0
               for span in page.get_texttrace()):  # fmt: skip
            return False
        area = abs(page.rect.width * page.rect.height) or 1.0
        for info in page.get_image_info():
            x0, y0, x1, y1 = info.get("bbox") or (0, 0, 0, 0)
            if abs((x1 - x0) * (y1 - y0)) / area >= image_cover:
                return False
    except Exception:  # unreadable structure: do not trust the layer
        return False
    return True


@dataclass
class PdfTextLayer:
    pages: list[str]  # per page, as PyMuPDF returns it
    born_digital: bool  # every page passes ``born_digital``

    @property
    def text(self) -> str:
        return "\n".join(self.pages)

    @property
    def chars(self) -> int:
        return len("".join(self.pages).strip())

    def is_own_text(self, min_chars: int = MIN_OWN_TEXT_CHARS) -> bool:
        """The one decision (#931, ingest and re-OCR): a text layer is the
        document's own text only when it is born-digital and holds at least
        ``min_chars`` characters. An OCR'd layer (invisible text over a scan)
        is OCR of unknown quality, maybe the very text an old transcription
        copied: the image is read instead."""
        return self.born_digital and self.chars >= min_chars


def pdf_text_layer(content: bytes) -> PdfTextLayer:
    import pymupdf

    with pymupdf.open(stream=content, filetype="pdf") as doc:
        layer = [page.get_text() for page in doc]
        digital = all(born_digital(page) for page in doc)
    return PdfTextLayer(layer, digital)


def _pdf_text(content: bytes) -> tuple[str, int]:
    layer = pdf_text_layer(content)
    return layer.text, len(layer.pages)


def _render_pdf_pages(content: bytes) -> list[bytes]:
    """Render pages lazily — only called once the text layer is known to be too thin."""
    import pymupdf

    with pymupdf.open(stream=content, filetype="pdf") as doc:
        if doc.page_count > MAX_VISION_PAGES:
            return []
        return [_pixmap_png(page) for page in doc]


def _pdf_hints(content: bytes) -> list:
    """Per page the PDF's own ``/Rotate`` (``orientation.pdf_hint``, #882)."""
    import pymupdf

    with pymupdf.open(stream=content, filetype="pdf") as doc:
        return [orientation.pdf_hint(page) for page in doc]


def _pdf_blanks(content: bytes) -> list[bool]:
    """Per page: a likely blank back side (``is_blank``: measured ink below
    ``BLANK_INK_MAX`` and no text layer). Local, no model; a page that cannot
    be measured is not blank."""
    import pymupdf

    out: list[bool] = []
    with pymupdf.open(stream=content, filetype="pdf") as doc:
        for page in doc:
            try:
                out.append(is_blank(page_ink(page), bool(page.get_text().strip())))
            except Exception:  # noqa: BLE001 - unknown ink is never blank
                out.append(False)
    return out


def _image_hint(content: bytes, ext: str, png: bytes):
    """A JPEG's EXIF rotation (``orientation.image_hint``, #882)."""
    return orientation.image_hint(content, png) if ext in ("jpg", "jpeg") else None


def _render_image(content: bytes, ext: str) -> bytes:
    import pymupdf

    with pymupdf.open(stream=content, filetype=ext) as doc:
        return _pixmap_png(doc[0])


def _hint_of(value):
    return None if not value else orientation.Hint(int(value[0]), str(value[1]), int(value[2]))


def _pdf_layer(content: bytes):
    """The PDF's text layer, or an error ``Extraction``. Security review
    2026-12-15: every MuPDF call runs in the ``pdf_child`` process (timeout +
    memory limit), never in the server's process, unless
    ``PDF_RENDER_ISOLATION=off`` (tests, rollback)."""
    from oncofiles.curated import pdf_child

    if not pdf_child.enabled():
        return pdf_text_layer(content)
    try:
        out = pdf_child.run("layer", content)
    except pdf_child.IsolatedRenderError as exc:
        logger.warning("extract: isolated PDF read refused (%s)", exc.code)
        return Extraction("", "none", 0, "pymupdf", error=f"pdf_render_{exc.code}")
    return PdfTextLayer(list(out.get("pages") or []), bool(out.get("born_digital")))


def _pdf_render(content: bytes):
    """(pages, hints, blanks) of a PDF the model must read, or an error
    ``Extraction``; called only after the exclusion check (#931 / #815)."""
    from oncofiles.curated import pdf_child

    if not pdf_child.enabled():
        pages = _render_pdf_pages(content)
        return (pages, _pdf_hints(content), _pdf_blanks(content)) if pages else ([], [], [])
    try:
        # in as many child calls as the page budget needs (bounded answers)
        out = pdf_child.render(content)
    except pdf_child.IsolatedRenderError as exc:
        logger.warning("extract: isolated PDF render refused (%s)", exc.code)
        return Extraction("", "none", 0, "pymupdf", error=f"pdf_render_{exc.code}")
    pages = list(out.get("pngs") or [])
    hints = [_hint_of(h) for h in out.get("hints") or []]
    return pages, hints, list(out.get("blanks") or [])


def _prepare_image(content: bytes, ext: str):
    """(png, hint) of an image, rendered in the ``pdf_child`` process."""
    from oncofiles.curated import pdf_child

    if not pdf_child.enabled():
        png = _render_image(content, ext)
        return png, _image_hint(content, ext, png)
    out = pdf_child.run("image", content, ext=ext)
    return base64.b64decode(out["png"]), _hint_of(out.get("hint"))


def _excluded(reason: str, pages: int) -> Extraction:
    """A file the model must never read (#815 rule, checked before OCR, #931):
    no text, no model call; the runner leaves it for review."""
    return Extraction(
        "", "none", pages, "-", error=f"{reason}: not sent to the model", excluded=reason
    )


def extract(
    name: str, content: bytes, mime_type: str = "", *, min_text_chars: int = 100
) -> Extraction:
    """Run the ladder. Never raises — failures come back as ``error``."""
    ext = _ext(name)
    if len(content) > MAX_FILE_BYTES:
        return Extraction("", "none", 0, "-", error=f"file larger than {MAX_FILE_BYTES >> 20} MB")
    if mime_type in NATIVE_EXPORT:  # content is Drive's text export
        text = content.decode("utf-8-sig", errors="replace")
        return Extraction(text, "plain", 1, "google-export")
    if mime_type.startswith(GOOGLE_NATIVE_PREFIX):
        return Extraction("", "none", 0, "google-native", error=None)
    try:
        if ext in TEXT_EXTS:
            return Extraction(content.decode("utf-8", errors="replace"), "plain", 1, "utf-8")
        if ext == "pdf":
            layer = _pdf_layer(content)  # local, no model (in the pdf_child)
            if isinstance(layer, Extraction):
                return layer
            text, n = layer.text, len(layer.pages)
            # #931 / #815: raw genotype data never reaches the model, neither
            # as a vision read nor as the classification text of a layer
            if reason := llm_input.pre_extraction_exclusion(name, mime_type, text):
                return _excluded(reason, n)
            if layer.is_own_text(min_text_chars):
                return Extraction(text, "text_layer", n, "pymupdf")
            # #931: a scanner's OCR layer is never taken as the text; the scan
            # is vision-read and the engine recorded is the local model.
            ignored = not layer.born_digital and layer.chars >= min_text_chars
            rendered = _pdf_render(content)
            if isinstance(rendered, Extraction):
                return rendered
            pages, hints, blanks = rendered
            if not pages:
                return Extraction(
                    text,
                    "none",
                    n,
                    "pymupdf",
                    error=f"{n} pages exceed vision limit {MAX_VISION_PAGES}",
                )
            return _vision_extraction(pages, n, hints, layer_ignored=ignored, blanks=blanks)
        if ext in IMAGE_EXTS:
            if reason := llm_input.pre_extraction_exclusion(name, mime_type):
                return _excluded(reason, 1)
            # security review 2026-12-15: a decompression bomb (a small file
            # declaring a huge canvas) is never decoded; unknown size = refused
            from oncofiles import image_header

            if image_header.too_large(content):
                return Extraction("", "none", 1, "-", error="image_too_large: not decoded")
            png, hint = _prepare_image(content, ext)
            return _vision_extraction([png], 1, [hint])
    except llm.LocalLLMError as exc:
        return Extraction("", "none", 0, llm.model_id(), error=str(exc), llm_failure=exc.failure)
    except Exception as exc:  # corrupt file, unsupported image codec, …
        # #1618: the exception class and a name length only (no file name, no traceback text)
        logger.warning("extract failed: %s <name len=%d>", type(exc).__name__, len(name or ""))
        return Extraction("", "none", 0, "pymupdf", error=f"{type(exc).__name__}")
    return Extraction("", "none", 0, "-", error=f"unsupported file type .{ext}")

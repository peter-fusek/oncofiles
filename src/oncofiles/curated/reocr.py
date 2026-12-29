"""Second-pass local re-OCR of uncertain transcriptions (#660, benchmark #658).

Documents whose sidecar text did not come from our local pipeline (Cowork-era
tesseract English-only, cloud vision) or that carry ``[?]`` markers are read
again from the **source file**, on the **local** model only:

* a PDF with a real text layer → that text, page by page (exact, no model);
* otherwise two vision passes with high reasoning effort at two resolutions
  (default 150 / 220 dpi; REOCR_DPI / REOCR_SECOND_PASS_DPI for this rewrite
  path, REREAD_DPI / REREAD_SECOND_PASS_DPI for the verify-only re-read).
  A line of the first pass whose numbers are not all found on the same page of
  the second pass is marked ``[?]``; the parser keeps ``[?]`` lines
  unverified. The comparison is per page and per number token (is each of
  the line's numbers anywhere in pass 2's reading of that page?), not per
  line or per digit position.

  Pass independence (#883): the model server (LM Studio / MLX) fits every
  image into its own input size, so a whole page at 150 dpi and at 220 dpi
  can reach the model as the same image; production showed identical prompt,
  completion and reasoning tokens for both passes on every page, i.e. pass 2
  repeated pass 1 and the agreement confirmed nothing. Pass 2 therefore reads
  the 220 dpi page as ``REOCR_SECOND_PASS_TILES`` = 2 overlapping halves
  (``split_png``; neighbours share ``TILE_OVERLAP`` of the height), one call
  each with its own text before the image (``tile_prompt``): a different
  image and token sequence, and about twice the pixels per line after the
  server's downscale. Its answer is the halves joined top to bottom; it is
  only ever the number pool of ``reconcile``. The text returned, written to a
  sidecar or candidate and parsed for facts is always pass 1's (plus ``[?]``),
  so a line inside the halves' overlap can never be written twice.
  ``REOCR_SECOND_PASS_TILES=1`` restores the whole page (rollback only). Every
  vision call records the image it sent (``width``, ``height``, ``image_sha``:
  12 hex of a SHA-256 of the PNG bytes, never the image), and the orientation
  question gets its own record (``kind: orientation``, #882; ``recheck: true``
  when the pre-filter's safety net asked it after a doubtful pass 1). A page
  decided without the model (``orientation.decide``: EXIF / PDF rotation or a
  portrait page) reads pass 1 first and the later passes only after that
  check, so a page the model then reports as turned is read again in full,
  never with a pass 2 of the wrong direction. Per document and per run the
  report carries ``orientation`` (``orientation.tally``: counts only, with the
  questions' summed seconds, tokens and p50 / p95 in ``timing``).

Guard: the old and the new text are both parsed; when the new one loses a
code with its value, or dates it differently, the sidecar is NOT rewritten
(result ``review``, the codes of the lost values listed, never the values,
#805). A second, generic guard (``token_loss`` / ``near_empty_pages``)
compares every printed number and date, not only lab-vocabulary values: a
lost date, more than ``REVIEW_MISSING_NUMBERS`` lost numbers, or a near-empty page together with
any lost number or a body shrunk below ``NEAR_EMPTY_CHARS_RATIO`` also means
``review`` (reason codes in ``review_reasons``; counts only, never tokens).
#806 adds, stricter only: a body below ``TEXT_SHRUNK_RATIO`` of the old one
(``text_shrunk``) and a share of the old distinct words found in the new text
below ``MIN_WORD_OVERLAP`` (``low_word_overlap``, reported as ``word_overlap``).

Near-empty pages (#806): a vision pass that returns less than
``NEAR_EMPTY_CHARS`` while more than ``RETRY_REASONING_RATIO`` of its
completion tokens were reasoning is retried ONCE for that page with thinking
off (the per-call reasoning marker, same dpi and prompt); the retry's text is
kept only when longer, both attempts are in ``llm_passes`` and the page in
``retried_pages``. The model's reasoning channel is never read as a
transcription (infra decision on #806). Every rendered page gets a cheap ink
density (``page_ink``: share of non-near-white pixels at ``INK_DPI``) and,
for a PDF, whether it has a text layer. A near-empty page with ink below
``BLANK_INK_MAX`` and no text layer is not retried; it is a blank back side,
not counted by ``near_empty_with_loss``, only when the OLD sidecar has page
markers and its text of that same page was near-empty too (a blank never
loosens the guard). A retried pass's kept text goes through the same
reconcile and loss guard as any first pass.

Writing (never in a dry run): the old sidecar is first copied to the logs
folder (``_reocr-backup-<date>-<time>-<sidecar>``), then the sidecar is updated in
place (same file id, read-back verified by ``drive_ops``). Nothing is deleted;
the front matter is kept, only the extraction keys change.

``review`` in a real run (maintainer decision 2026-11-15): the sidecar stays
as it is and the new transcription is kept NEXT TO it, as
``_reocr-candidate-<date>-<time>-<source filename>.md`` in the logs folder
(``candidate_text``: a header block saying what it is, then the sidecar text
a rewrite would have written). No guard is loosened, nothing is re-indexed;
an admin promotes a candidate with ``restore_sidecar``.

Tesseract baseline profile (#831, maintainer decision 2026-11-16): when the
OLD sidecar's front matter says ``ocr_engine: tesseract…`` its text is not a
trustworthy baseline (it drops decimal commas and garbles labels), so
``lost_values``, ``missing_numbers`` and ``low_word_overlap`` are still
computed but only reported (``baseline_untrusted``), not blocking.
``text_shrunk``, ``missing_dates`` and the new ``uncertain_share_high``
(numbers on ``[?]`` lines above ``UNCERTAIN_SHARE_MAX``) still mean
``review``. A near-empty page is judged by its own ink there, not by numbers
the old text had: ink below ``BLANK_INK_MAX`` and no text layer = a blank
back side (no page markers in the old sidecar needed); otherwise
``near_empty_page_with_ink`` (or ``near_empty_unknown_ink`` when the ink was
not measured) means ``review``; ``near_empty_with_loss`` is only reported.
A lost code still stops the rewrite there when the document has an active
stored fact with that code that is ``machine``, ``verified`` or ``corrected``
(``lost_trusted_values``; ``lost_trusted_values_unknown`` when the caller
could not look the stored facts up): such a value is trusted evidence.
Any other engine keeps the rules above unchanged. Off-switch: ``REOCR_TESSERACT_PROFILE=false``.
``promote_candidates`` re-evaluates kept candidates of Tesseract-era sidecars
under the profile without reading the scan again.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Collection
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime

from oncofiles import config
from oncofiles.curated import (
    call_budget,
    drive_ops,
    fact_review_journal,
    llm,
    llm_lanes,
    ocr_markers,
    ocr_mode,
    orientation,
    roman_month,
)
from oncofiles.curated import extract as extract_mod
from oncofiles.curated.drive_ops import DownloadTooLargeError

logger = logging.getLogger(__name__)

# A re-OCR / re-read child is killed after this many seconds (security review
# 2026-12-15): several pages x three model calls stay far below it.
CHILD_TIMEOUT_S = 3 * 60 * 60

LOCAL_ENGINE_KEYS = ("qwen", "local", "google-export", "utf-8", "pymupdf")
REOCR_BUDGET = 16_000


def pass_budget() -> int:
    """``max_tokens`` of one re-OCR / re-read transcription call:
    ``LOCAL_LLM_OCR_ANSWER_BUDGET`` when set (#1589, ``call_budget``; read at
    call time, inherited by the child), else ``REOCR_BUDGET`` as before."""
    return call_budget.ocr_answer_budget() or REOCR_BUDGET


_NUM = re.compile(r"\d+(?:[.,]\d+)?")
_FRONT = re.compile(r"^---\n(.*?)\n---\n?", re.S)

# Generic loss guard (#660 follow-up): thresholds of the review decision
REVIEW_MISSING_NUMBERS = 2  # more than this many lost numbers → review
REVIEW_MISSING_DATES = 0  # more than this many lost dates → review
# a page with fewer stripped characters is near-empty (one value with ingest, #931)
NEAR_EMPTY_CHARS = extract_mod.NEAR_EMPTY_CHARS
NEAR_EMPTY_CHARS_RATIO = 0.8  # near-empty page + body below this share of the old → review
# #806 (thresholds may only become stricter)
TEXT_SHRUNK_RATIO = 0.6  # new body below this share of the old body → review (text_shrunk)
MIN_WORD_OVERLAP = 0.40  # share of old distinct words found in the new text below this → review
WORD_MIN_LEN = 3  # words for the overlap: lower-case, letters only, diacritics kept, ≥ this
# #1096 word-level agreement of the two passes: words at least this long
# (shorter ones are often a cut syllable or an abbreviation read either way)
WORD_AGREE_MIN_LEN = 4
# near-empty pass with reasoning/completion above this → 1 retry (shared with ingest, #931)
RETRY_REASONING_RATIO = extract_mod.RETRY_REASONING_RATIO
# #883: the two halves of pass 2 share this share of the page height, so a line
# cut at one half's edge is whole in the other (A4 at 220 dpi: ~200 px, 6+ lines)
TILE_OVERLAP = 0.08
TILE_NAMES = {2: ("top half", "bottom half")}
# the ink-density measure lives in ``extract`` (shared with ingest, #1071 follow-up)
INK_DPI = extract_mod.INK_DPI
INK_NEAR_WHITE = extract_mod.INK_NEAR_WHITE
BLANK_INK_MAX = extract_mod.BLANK_INK_MAX
# #831: guard profile for a Tesseract-era OLD sidecar (its text is not a baseline)
TESSERACT_PROFILE = "tesseract_baseline"
# computed and reported under the profile, but they do not stop a rewrite
BASELINE_UNTRUSTED_REASONS = (
    "lost_values", "missing_numbers", "low_word_overlap",
    # leans on the old text's numbers; the profile judges a near-empty page by its ink
    "near_empty_with_loss",
)  # fmt: skip
# profile only: share of the new text's numeric tokens that sit on a ``[?]`` line
# above this → review (uncertain_share_high)
UNCERTAIN_SHARE_MAX = 0.15
REPLACED_ENGINE_MAX = 40  # characters of the old engine kept as ``replaced_engine``
PROMOTE_MAX_DOCS = 20  # candidates evaluated per promote_candidates call
_WORD = re.compile(r"[^\W\d_]+")
_DATE_TOKEN = re.compile(r"\b\d{1,2}\.\s?\d{1,2}\.\s?(?:\d{4}|\d{2})\b|\b\d{4}-\d{2}-\d{2}\b")
_NUM_TOKEN = re.compile(r"(?<![\w.,])\d+(?:[.,]\d+)?(?![\w])")
_PAGE_MARKER = re.compile(r"<!--\s*page\s+\d+\s*-->")

REOCR_TAIL = (
    "\n\nThis is a careful second reading. Take your time on every digit, decimal "
    "comma and unit. Keep each laboratory result on ONE line: test name, value, "
    "unit, reference range, flag. Examples:\n"
    "Leukocyty 6,37 G/l 4,0 - 11\n"
    "CEA 12,6 ug/l < 5,0 H\n"
    "Odber: 14.03.2027 07:40\n"
    "If a digit is not clearly legible, write the value followed by [?]."
)
REOCR_SYSTEM_PROMPT = extract_mod.OCR_SYSTEM_PROMPT + REOCR_TAIL


def reocr_system_prompt(
    stamp: bool | None = None, hand: bool | None = None, script: bool | None = None
) -> str:
    """The re-OCR system prompt: ``extract.ocr_system_prompt`` (stamp variant
    when ``stamp``, strict handwriting rule when ``hand``, #1096, script rule
    when ``script``, #1516; None = the runtime env) plus the careful-reading tail."""
    return extract_mod.ocr_system_prompt(stamp, hand, script) + REOCR_TAIL


# Dry re-OCR compare only (#1059): ``ocr_prompt="plain"`` sends this minimal
# request (as the system message and as the text before the image) to every
# vision call of the read, for specialised OCR models (GLM-OCR, PaddleOCR-VL,
# dots.ocr, DeepSeek-OCR, olmOCR) benched through the per-job ``model``.
# No write path or production caller ever passes it (lock tests).
PLAIN_OCR_PROMPT = "Transcribe this page as plain text / markdown. Output only the text."
# "stamp": the turned-stamp variant of the production prompt for this job only
# (bench before ``LOCAL_LLM_OCR_STAMP_MARKER`` is switched on); "handwriting":
# the strict handwriting rule (#1096, bench before
# ``LOCAL_LLM_OCR_STRICT_HANDWRITING``); "stamp+handwriting": both.
# #1516: "script" = the script rule (bench before ``LOCAL_LLM_OCR_SCRIPT_RULE``),
# "script-retry" = a pass-1 page holding a word that mixes scripts is read once
# more (bench before ``LOCAL_LLM_OCR_SCRIPT_RETRY``), "script+script-retry": both.
OCR_PROMPTS = ("plain", "stamp", "handwriting", "stamp+handwriting",
               "script", "script-retry", "script+script-retry")  # fmt: skip


def prompt_variant(ocr_prompt: str | None) -> tuple[bool | None, bool | None]:
    """(stamp, hand) for ``reocr_system_prompt`` / ``extract.ocr_version``:
    True when the per-job ``ocr_prompt`` names the variant, else None (the
    runtime env decides, as in production)."""
    parts = set((ocr_prompt or "").split("+"))
    return (True if "stamp" in parts else None, True if "handwriting" in parts else None)


def script_variant(ocr_prompt: str | None) -> tuple[bool | None, bool | None]:
    """(script rule, script re-read) of a per-job ``ocr_prompt`` (#1516): True
    when it names the variant, else None (the runtime env decides)."""
    parts = set((ocr_prompt or "").split("+"))
    return (True if "script" in parts else None, True if "script-retry" in parts else None)


def pass_marker(reasoning_marker: bool | None = None) -> str:
    """Whether ("on" / "off") a re-OCR pass sends the #770 marker under
    ``ocr_mode.reocr_pass_mode`` (the configured mode for None) — what the dry
    compare reports as its effective ``reasoning_marker`` (#1059)."""
    return "on" if ocr_mode.reocr_pass_mode(reasoning_marker).get("reasoning_marker") else "off"


def ocr_prompt_error(value) -> str | None:
    """None when ``value`` is a valid per-job OCR prompt (``"plain"`` or None)."""
    if value is None or (isinstance(value, str) and value in OCR_PROMPTS):
        return None
    return f"ocr_prompt must be one of {list(OCR_PROMPTS)} or null, got {value!r}"


def is_local_engine(engine: str | None) -> bool:
    return any(k in (engine or "").lower() for k in LOCAL_ENGINE_KEYS)


# #1096: the selection reason of an explicitly listed local-engine sidecar
# without ``[?]`` (``curated_reocr(local_reread=True)``), and the review reason
# that keeps its new text a candidate: the guards check numbers, dates and the
# word overlap, so they cannot tell a word misread today from one misread now;
# a person compares and promotes (``curated_restore_sidecar``).
LOCAL_REREAD = "local_reread"
LOCAL_REREAD_REVIEW = "local_reread_candidate"


# #1168: a sidecar that says so is a summary of the page images, not a
# transcription ("no raw OCR is kept; the content above was read from …")
_NO_RAW_OCR = re.compile(r"\bno\s+raw\s+ocr\b", re.I)


def baseline_kind(sidecar_text: str) -> tuple[str, list[str]]:
    """("summary" | "transcription", reason codes) of a sidecar as a baseline
    for a transcription compare (#1168). ``summary`` when its front matter has
    no local engine (the ``cowork_ocr`` rule of ``needs_reocr``, so the same
    decision as re-OCR selection) or its text says no raw OCR is kept: such a
    text was written from the page images and its numbers and dates are no
    transcription to count against. Codes only."""
    from oncofiles.curated.indexer import parse_sidecar

    meta, _ = parse_sidecar(sidecar_text or "")
    reasons = []
    if "cowork_ocr" in needs_reocr(meta, []):
        reasons.append("not_local_engine")
    if _NO_RAW_OCR.search(sidecar_text or ""):
        reasons.append("no_raw_ocr_kept")
    return ("summary" if reasons else "transcription"), reasons


def needs_reocr(meta: dict, pages: list[str]) -> list[str]:
    """Why a document should be read again (empty list: it should not)."""
    reasons = []
    engine = str(meta.get("ocr_engine") or meta.get("extraction") or "")
    if not is_local_engine(engine):
        reasons.append("cowork_ocr")
    if any("[?]" in (p or "") for p in pages):
        reasons.append("ocr_uncertain")
    return reasons


def agreement_words(text: str) -> set[str]:
    """Words of a reading for the #1096 word-level agreement: NFC, lower-case,
    letters only (diacritics kept), at least ``WORD_AGREE_MIN_LEN`` long."""
    import unicodedata

    body = unicodedata.normalize("NFC", text or "").lower()
    return {w for w in _WORD.findall(body) if len(w) >= WORD_AGREE_MIN_LEN}


def word_agreement_on(words: bool | None = None) -> bool:
    return bool(getattr(config, "REOCR_WORD_AGREEMENT", False)) if words is None else bool(words)


def reconcile(
    first: list[str], second: list[str | None], *, words: bool | None = None
) -> tuple[list[str], int]:
    """Mark first-pass lines whose numbers the second pass does not confirm.

    Comparison is per page and by number tokens (order-independent), so a
    re-wrapped line still matches; a digit read differently does not.
    ``None`` for a page = its second pass was skipped on purpose (#593
    adaptive); its lines are not compared and gain no marker.

    ``words`` (#1096; None = ``REOCR_WORD_AGREEMENT``, default off): a line
    is also marked when one of its words (``agreement_words``) is missing
    from the second pass's words of the same page, so a misread word (e.g.
    one adjective read as a similar-looking other one) is no longer
    machine-verified. It only ever adds markers (stricter, never looser)."""
    out, flagged = [], 0
    by_words = word_agreement_on(words)
    for i, page in enumerate(first):
        other = second[i] if i < len(second) else ""
        if other is None:
            out.append("\n".join(page.splitlines()))
            continue
        pool = _NUM.findall(other)
        word_pool = agreement_words(other) if by_words else set()
        lines = []
        for line in page.splitlines():
            nums = _NUM.findall(line)
            missing = [n for n in nums if n not in pool]
            if by_words and not missing:
                missing = [w for w in agreement_words(line) if w not in word_pool]
            if missing and "[?]" not in line:
                line, flagged = f"{line} [?]", flagged + 1
            lines.append(line)
        out.append("\n".join(lines))
    return out, flagged


def confirm_share(first: str, second: str) -> tuple[int, float]:
    """(number tokens of pass 1's page, share of them found in pass 2's page):
    the token logic of ``reconcile`` (``_NUM``, order-independent, per page).
    A page without numbers is (0, 1.0)."""
    nums = _NUM.findall(first or "")
    if not nums:
        return 0, 1.0
    pool = set(_NUM.findall(second or ""))
    return len(nums), sum(1 for n in nums if n in pool) / len(nums)


def check_fallback_due(first: str, second: str) -> bool:
    """A different check reader disagrees heavily on this page: at least
    ``OCR_CHECK_MIN_NUMBERS`` pass-1 number tokens and a confirmed share below
    ``OCR_CHECK_MIN_CONFIRM`` (runtime env). No layout, age or institution rule."""
    n, share = confirm_share(first, second)
    min_n = int(getattr(config, "OCR_CHECK_MIN_NUMBERS", 4))
    min_share = float(getattr(config, "OCR_CHECK_MIN_CONFIRM", 0.6))
    return n >= max(1, min_n) and share < min(1.0, max(0.0, min_share))


def word_disagreement(first: list[str], second: list[str | None]) -> int:
    """How many first-pass lines the word rule alone would mark (#1096): no
    number missing, no ``[?]`` yet, but a word missing from the second pass
    of the same page. A count only, reported by every two-pass re-read
    whatever ``REOCR_WORD_AGREEMENT`` says, so the rule is measured first."""
    count = 0
    for i, page in enumerate(first):
        other = second[i] if i < len(second) else ""
        if other is None:
            continue
        pool, word_pool = _NUM.findall(other), agreement_words(other)
        for line in page.splitlines():
            if "[?]" in line or any(n not in pool for n in _NUM.findall(line)):
                continue
            if any(w not in word_pool for w in agreement_words(line)):
                count += 1
    return count


def _page_count(content: bytes, ext: str) -> int:
    import pymupdf

    with pymupdf.open(stream=content, filetype=ext) as doc:
        return doc.page_count if ext == "pdf" else 1


# #931: the born-digital rule and the #806 retry live in ``extract`` so ingest
# and re-OCR share one implementation; these names stay for existing callers.
born_digital = extract_mod.born_digital
needs_retry = extract_mod.needs_retry


def second_pass_tiles() -> int:
    """Parts pass 2 reads a page in (#883): 2 halves, or 1 (whole page, rollback)."""
    return 1 if getattr(config, "REOCR_SECOND_PASS_TILES", 2) == 1 else 2


def split_png(png: bytes, n: int, overlap: float = TILE_OVERLAP) -> list[bytes]:
    """``png`` cut into ``n`` horizontal strips, top to bottom, at full
    resolution; neighbours share ``overlap`` of the image height (#883)."""
    if n <= 1:
        return [png]
    import pymupdf

    pix = pymupdf.Pixmap(png)
    w, h = pix.width, pix.height
    pad = int(h * overlap / 2) + 1
    out = []
    for t in range(n):
        y0, y1 = max(0, int(t * h / n) - pad), min(h, int((t + 1) * h / n) + pad)
        rect = pymupdf.IRect(0, y0, w, y1)
        sub = pymupdf.Pixmap(pix.colorspace, rect, pix.alpha)
        sub.copy(pix, rect)
        out.append(sub.tobytes("png"))
        del sub
    del pix
    return out


def image_meta(png: bytes) -> dict:
    """What a vision call sent, counts only (#883): the pixel size from the PNG
    header and 12 hex characters of a SHA-256 of the bytes (tells two images
    apart; reveals nothing of the page)."""
    import hashlib

    ok = len(png) >= 24 and png[:8] == b"\x89PNG\r\n\x1a\n"
    return {
        "width": int.from_bytes(png[16:20], "big") if ok else None,
        "height": int.from_bytes(png[20:24], "big") if ok else None,
        "image_sha": hashlib.sha256(png).hexdigest()[:12],
    }


def tile_prompt(i: int, total: int, tile: tuple[int, int] | None) -> str:
    """The text before the image: the page and, for a pass-2 part, which one
    (#883; it also makes the token sequence differ from pass 1's)."""
    if tile is None:
        return f"Page {i + 1} of {total}."
    t, n = tile
    name = TILE_NAMES.get(n, ("part",) * n)[t - 1]
    return (
        f"Page {i + 1} of {total}: the {name} of the page only (part {t} of {n}; the "
        "parts overlap). Transcribe what is visible in this part; skip a line cut off "
        "at its top or bottom edge."
    )


def _pass_record(
    page: int, k: int, dpi: int | None, info: dict, seconds: float, error=None
) -> dict:
    """Usage of one vision pass (#800): counts only. ``info`` also holds the raw
    answer channels; they are never copied here."""

    def count(key):
        value = info.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    finish = info.get("finish_reason")
    rec = {
        "page": page, "pass": k + 1, "dpi": dpi if isinstance(dpi, int) else None,
        "finish": finish if isinstance(finish, str) else None,
        "prompt_tokens": count("prompt_tokens"),
        "completion_tokens": count("completion_tokens"),
        "reasoning_tokens": count("reasoning_tokens"),
        "seconds": round(seconds, 1),
    }  # fmt: skip
    if error is not None:
        rec["error"] = type(error).__name__  # the class only, never the message
    return rec


def _routed_record(rec: dict, info: dict) -> None:
    """#1162: a call the resolver routed to a task's own model records the
    model that answered (``llm.chat`` sets ``model_used`` only for a routed
    call) and ``routed_fallback`` when it was retried on LOCAL_LLM_MODEL; an
    unrouted call's record is unchanged."""
    used = info.get("model_used")
    if isinstance(used, str) and llm.model_override_error(used, None) is None:
        rec["model"] = used
        if info.get("routed_fallback"):
            rec["routed_fallback"] = True


def _routed_engine(usage: list[dict], default: str) -> str:
    """The engine of a read whose pass-1 transcriptions were routed (#1162):
    the model that answered most of them (``llm.engine_name``), else
    ``default``. Only pass-1 page readings count (never the orientation
    question, a probe or a pass-2 reading)."""
    counts: dict[str, int] = {}
    for rec in usage:
        if (rec.get("pass") == 1 and "kind" not in rec and not rec.get("orientation_probe")
                and isinstance(rec.get("model"), str)):  # fmt: skip
            counts[rec["model"]] = counts.get(rec["model"], 0) + 1
    if not counts:
        return default
    production = llm.model_id()
    best = max(counts.items(), key=lambda kv: (kv[1], kv[0] == production))[0]
    return llm.engine_name(best)


def _by_page_and_pass(records: list[dict]) -> list[dict]:
    return sorted(
        records,
        key=lambda r: (
            r.get("page") or 0,
            r.get("pass") or 0,
            r.get("tile") or 0,
            bool(r.get("retry")),
        ),
    )


def is_orientation(rec: dict) -> bool:
    """The page's orientation question (#882), not a transcription pass."""
    return rec.get("kind") == "orientation"


page_ink = extract_mod.page_ink  # #806 measure, shared with ingest
is_blank = extract_mod.is_blank


def is_truncated(rec: dict) -> bool:
    """A pass the model cut off at its token budget (``finish_reason=length``;
    ``llm.chat`` raises on the same finish when the answer is empty)."""
    return rec.get("finish") == "length"


def usage_summary(records: list[dict]) -> dict:
    """Per-document LLM usage of a re-read (#800): the per-pass records, the
    maxima, the budget and the truncated passes. Counts only."""

    passes = [r for r in records if not is_orientation(r)]

    def peak(key):
        values = [r[key] for r in passes if isinstance(r.get(key), int)]
        return max(values) if values else None

    return {
        "llm_passes": [dict(r) for r in records],
        "reasoning_tokens_max": peak("reasoning_tokens"),
        "completion_tokens_max": peak("completion_tokens"),
        "budget": pass_budget(),
        # a pass-2 half also names its ``tile`` (#883)
        "truncated_passes": [{"page": r["page"], "pass": r["pass"]}
                             | ({"tile": r["tile"]} if r.get("tile") else {})
                             for r in passes if is_truncated(r)],
    }  # fmt: skip


def truncation_warnings(document_id, truncated: list[dict]) -> list[dict]:
    """One report warning per truncated pass: never a silent pass (#800)."""
    return [{"warning": "reocr_pass_truncated", "document_id": document_id,
             "page": t["page"], "pass": t["pass"]}
            | ({"tile": t["tile"]} if t.get("tile") else {})
            for t in truncated]  # fmt: skip


def log_passes(doc_ref, records: list[dict]) -> None:
    """One INFO line per vision pass, metadata only (ids, counts, finish).
    Called in the server process: the re-OCR child's logging goes nowhere."""
    for r in records:
        if is_orientation(r):
            logger.info(
                "re-OCR orientation call: doc=%s page=%s valid=%s confident=%s "
                "prompt_tokens=%s completion_tokens=%s seconds=%s error=%s",
                doc_ref, r.get("page"), r.get("valid"), r.get("confident"),
                r.get("prompt_tokens"), r.get("completion_tokens"), r.get("seconds"),
                r.get("error"),
            )  # fmt: skip
            continue
        logger.info(
            "re-OCR llm pass: doc=%s page=%s pass=%s tile=%s dpi=%s image=%sx%s sha=%s "
            "finish=%s prompt_tokens=%s completion_tokens=%s reasoning_tokens=%s budget=%s "
            "seconds=%s error=%s",
            doc_ref, r.get("page"), r.get("pass"), r.get("tile"), r.get("dpi"),
            r.get("width"), r.get("height"), r.get("image_sha"), r.get("finish"),
            r.get("prompt_tokens"), r.get("completion_tokens"), r.get("reasoning_tokens"),
            pass_budget(), r.get("seconds"), r.get("error"),
        )  # fmt: skip
        if r.get("retry"):
            logger.info("re-OCR llm pass retried: doc=%s page=%s pass=%s thinking=%s",
                        doc_ref, r.get("page"), r.get("pass"), r.get("thinking"))  # fmt: skip


def report_usage(doc_ref, records: list[dict]) -> tuple[dict, list[dict]]:
    """Log the passes and build the per-document usage fields and warnings.
    Never raises: reporting must never change a re-OCR outcome. On a failure
    it logs the exception class only and returns empty usage."""
    try:
        log_passes(doc_ref, records)
        summary = usage_summary(records)
        return summary, truncation_warnings(doc_ref, summary["truncated_passes"])
    except Exception as exc:
        logger.warning("re-OCR usage report failed for doc %s: %s", doc_ref, type(exc).__name__)
        return {}, []


def _vision_passes(
    content: bytes, ext: str, dpis: list[int], client, *, parallel: int = 1,
    second_pass_pages: Collection[int] | None = None, adaptive: bool = False,
    usage: list[dict] | None = None, retry_thin: bool = False, diag: dict | None = None,
    model: str | None = None, reasoning_marker: bool | None = None,
    ocr_prompt: str | None = None, second_pass_model: str | None = None,
) -> list[list[str | None]]:  # fmt: skip
    """One answer list per DPI. Memory-bounded (#667): one page is rendered,
    sent and freed at a time. With ``parallel`` ≥ 2 (#593) the passes of that
    one page go to the local model concurrently, each as its own independent
    request (same prompt and settings, no shared state); at most one page's
    PNGs are alive at once. The caller caps ``parallel`` (REOCR_PARALLEL_PASSES
    and the number of running re-read jobs) so re-reads never hold more than
    3 LM Studio slots together.

    Pass 2 and later read the page as ``second_pass_tiles()`` overlapping
    halves (#883, see the module docstring): one call per half, in order,
    inside that pass's worker, so a pass still holds one slot at a time; the
    pass's answer is the halves joined. Pass 1 always reads the whole page.

    Skipping the second pass (#593 adaptive; ``None`` in that page's slot of
    every later pass) happens only where it provably cannot change a
    confirmation (verification never loosens):

    * ``adaptive`` and sequential (``parallel`` 1): a page whose first pass has
      no digit at all. ``reconcile`` compares number tokens only, so a second
      pass cannot mark any line of such a page: the output is the same text.
      Not done in parallel mode, where pass 2 runs alongside pass 1 and
      deciding first would serialise every page.
    * pages outside ``second_pass_pages`` (1-based; ``None`` = every page):
      the verify-only re-read passes the pages a confirmable value can be on
      (``reread_verify.pages_with_candidates``); never a re-read whose text is
      written back. Such a page's own lines confirm nothing, but the fact
      parser couples pages (the inline parser drops a value already seen on
      an earlier page), so its second pass is only *deferred*: when the page
      shares any number with a page that was read twice, it gets its second
      pass after all. See ``_shares_numbers``.

    ``usage`` (optional list) receives one ``_pass_record`` per model call
    (#800), also for a call that raised. Passes may run in the thread pool, so
    records are appended under a lock and sorted by page and pass at the end.

    #806: every page's ink density (and, for a PDF, whether it has a text
    layer) is measured before its passes and put in ``diag`` (``page_ink``,
    ``page_text_layer``; ``retried_pages``). With ``retry_thin`` (the re-OCR
    rewrite path) a pass whose answer is near-empty although nearly all of
    its completion was reasoning (``needs_retry``) is asked once more for that
    page with thinking off (``reasoning_marker=True``), same image and
    prompt; the longer answer stands. A blank page (``is_blank``) is never
    retried. Only ``llm.chat``'s return value (the ``content`` channel) is
    ever used as text; ``info`` is read for token counts only.

    ``model`` (``None`` = ``LOCAL_LLM_MODEL``): another loaded LM Studio model
    for every call of this read (passes, halves, the retry, the orientation
    question and its probe readings). Only the dry re-OCR compare passes it
    (validated by the tool first); it is sent only when given, so every
    production request body is unchanged, and the usage records then carry it.

    Every call of this read (orientation question, probe readings, both
    passes, second-pass halves) is sent with thinking off through the #770
    marker (``ocr_mode``, #1044; rollback ``LOCAL_LLM_OCR_REASONING_MARKER=
    false``, and ``REOCR_THINKING=on`` for the passes only).
    ``reasoning_marker`` (``None`` = production): the dry re-OCR compare's
    per-job A/B. ``True`` = the marker mode above; ``False`` = the pre-#1044
    requests (passes per ``REOCR_THINKING``, the orientation question
    ``thinking=False``, both without the marker). The near-empty retry always
    keeps ``extract.RETRY_MODE`` (thinking off, marker on), as before #1044.
    The usage records then carry ``reasoning_marker: "on" | "off"``.

    ``ocr_prompt`` (``None`` = production, the structured OCR request): the
    dry re-OCR compare's per-job prompt (#1059). ``"plain"`` sends
    ``PLAIN_OCR_PROMPT`` instead, as the only text before the image in a
    request WITHOUT a system message (``llm.chat(system_role=False)``: some
    specialised OCR models' chat templates reject the system role)
    on every transcription call (both passes, the second-pass halves, the
    near-empty retry) and skips the orientation question: the page is read as
    rendered (MuPDF already applies an explicit PDF /Rotate or JPEG EXIF
    rotation), ``rotation_source`` ``skipped_plain``, so a specialised OCR
    model is never asked a question it may not answer. The usage records then
    carry ``ocr_prompt: "plain"``. Reconcile and everything after it are the
    same code.

    ``second_pass_model`` (``None`` = production: pass 2 uses the pass-1
    model; #1076 / #1137): the dry re-OCR compare's per-job second reader, so
    the two-pass guard compares two DIFFERENT models. Every pass-2 call (the
    halves, or the whole page with ``REOCR_SECOND_PASS_TILES=1``) goes to that
    model with ``PLAIN_OCR_PROMPT`` as the only text before the image and no
    system message (``llm.chat(system_role=False)``: specialised OCR models
    reject the system role). Pass 1, the orientation question, its probe
    readings and the near-empty retry stay with the pass-1 model and prompt.
    Its usage records carry ``model`` = the second model and ``second_pass:
    true``. Only the compare passes it (validated by the tool first); every
    production request body is unchanged.

    Production second reader (#1162): with no ``second_pass_model`` and a
    validated ``LOCAL_LLM_MODEL_OCR_CHECK`` route (``llm.routed_model
    ("ocr_check")``) the same pass-2 branch runs, but the model comes from the
    resolver through caller code ``reocr_check`` (so a model the server does
    not know falls back to ``LOCAL_LLM_MODEL``, still with the plain prompt).
    Without that env nothing changes. Every routed call's record carries the
    model that answered (``model``, and ``routed_fallback`` after a fallback).

    Check-reader fallback (only while pass 2 goes to a DIFFERENT reader, one of
    the two above): after all passes, a page where ``check_fallback_due`` (few
    of pass 1's numbers confirmed, ``OCR_CHECK_MIN_NUMBERS`` /
    ``OCR_CHECK_MIN_CONFIRM``) has its pass 2 read ONCE more with the pass-1
    model's production second-pass request (its halves, ``tile_prompt``, the
    pass-1 system prompt), and that reading replaces the check reading for
    ``reconcile``. No near-empty retry, no further fallback; a failed call keeps
    the check reading. Its records carry ``check_fallback: true``; the 1-based
    pages go to ``diag["check_fallback_pages"]``. With pass 2 on the pass-1
    model nothing of this runs.
    """
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import pymupdf

    lock = threading.Lock()
    blank: dict[int, bool] = {}  # 0-based page -> likely blank back side (#806)
    retried: set[int] = set()  # 1-based pages with a thinking-off retry

    tiles = second_pass_tiles()
    over = {"model": model} if model is not None else {}
    marked = {"reasoning_marker": bool(reasoning_marker)} if reasoning_marker is not None else {}
    # what the usage records carry (codes only): the model and the marker override
    rec_over = {**over, **({"reasoning_marker": "on" if reasoning_marker else "off"}
                           if reasoning_marker is not None else {})}  # fmt: skip
    plain = ocr_prompt == "plain"
    stamp, hand = prompt_variant(ocr_prompt)  # None = the runtime env
    script_rule, script_again = script_variant(ocr_prompt)
    script_retry = not plain and extract_mod.script_retry_on(script_again)
    script_pages: set[int] = set()  # 1-based, pass 1 read again (#1516)
    script_counts = {"before": 0, "after": 0, "seconds": 0.0}
    if ocr_prompt in OCR_PROMPTS:
        rec_over["ocr_prompt"] = ocr_prompt
    # plain: no system message at all, the prompt is the user text only
    system_prompt = "" if plain else reocr_system_prompt(stamp, hand, script_rule)
    plain_kw = {"system_role": False} if plain else {}
    # #1076: pass 2 to another model, plain prompt, no system message. #1162: the
    # production second reader (LOCAL_LLM_MODEL_OCR_CHECK) takes the same branch;
    # its model comes from the resolver (caller ``reocr_check``), not from here.
    checked = second_pass_model is None and llm.routed_model("ocr_check") is not None
    check_reader = second_pass_model is not None or checked
    fallback_pages: set[int] = set()  # 1-based, pass 2 re-read by the pass-1 model
    if second_pass_model is not None:
        second_over = {"model": second_pass_model, "system_role": False}
        second_rec = {"model": second_pass_model, "ocr_prompt": "plain", "second_pass": True}
    else:
        second_over = {"system_role": False}
        second_rec = {"ocr_prompt": "plain", "second_pass": True}

    def call(part: dict, i: int, total: int, k: int = 0, retry: bool = False,
             probe: bool = False, tile: tuple[int, int] | None = None,
             meta: dict | None = None, fallback: bool = False):  # fmt: skip
        """One model call: (answer text, (reasoning_tokens, completion_tokens)).
        ``probe``: a reading that only decides an unsure orientation (#609).
        ``tile``: (part, parts) of a pass-2 page split (#883); ``meta``: the
        sent image's ``image_meta``, copied into the usage record.
        ``fallback``: the check-reader fallback, the pass-1 model's pass-2 request."""
        info: dict = {}
        t0 = time.monotonic()
        error = None
        if retry:  # #806: thinking off through the per-call marker, nothing global
            mode = dict(extract_mod.RETRY_MODE)
            caller = "reocr_retry"
        else:  # #1044: thinking off through the marker; the compare may override
            mode = ocr_mode.reocr_pass_mode(reasoning_marker)
            caller = ("orientation_probe" if probe
                      else "reocr_tile" if tile is not None else "reocr_pass")  # fmt: skip
        # #1076: a pass-2 reading by the job's second model (never the retry,
        # which stays with the pass-1 model, nor a probe, which is pass 1);
        # #1162: or by the production second reader
        second = check_reader and k >= 1 and not retry and not probe and not fallback
        if second:
            lead, system, kw = PLAIN_OCR_PROMPT, "", second_over
            if checked:
                caller = "reocr_check"
        else:
            lead = PLAIN_OCR_PROMPT if plain else tile_prompt(i, total, tile)
            system, kw = system_prompt, {**over, **plain_kw}
        try:
            text = llm.chat(
                system,
                [{"type": "text", "text": lead}, part],
                reasoning_effort="high",
                client=client,
                info=info,
                caller=caller,
                # #1589: the configured OCR budget / timeout, else as before
                # (REOCR_BUDGET, the client's LOCAL_LLM_TIMEOUT_S)
                **{"max_tokens": REOCR_BUDGET, **call_budget.ocr_kwargs()},
                **mode,
                **kw,
            )
            return text, (info.get("reasoning_tokens"), info.get("completion_tokens"))
        except Exception as exc:
            error = exc
            raise
        finally:
            if usage is not None:
                # Reporting must never break the read: a recording failure is
                # logged (class name only) and the pass result stands.
                try:
                    dpi = dpis[k] if k < len(dpis) else None
                    rec = _pass_record(i + 1, k, dpi, info, time.monotonic() - t0, error)
                    if retry:
                        rec.update(retry=True, thinking="off")
                    if probe:
                        rec["orientation_probe"] = True
                    if tile is not None:
                        rec.update(tile=tile[0], tiles=tile[1])
                    if meta:
                        rec.update(meta)
                    rec.update(rec_over)
                    _routed_record(rec, info)  # #1162: only when the resolver routed it
                    if second:
                        rec.update(second_rec)
                    if fallback:
                        rec["check_fallback"] = True
                    if retry and marked:  # the retry always sends RETRY_MODE's marker
                        rec["reasoning_marker"] = "on"
                    with lock:
                        usage.append(rec)
                except Exception as rec_exc:
                    logger.warning("re-OCR pass usage not recorded: %s", type(rec_exc).__name__)
            info.clear()  # the raw answer channels never outlive the call

    def ask(part: dict, i: int, total: int, k: int = 0, tile=None, meta=None) -> str:
        text, tokens = call(part, i, total, k, tile=tile, meta=meta)
        if not retry_thin or blank.get(i):
            return text

        def again() -> str:
            with lock:
                retried.add(i + 1)
            return call(part, i, total, k, retry=True, tile=tile, meta=meta)[0]

        # #806 / #931: the one shared retry (needs_retry, longer text stands,
        # a failed retry keeps the first answer)
        where = f"re-OCR page={i + 1} pass={k + 1}"
        answer, _ = extract_mod.retry_near_empty(text, tokens, again, where=where)
        return answer

    def ask_page(part: dict, i: int, total: int, k: int = 0, meta=None) -> str:
        """A whole-page call; on pass 1 with the #1516 re-read on, a reading
        holding a word that mixes scripts is read once more by the same model
        (``extract.retry_mixed_script``: fewer such words stand)."""
        answer = ask(part, i, total, k, meta=meta)
        if k != 0 or not script_retry:
            return answer
        answer, sr = extract_mod.retry_mixed_script(
            answer, lambda: ask(part, i, total, k, meta=meta),
            where=f"re-OCR page={i + 1} pass={k + 1}",
        )  # fmt: skip
        if sr.tried:
            with lock:
                script_pages.add(i + 1)
                script_counts["before"] += sr.before
                script_counts["after"] += sr.after
                script_counts["seconds"] += sr.seconds
        return answer

    def read(images: list[tuple[dict, dict]], i: int, total: int, k: int = 0) -> str:
        """One pass over one page: one call per image (a whole page, or the
        halves of a pass-2 split, #883), answers joined top to bottom."""
        n = len(images)
        if n == 1:
            return ask_page(images[0][0], i, total, k, meta=images[0][1])
        return "\n".join(
            ask(part, i, total, k, tile=(t, n), meta=meta)
            for t, (part, meta) in enumerate(images, start=1)
        )

    def probe_reader(i: int, total: int):
        def probe_read(image: bytes) -> str:
            return call(llm.image_part(image), i, total, 0, probe=True, meta=image_meta(image))[0]

        return probe_read

    def asker(i: int, recheck: bool = False):
        def ask_rotation(image: bytes, *, client=None):
            asked[0] += 1
            record: dict = {}
            try:
                return orientation.ask_rotation(image, client=client, record=record,
                                                **over, **marked)  # fmt: skip
            finally:
                if record:  # #882: the question itself, counts only
                    with lock:
                        asked_usage.append(orientation.usage_entry(i + 1, record, recheck=recheck))
                if usage is not None and record:
                    rec = {"page": i + 1, "pass": 0, "kind": "orientation", **record, **rec_over}
                    if recheck:
                        rec["recheck"] = True
                    with lock:
                        usage.append(rec)

        return ask_rotation

    def hint_of(page, png: bytes):
        """#882: an explicit rotation in the file (PDF /Rotate, JPEG EXIF)."""
        if ext == "pdf":
            return orientation.pdf_hint(page)
        if ext in ("jpg", "jpeg"):
            return orientation.image_hint(content, png)
        return None

    def orient(page, i: int, total: int) -> orientation.Oriented:
        """#609: the page's rotation, decided once before its passes (the model
        only reports the direction; the image is turned locally). An unsure
        direction is settled by reading both ways at the first dpi; those
        probe readings are recorded in ``usage`` but never used as text.
        #882: ``orientation.decide`` first honours an explicit rotation or
        takes a portrait page as upright, without a model call."""
        if plain:  # #1059: never asked of a specialised OCR model; read as rendered
            return orientation.Oriented(0, orientation.SOURCE_SKIPPED_PLAIN, b"")
        if not orientation.enabled():
            return orientation.Oriented(0, orientation.SOURCE_OFF, b"")
        if blank.get(i):  # a blank back side has no direction to ask about
            return orientation.Oriented(0, orientation.SOURCE_BLANK, b"")
        png = extract_mod._pixmap_png(page, dpis[0])
        o = orientation.decide(png, probe_reader(i, total), hint=hint_of(page, png),
                               client=client, ask=asker(i))  # fmt: skip
        del png
        o.png, o.text = b"", None  # never kept: the passes render their own images
        return o

    def prefiltered(o: orientation.Oriented) -> bool:
        return (
            orientation.mode() == orientation.MODE_PREFILTER
            and o.source in orientation.PREFILTER_SOURCES
        )

    def recheck(page, i: int, total: int, first: orientation.Oriented, text: str | None):
        """#882 safety net on pass 1's reading of a page decided without the
        model; the probe readings are recorded, never used as text."""
        if not prefiltered(first) or not orientation.doubtful(text):
            return None
        png = extract_mod._pixmap_png(page, dpis[0])
        if first.local_rotation:
            png = orientation.rotate_png(png, first.local_rotation)
        first.png = png
        try:
            return orientation.settle(first, text, probe_reader(i, total), client=client,
                                      ask=asker(i, recheck=True))  # fmt: skip
        finally:
            first.png = b""

    def render(page, k: int) -> list[tuple[dict, dict]]:
        """The image(s) of pass ``k`` of a page: (image part, ``image_meta``).
        Rendered in this thread (a PyMuPDF page is not shared with the pool)."""
        png = extract_mod._pixmap_png(page, dpis[k])
        if rot.get(page.number):
            png = orientation.rotate_png(png, rot[page.number])
        pngs = split_png(png, tiles) if k >= 1 else [png]
        del png
        out = [(llm.image_part(p), image_meta(p)) for p in pngs]
        del pngs
        return out

    workers = max(1, min(int(parallel), len(dpis)))
    passes: list[list[str | None]] = [[] for _ in dpis]
    deferred: list[int] = []
    inks: list[float | None] = []
    layers: list[bool | None] = []
    rot: dict[int, int] = {}  # 0-based page -> clockwise turn WE apply (#609)
    recorded: list[int] = []  # per page, the rotation reported (#882: incl. EXIF / PDF)
    sources: list[str] = []
    asked = [0]  # direction questions asked (#882 telemetry)
    asked_usage: list[dict] = []  # their seconds and tokens (#882), counts only

    def read_page(page, i: int, total: int, first: str | None = None):
        """All passes of one page: (answers, True when its second pass is
        deferred). ``first``: pass 1's answer when it was already read (#882
        safety net), so only the later passes are asked."""
        wanted = second_pass_pages is None or (i + 1) in second_pass_pages

        def pass1() -> str:
            return first if first is not None else read(render(page, 0), i, total)

        if len(dpis) > 1 and not wanted:
            return [pass1()], True
        if first is not None or (adaptive and workers == 1 and len(dpis) > 1):
            answers = [pass1()]
            if not adaptive or _NUM.search(answers[0]):  # digits: pass 2 decides them
                answers += [read(render(page, k), i, total, k) for k in range(1, len(dpis))]
            return answers, False
        parts = [render(page, k) for k in range(len(dpis))]
        if workers > 1:
            n = len(parts)
            answers = list(pool.map(read, parts, [i] * n, [total] * n, range(n)))
        else:
            answers = [read(images, i, total, k) for k, images in enumerate(parts)]
        del parts
        return answers, False

    with (
        pymupdf.open(stream=content, filetype=ext) as doc,
        ThreadPoolExecutor(max_workers=workers) as pool,
    ):
        total = doc.page_count if ext == "pdf" else 1
        for i in range(total):
            page = doc[i]
            try:  # a measurement only: a failure leaves the page "unknown", never blank
                ink: float | None = round(page_ink(page), 4)
            except Exception as exc:
                logger.warning("re-OCR ink measure failed: page=%s %s", i + 1, type(exc).__name__)
                ink = None
            layer = bool(page.get_text().strip()) if ext == "pdf" else None
            inks.append(ink)
            layers.append(layer)
            blank[i] = is_blank(ink, layer)
            o = orient(page, i, total)
            rot[i] = o.local_rotation
            first = None
            if prefiltered(o):  # #882: pass 1 first, its reading may ask the model once
                first = read(render(page, 0), i, total)
                if (again := recheck(page, i, total, o, first)) is not None:
                    if again.local_rotation != rot[i]:  # the model reports a turn
                        rot[i], first = again.local_rotation, None  # read it again
                    o = again
            answers, defer = read_page(page, i, total, first)
            recorded.append(o.rotation)
            sources.append(o.source)
            if defer:
                deferred.append(i)
            for k, out in enumerate(passes):
                out.append(answers[k] if k < len(answers) else None)
            del page
        twice = [a for i, a in enumerate(passes[0]) if passes[-1][i] is not None]
        for i in deferred:
            if _shares_numbers(passes[0][i] or "", twice):
                page = doc[i]
                for k in range(1, len(dpis)):
                    passes[k][i] = read(render(page, k), i, total, k)
                del page
        if check_reader:
            for i in range(total):
                for k in range(1, len(dpis)):
                    if passes[k][i] is None or not check_fallback_due(
                        passes[0][i] or "", passes[k][i] or ""
                    ):
                        continue
                    page = doc[i]
                    try:
                        images = render(page, k)
                        n = len(images)
                        passes[k][i] = "\n".join(
                            call(part, i, total, k, tile=None if n == 1 else (t, n),
                                 meta=meta, fallback=True)[0]
                            for t, (part, meta) in enumerate(images, start=1)
                        )  # fmt: skip
                        fallback_pages.add(i + 1)
                    except Exception as exc:  # the check reading stands
                        logger.warning("re-OCR check fallback failed: page=%s %s",
                                       i + 1, type(exc).__name__)  # fmt: skip
                    finally:
                        del page
    if usage is not None:
        usage[:] = _by_page_and_pass(usage)
    if diag is not None:
        diag.update(page_ink=inks, page_text_layer=layers, retried_pages=sorted(retried),
                    check_fallback_pages=sorted(fallback_pages),
                    script_retry_pages=sorted(script_pages),
                    script_mixed_before=script_counts["before"],
                    script_mixed_after=script_counts["after"],
                    script_seconds=round(script_counts["seconds"], 1),
                    rotation=recorded, rotation_source=sources,
                    orientation=orientation.tally(sources, asked[0], asked_usage,
                                                  per_call=False))  # fmt: skip
    return passes


def _numbers(text: str) -> set[float]:
    return {float(t.replace(",", ".")) for t in _NUM.findall(text)}


def _shares_numbers(once: str, twice: list[str]) -> bool:
    """Exactness guard of a deferred second pass (#593 adaptive).

    A page read once differs from its 2-pass text only by ``[?]`` markers on
    lines with digits, which a parser may read differently. Facts of another
    page depend on it only through (a) the parser chosen for the document and
    (b) the inline parser's "same value already seen" drop. (a) cannot
    loosen: a table row's existence is the same with or without the marker
    (Bory and OKB rows; ``test_markers_never_create_table_rows``) or only
    shrinks with it (markdown rows), so a page read once can only push the
    choice to a parser that yields nothing on the confirmable pages. (b)
    needs the same value on both pages: a value is a number printed on its
    page. So when this page shares no number with any page read twice, its
    second pass cannot change what is confirmed; otherwise it is read twice."""
    if not _NUM.search(once):
        return False  # no digit: no marker and no value either way
    seen: set[float] = set()
    for text in twice:
        seen |= _numbers(text or "")
    return bool(_numbers(once) & seen)


def _strip_handwritten_pages(answers: list[str]) -> tuple[list[str], list[int]]:
    """The answers without a leading ``[handwritten]`` line, and the 1-based
    pages that had it."""
    pages, flagged = [], []
    for i, answer in enumerate(answers, start=1):
        if answer.lower().startswith("[handwritten]"):
            flagged.append(i)
            answer = answer.split("\n", 1)[1] if "\n" in answer else ""
        pages.append(answer.strip())
    return pages, flagged


def _strip_handwritten(answers: list[str]) -> tuple[list[str], bool]:
    pages, flagged = _strip_handwritten_pages(answers)
    return pages, bool(flagged)


@dataclass
class Reread:
    pages: list[str]
    method: str  # text_layer (born-digital only) | vision2 | plain
    engine: str
    handwritten: bool = False
    flagged_lines: int = 0
    error: str | None = None
    seconds: float = 0.0  # vision time, for #593 measurements
    parallel: int = 1
    # #593 A/B: render dpi per pass, vision passes per page, pages read once
    dpi: list[int] = field(default_factory=list)
    passes_per_page: list[int] = field(default_factory=list)
    skipped_second_pass_pages: list[int] = field(default_factory=list)
    # #800: one record per vision pass (page, pass, dpi, finish, token counts,
    # seconds); counts only, never the answer
    llm_passes: list[dict] = field(default_factory=list)
    # #806: per rendered page; empty when no page was rendered (text layer, plain)
    page_ink: list[float | None] = field(default_factory=list)
    page_text_layer: list[bool | None] = field(default_factory=list)
    retried_pages: list[int] = field(default_factory=list)  # 1-based, thinking-off retry
    # #1516: pass-1 pages read again for a word mixing scripts (counts, seconds)
    script_retry_pages: list[int] = field(default_factory=list)
    script_mixed_before: int = 0
    script_mixed_after: int = 0
    script_seconds: float = 0.0
    # #609, vision only: per page the clockwise rotation applied before reading
    # and how it was decided; 1-based pages with a chart block / rotated region
    rotation: list[int] = field(default_factory=list)
    rotation_source: list[str] = field(default_factory=list)
    chart_pages: list[int] = field(default_factory=list)
    rotated_region_pages: list[int] = field(default_factory=list)
    ocr_version: str | None = None
    # #882: ``orientation.tally`` (direction questions vs pages decided
    # without one); counts only
    orientation: dict = field(default_factory=dict)
    # 1-based pages with a ``[rotated stamp]`` (stamp variant): never a review
    rotated_stamp_pages: list[int] = field(default_factory=list)
    # #1096: 1-based pages the model flagged handwritten (before the sanity
    # check), those the strict rule set apart as doubtful (recorded, not
    # trusted; empty while the rule is off), and the lines the word-level
    # agreement alone marks (or, while ``REOCR_WORD_AGREEMENT`` is off, would mark)
    handwritten_flagged_pages: list[int] = field(default_factory=list)
    handwritten_doubtful_pages: list[int] = field(default_factory=list)
    word_flag_lines: int = 0
    # 1-based pages whose pass 2 by a DIFFERENT check reader was read again by
    # the pass-1 model (``check_fallback_due``); empty with one model
    check_fallback_pages: list[int] = field(default_factory=list)


VISION_FRONT_KEYS = (
    "ocr_version", "rotation", "rotation_source", "has_chart", "rotated_region", "rotated_stamp",
)  # fmt: skip


def vision_review_codes(rr) -> list[str]:
    """#609 reason codes that send a re-read to review: a chart, a rotated
    region, an unsure orientation. A confidently rotated page read upright is
    not one (it is reported in ``rotation`` / ``rotation_source`` only)."""
    codes = []
    if getattr(rr, "chart_pages", None):
        codes.append("chart_page")
    if getattr(rr, "rotated_region_pages", None):
        codes.append("rotated_region")
    if any(s in orientation.UNSURE_SOURCES for s in getattr(rr, "rotation_source", None) or []):
        codes.append("orientation_unsure")
    return codes


def reocr_dpis(passes: int, purpose: str = "reocr") -> list[int]:
    """Render dpi of each vision pass. ``purpose`` "reocr" (the rewrite path,
    REOCR_DPI / REOCR_SECOND_PASS_DPI) or "reread" (verify-only, REREAD_DPI /
    REREAD_SECOND_PASS_DPI); the two never affect each other."""
    if purpose == "reread":
        first, second = config.REREAD_DPI, config.REREAD_SECOND_PASS_DPI
    elif purpose == "reocr":
        first, second = config.REOCR_DPI, config.REOCR_SECOND_PASS_DPI
    else:
        raise ValueError(f"unknown re-read purpose {purpose!r}")
    return [int(first)] + ([int(second)] if passes >= 2 else [])


def reread(
    name: str, content: bytes, mime: str = "", *, passes: int = 2, doc_ref: object = None,
    parallel: int = 1, second_pass_pages: Collection[int] | None = None,
    purpose: str = "reocr", model: str | None = None, reasoning_marker: bool | None = None,
    ocr_prompt: str | None = None, second_pass_model: str | None = None,
) -> Reread:  # fmt: skip
    """Read a source again, locally. Never raises. ``doc_ref`` (a document id)
    is what logs show: filenames can carry names or diagnoses.
    ``second_pass_pages`` (1-based, ``None`` = all): see ``_vision_passes``;
    only the verify-only re-read passes it, and only in adaptive mode.
    ``purpose``: "reocr" (default, text written back) or "reread" (verify-only);
    it picks the dpi settings (``reocr_dpis``).
    ``model``: see ``_vision_passes`` (dry re-OCR compare only); the
    ``engine`` then names that model. ``reasoning_marker``: see
    ``_vision_passes`` (dry re-OCR compare only, #1044); so are ``ocr_prompt``
    (#1059) and ``second_pass_model`` (#1076). Without ``model`` the
    ``engine`` is LOCAL_LLM_MODEL as before, or, when pass 1 is routed
    (``LOCAL_LLM_MODEL_OCR``, #1162), ``local:<alias>`` of the model that
    answered (``_routed_engine``)."""
    ext = extract_mod._ext(name)
    engine = model or llm.engine_name(llm.model_for("reocr_pass"))
    usage: list[dict] = []  # per-pass LLM usage (#800), kept also when a pass fails
    try:
        if ext in extract_mod.TEXT_EXTS:
            return Reread([content.decode("utf-8", errors="replace")], "plain", "utf-8")
        if ext == "pdf":
            # Only a born-digital text layer is the document's own text; the one
            # decision shared with ingest (#931, ``PdfTextLayer.is_own_text``).
            layer = extract_mod.pdf_text_layer(content)
            if layer.is_own_text():
                return Reread([t.strip() for t in layer.pages], "text_layer", "pymupdf")
        elif ext not in extract_mod.IMAGE_EXTS:
            return Reread([], "none", "-", error=f"unsupported file type .{ext}")
        if _page_count(content, ext) > extract_mod.MAX_VISION_PAGES:
            return Reread([], "none", "-", error="too many pages for vision")
        import httpx

        dpis = reocr_dpis(passes, purpose)
        adaptive = config.REOCR_PASSES_MODE == "adaptive"
        t0 = time.monotonic()
        diag: dict = {}
        with httpx.Client(timeout=config.LOCAL_LLM_TIMEOUT_S) as client:  # one per document
            answers = _vision_passes(
                content, ext, dpis, client, parallel=parallel, adaptive=adaptive,
                second_pass_pages=second_pass_pages if adaptive else None, usage=usage,
                retry_thin=purpose == "reocr", diag=diag, model=model,
                reasoning_marker=reasoning_marker,
                **({"ocr_prompt": ocr_prompt} if ocr_prompt is not None else {}),
                **({"second_pass_model": second_pass_model}
                   if second_pass_model is not None else {}),
            )  # fmt: skip
        seconds = round(time.monotonic() - t0, 1)
        if model is None:
            engine = _routed_engine(usage, engine)
        first, hand_flagged = _strip_handwritten_pages(answers[0])
        stamp_v, hand_v = prompt_variant(ocr_prompt)
        script_v, script_retry_v = script_variant(ocr_prompt)
        # #1096: the model's own reading decides the sanity check (before reconcile)
        hand_pages, hand_doubtful = extract_mod.split_handwriting(hand_flagged, first, hand_v)
        charts = [i for i, p in enumerate(first, start=1) if ocr_markers.has_chart(p)]
        regions = [i for i, p in enumerate(first, start=1) if ocr_markers.has_rotated_region(p)]
        stamps = [i for i, p in enumerate(first, start=1) if ocr_markers.has_rotated_stamp(p)]
        flagged, per_page, skipped, word_lines = 0, [1] * len(first), [], 0
        if passes >= 2:
            stripped, _ = _strip_handwritten([a or "" for a in answers[1]])
            second = [None if a is None else s for a, s in zip(answers[1], stripped, strict=True)]
            word_lines = word_disagreement(first, second)  # #1096: counted either way
            first, flagged = reconcile(first, second)
            per_page = [1 if s is None else 2 for s in second]
            skipped = [i for i, s in enumerate(second, start=1) if s is None]
        return Reread(first, "vision2" if passes >= 2 else "vision", engine, bool(hand_pages),
                      flagged,
                      seconds=seconds, parallel=parallel, dpi=dpis, passes_per_page=per_page,
                      skipped_second_pass_pages=skipped, llm_passes=usage,
                      page_ink=diag.get("page_ink", []),
                      page_text_layer=diag.get("page_text_layer", []),
                      retried_pages=diag.get("retried_pages", []),
                      script_retry_pages=diag.get("script_retry_pages", []),
                      script_mixed_before=diag.get("script_mixed_before", 0),
                      script_mixed_after=diag.get("script_mixed_after", 0),
                      script_seconds=diag.get("script_seconds", 0.0),
                      check_fallback_pages=diag.get("check_fallback_pages", []),
                      rotation=diag.get("rotation", []),
                      rotation_source=diag.get("rotation_source", []),
                      orientation=diag.get("orientation", {}),
                      chart_pages=charts, rotated_region_pages=regions,
                      rotated_stamp_pages=stamps,
                      handwritten_flagged_pages=hand_flagged,
                      handwritten_doubtful_pages=hand_doubtful, word_flag_lines=word_lines,
                      ocr_version=extract_mod.ocr_version(stamp_v, hand_v, script_v,
                                                          script_retry_v))  # fmt: skip
    except llm.LocalLLMError as exc:
        return Reread([], "none", engine, error=str(exc),
                      llm_passes=_by_page_and_pass(usage))  # fmt: skip
    except Exception as exc:  # corrupt file, codec, …
        logger.warning("re-OCR failed for doc %s", doc_ref, exc_info=True)
        return Reread([], "none", "-", error=type(exc).__name__,
                      llm_passes=_by_page_and_pass(usage))  # fmt: skip


def child_lane_models(
    passes: int, *, model: str | None = None, second_pass_model: str | None = None
) -> set[str | None]:
    """The ``llm_lanes`` arbiters a re-OCR child may use (#1162): always the
    production model (as before #1162, and the lane of a routed fallback),
    plus the routed alias of pass 1 / its retries and probes, of the
    orientation question and of pass 2 when they are routed. A dry-run
    override that no task is routed to holds nothing extra (as before)."""
    used = [
        model or llm.model_for("reocr_pass"),
        model or llm.model_for("orientation"),
    ]
    if passes >= 2:
        used.append(second_pass_model or llm.routed_model("ocr_check"))
    keys: set[str | None] = {None}
    for name in used:
        if name and (key := llm.arbiter_key(name)) is not llm.NO_LANE:
            keys.add(key)
    return keys


def reread_isolated(
    name: str, content: bytes, mime: str = "", *, passes: int = 2, doc_ref: object = None,
    parallel: int = 1, second_pass_pages: Collection[int] | None = None,
    purpose: str = "reocr", model: str | None = None, reasoning_marker: bool | None = None,
    ocr_prompt: str | None = None, second_pass_model: str | None = None,
) -> Reread:  # fmt: skip
    """``reread`` in a short-lived child process (#667).

    PyMuPDF buffers, PNGs and allocator fragmentation die with the process, so
    the server's RSS returns to its baseline after every document. The child
    (``reocr_child``) gets only an allowlisted environment, never a secret, and
    reads inside ``local_only``. Never raises: a failed child is a failed
    document, not a failed job. ``model`` (dry re-OCR compare only) rides in
    the header only when given, so every production header is unchanged;
    so do ``reasoning_marker`` (#1044), ``ocr_prompt`` (#1059) and
    ``second_pass_model`` (#1076)."""
    import json as _json
    import subprocess
    import sys

    from oncofiles.curated import reocr_child

    header = (
        _json.dumps(
            {
                "name": name,
                "mime": mime,
                "passes": passes,
                "doc_ref": doc_ref,
                "parallel": parallel,
                "purpose": purpose,
                "second_pass_pages": (
                    None if second_pass_pages is None else sorted(second_pass_pages)
                ),
                **({"model": model} if model is not None else {}),
                **(
                    {"reasoning_marker": bool(reasoning_marker)}
                    if reasoning_marker is not None
                    else {}
                ),
                **({"ocr_prompt": ocr_prompt} if ocr_prompt is not None else {}),
                **(
                    {"second_pass_model": second_pass_model}
                    if second_pass_model is not None
                    else {}
                ),
                # #1162: the parent's validated routes, only when a task is routed
                **({"routes": routes} if (routes := llm.routes()) else {}),
            },
            default=str,  # fmt: skip
        ).encode()
        + b"\n"
    )
    try:
        # #1021: the child's model calls run in another process, so the parent
        # holds their background slots (``parallel`` passes at once) for it;
        # #1162: on every model the child may call (``child_lane_models``).
        with llm_lanes.slots_on(
            child_lane_models(passes, model=model, second_pass_model=second_pass_model),
            llm_lanes.BACKGROUND, slots=max(1, int(parallel or 1)),
        ):  # fmt: skip
            proc = subprocess.run(
                [sys.executable, "-m", "oncofiles.curated.reocr_child"],
                input=header + content,
                capture_output=True,
                env=reocr_child.child_env(),
                check=False,
                # security review 2026-12-15: a hung render in the child must
                # not hold the patient lock and the model slots for ever;
                # subprocess.run kills the child at the deadline
                timeout=CHILD_TIMEOUT_S,
            )
        if proc.returncode != 0:
            tail = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()[-1:]
            logger.warning("re-OCR child failed for doc %s: %s", doc_ref, tail)
            return Reread([], "none", "-", error=f"worker: exit {proc.returncode}")
        out = _json.loads(proc.stdout)
    except subprocess.TimeoutExpired:
        logger.warning("re-OCR child for doc %s: timeout after %ss", doc_ref, CHILD_TIMEOUT_S)
        return Reread([], "none", "-", error="worker: timeout")
    except Exception as exc:  # spawn failure, bad JSON, …
        logger.warning("re-OCR child failed for doc %s", doc_ref, exc_info=True)
        return Reread([], "none", "-", error=f"worker: {type(exc).__name__}")
    peak, peak_vm = out.pop("peak_rss_mb", None), out.pop("peak_vm_mb", None)
    # #1423: the child's model calls count here, for the parent's patient scope
    from oncofiles import llm_usage

    llm_usage.merge_rows(out.pop("llm_usage", None))
    # sizing: memory (#667) and address space, which the child's limit counts (#1618)
    logger.info(
        "re-OCR child for doc %s: peak RSS %s MB, peak address space %s MB", doc_ref, peak, peak_vm
    )
    return Reread(**out)


def rewrite_sidecar(
    old_text: str, rr: Reread, *, previous_engine: str, now: datetime,
    replaced_engine: str | None = None,
) -> str:  # fmt: skip
    """Same front matter with updated extraction keys; the body is the new text.
    ``replaced_engine`` (#831, Tesseract profile only): the old sidecar's engine,
    recorded short."""
    m = _FRONT.match(old_text)
    lines = m.group(1).splitlines() if m else []
    updates = {
        "extraction": rr.method,
        "ocr_engine": rr.engine,
        "handwritten": "true" if rr.handwritten else "false",
        "extracted_at": now.date().isoformat(),
        "reocr_at": now.date().isoformat(),
        "reocr_previous_engine": previous_engine or "unknown",
        "reocr_uncertain_lines": str(rr.flagged_lines),
    }
    if replaced_engine:
        updates["replaced_engine"] = short_engine(replaced_engine)
    drop: set[str] = set()
    if rr.method.startswith("vision"):  # #609: optional keys, readers tolerate their absence
        import json as _json

        updates.update({
            "ocr_version": rr.ocr_version or extract_mod.OCR_VERSION,
            "rotation": _json.dumps(list(rr.rotation)),
            "rotation_source": _json.dumps(list(rr.rotation_source)),
            "has_chart": "true" if rr.chart_pages else "false",
            "rotated_region": "true" if rr.rotated_region_pages else "false",
        })  # fmt: skip
        if getattr(rr, "rotated_stamp_pages", None):
            updates["rotated_stamp"] = "true"
        else:
            drop = {"rotated_stamp"}  # a stale key of an earlier reading
    else:  # a text-layer re-read: no stale vision keys of an earlier reading
        drop = set(VISION_FRONT_KEYS)
    # re-OCR decides handwriting for the whole document only: an ingest
    # reading's per-page list would no longer match the new text
    drop = set(drop) | {"handwritten_pages", "handwritten_doubtful_pages"}
    # nor does a re-read read a rotated region turned (``turned_read`` is
    # ingest only): the new text holds no such block
    drop |= {"turned_tried_pages", "turned_read_pages"}
    if getattr(rr, "handwritten_doubtful_pages", None):  # #1096: recorded, not trusted
        import json as _json

        drop.discard("handwritten_doubtful_pages")
        updates["handwritten_doubtful_pages"] = _json.dumps(list(rr.handwritten_doubtful_pages))
    out, seen = [], set()
    for line in lines:
        key = line.split(":", 1)[0].strip() if ":" in line and not line.startswith(" ") else None
        if key in drop:
            continue
        if key in updates:
            out.append(f"{key}: {updates[key]}")
            seen.add(key)
        else:
            out.append(line)
    out += [f"{k}: {v}" for k, v in updates.items() if k not in seen]
    body = "\n\n".join(f"<!-- page {i} -->\n{p}" for i, p in enumerate(rr.pages, start=1))
    return "---\n" + "\n".join(out) + "\n---\n\n" + body.strip() + "\n"


def _body(text: str) -> str:
    """Sidecar text without its front matter and page markers."""
    return _PAGE_MARKER.sub(" ", _FRONT.sub("", text or "", count=1))


def _date_key(token: str) -> str:
    """One key per printed date: ``5.3.2027``, ``05. 03. 2027``,
    ``2027-03-05`` and ``5.III.2027`` are the same day (#1168: a Roman month
    reads as its number); a 2-digit year stays as printed."""
    t = re.sub(r"\s", "", roman_month.normalise(token))
    if "-" in t:
        y, m, d = t.split("-")
    else:
        d, m, y = t.split(".")
    return f"{int(d)}.{int(m)}.{y}"


def _tokens(text: str) -> tuple[set[str], set[str]]:
    body = roman_month.normalise(_body(text))  # #1168: "21.XI.2031" is a date
    dates = {_date_key(m.group(0)) for m in _DATE_TOKEN.finditer(body)}
    rest = _DATE_TOKEN.sub(" ", body)  # a date never also counts as numbers
    nums = {m.group(0).replace(",", ".") for m in _NUM_TOKEN.finditer(rest)}
    return nums, dates


def _chars(text: str) -> int:
    """Non-whitespace characters of the body (page joins do not count)."""
    return len(re.sub(r"\s", "", _body(text)))


def _words(text: str) -> set[str]:
    """Distinct words of the body: NFC, lower-case, letters only (diacritics
    kept), at least ``WORD_MIN_LEN`` long."""
    import unicodedata

    body = unicodedata.normalize("NFC", _body(text)).lower()
    return {w for w in _WORD.findall(body) if len(w) >= WORD_MIN_LEN}


def word_overlap(old_text: str, new_text: str) -> float | None:
    """Share of the old text's distinct words that the new text still has
    (#806), rounded; ``None`` when the old text has no such word."""
    old = _words(old_text)
    if not old:
        return None
    return round(len(old & _words(new_text)) / len(old), 3)


LOST_DATE_SHAPES_TOP = 5
LOST_DATE_SHAPE_MAX = 20


def date_shape(token: str) -> str:
    """Masked shape of a printed token (#831 diagnostic): every digit becomes
    ``9``, every letter ``a``, punctuation and spaces stay, at most
    ``LOST_DATE_SHAPE_MAX`` characters. Never the value."""
    out = "".join("9" if c.isdigit() else "a" if c.isalpha() else c for c in token)
    return out[:LOST_DATE_SHAPE_MAX]


def date_key_plausible(key: str, *, today: date | None = None) -> bool:
    """Is a ``_date_key`` a real calendar day with a four-digit year between
    1900 and next year? A two-digit year or an impossible day is not."""
    try:
        d, m, y = key.split(".")
        if len(y) != 4:
            return False
        day = date(int(y), int(m), int(d))
    except ValueError:
        return False
    top = (today or datetime.now(UTC).date()).year + 1
    return 1900 <= day.year <= top


def lost_date_profile(old_text: str, new_text: str, *, today: date | None = None) -> dict:
    """What the dates the new text no longer has look like (#831): a top-5
    histogram of their masked shapes and how many parse to a plausible day.
    One entry per lost date (as ``missing_dates`` counts them), the shape of
    its first printing in the old text. Shapes and counts only."""
    _, new_dates = _tokens(new_text)
    body = roman_month.normalise(_body(old_text))
    first: dict[str, str] = {}
    for m in _DATE_TOKEN.finditer(body):
        first.setdefault(_date_key(m.group(0)), m.group(0))
    shapes: dict[str, int] = {}
    plausible = implausible = 0
    for key, printed in first.items():
        if key in new_dates:
            continue
        shape = date_shape(printed)
        shapes[shape] = shapes.get(shape, 0) + 1
        if date_key_plausible(key, today=today):
            plausible += 1
        else:
            implausible += 1
    top = sorted(shapes.items(), key=lambda kv: (-kv[1], kv[0]))[:LOST_DATE_SHAPES_TOP]
    return {
        "lost_date_shapes": dict(top),
        "lost_dates_plausible": plausible,
        "lost_dates_implausible": implausible,
    }


def token_loss(old_text: str, new_text: str) -> dict:
    """Generic loss check: how many printed numbers and dates of the old text
    the new one no longer has (sets, front matter and page markers ignored),
    the character counts and the word overlap (#806), plus the masked shapes
    of the lost dates (#831, diagnostic only, never part of a decision).
    Counts and shapes only, never the tokens themselves."""
    old_nums, old_dates = _tokens(old_text)
    new_nums, new_dates = _tokens(new_text)
    return {
        "missing_numbers": len(old_nums - new_nums),
        "missing_dates": len(old_dates - new_dates),
        "old_chars": _chars(old_text),
        "new_chars": _chars(new_text),
        "word_overlap": word_overlap(old_text, new_text),
        **lost_date_profile(old_text, new_text),
    }


def near_empty_pages(pages: list[str]) -> list[int]:
    """1-based numbers of pages whose stripped text is shorter than
    ``NEAR_EMPTY_CHARS``."""
    return [i for i, p in enumerate(pages, start=1) if len((p or "").strip()) < NEAR_EMPTY_CHARS]


_PAGE_SPLIT = re.compile(r"<!--\s*page\s+(\d+)\s*-->")


def old_page_chars(old_text: str) -> dict[int, int] | None:
    """Stripped character count per page of the OLD sidecar, by its page
    markers; ``None`` when it has none (Cowork-era sidecars): the old text
    of a single page is then unknown."""
    body = _FRONT.sub("", old_text or "", count=1)
    parts = _PAGE_SPLIT.split(body)
    if len(parts) < 3:
        return None
    out: dict[int, int] = {}
    for num, text in zip(parts[1::2], parts[2::2], strict=True):
        out[int(num)] = out.get(int(num), 0) + len(text.strip())
    return out


def blank_pages(
    empty_pages: list[int], ink: list, text_layer: list, old_chars: dict[int, int] | None
) -> list[int]:
    """The near-empty pages (1-based) that are blank back sides (#806): low
    ink, no text layer AND the old sidecar's text of that same page was
    near-empty too. Without old page markers (``old_chars`` None) or without
    that page in them, no page is blank: a blank never loosens the guard."""
    if old_chars is None:
        return []

    def at(values: list, page: int):
        return values[page - 1] if 0 < page <= len(values) else None

    return [
        p for p in empty_pages
        if p in old_chars and old_chars[p] < NEAR_EMPTY_CHARS
        and is_blank(at(ink, p), at(text_layer, p))
    ]  # fmt: skip


# ── Tesseract baseline profile (#831) ───────────────────────────────────


def sidecar_engine(text: str) -> str:
    """``ocr_engine`` of a sidecar's front matter, unquoted; "" when the text
    has no front matter or no such key."""
    m = _FRONT.match(text or "")
    if not m:
        return ""
    for line in m.group(1).splitlines():
        if line.startswith("ocr_engine:"):
            return line.split(":", 1)[1].strip().strip("\"'").strip()
    return ""


def is_tesseract_engine(engine: str | None) -> bool:
    """Does the engine name start with ``tesseract`` (any case, quoted or not)?"""
    return str(engine or "").strip().strip("\"'").strip().lower().startswith("tesseract")


def short_engine(engine: str) -> str:
    """An engine name as a short, single-line front-matter value."""
    clean = re.sub(r"[^\w .()/+-]", " ", str(engine or ""))
    return re.sub(r"\s+", " ", clean).strip()[:REPLACED_ENGINE_MAX].strip() or "unknown"


def guard_profile(old_text: str) -> str | None:
    """The guard profile of a rewrite, decided by the OLD sidecar alone:
    ``tesseract_baseline`` when its ``ocr_engine`` starts with ``tesseract``
    and ``REOCR_TESSERACT_PROFILE`` is on; None = the standard rules."""
    if not config.REOCR_TESSERACT_PROFILE:
        return None
    return TESSERACT_PROFILE if is_tesseract_engine(sidecar_engine(old_text)) else None


def uncertain_share(text: str) -> float:
    """Share of the numeric tokens of a sidecar body (numbers and dates, every
    occurrence, a date counted once) that sit on a line carrying ``[?]``.
    0.0 for a text without any numeric token. A number only."""
    total = marked = 0
    for line in roman_month.normalise(_body(text)).splitlines():
        n = len(_DATE_TOKEN.findall(line)) + len(_NUM_TOKEN.findall(_DATE_TOKEN.sub(" ", line)))
        total += n
        if "[?]" in line:
            marked += n
    return round(marked / total, 3) if total else 0.0


def near_empty_by_ink(
    empty_pages: list[int], ink: Collection | None, text_layer: Collection | None
) -> tuple[list[int], list[str]]:
    """Near-empty pages judged by the page's own ink (#831, Tesseract profile):
    (blank pages, reason codes). A page with measured ink below
    ``BLANK_INK_MAX`` and no text layer is a blank back side (``is_blank``); a
    page with more ink, or with a text layer, visibly has content the model
    did not return (``near_empty_page_with_ink``); a page whose ink is unknown
    (not measured, or a candidate kept without it) is never blank
    (``near_empty_unknown_ink``)."""
    ink, text_layer = list(ink or []), list(text_layer or [])

    def at(values: list, page: int):
        return values[page - 1] if 0 < page <= len(values) else None

    blank, with_ink, unknown = [], False, False
    for page in empty_pages:
        value = at(ink, page)
        if not isinstance(value, int | float) or isinstance(value, bool):
            unknown = True
        elif is_blank(value, at(text_layer, page)):
            blank.append(page)
        else:
            with_ink = True
    reasons = ["near_empty_page_with_ink"] * with_ink + ["near_empty_unknown_ink"] * unknown
    return blank, reasons


def trusted_loss(
    profile: str | None, lost_code_counts: dict[str, int], trusted_codes: Collection | None
) -> tuple[dict[str, int], str | None]:
    """(lost_trusted_codes, blocking reason or None) under the Tesseract
    profile (#831, infra condition): a code the new text loses or re-dates
    (``lost_codes``) still blocks when the document has an active stored fact
    with that code that is machine-verified, verified or corrected
    (``trusted_codes``, loaded by the caller). ``None`` = the stored facts
    could not be looked up: with any lost code the decision fails closed
    (``lost_trusted_values_unknown``). Codes and counts only."""
    if profile != TESSERACT_PROFILE or not lost_code_counts:
        return {}, None
    if trusted_codes is None:
        return {}, "lost_trusted_values_unknown"
    trusted = {str(c) for c in trusted_codes}
    hit = {code: n for code, n in lost_code_counts.items() if code in trusted}
    return hit, ("lost_trusted_values" if hit else None)


def profile_reasons(
    profile: str | None, reasons: list[str], new_text: str, *,
    empty_pages: list[int] | None = None, ink: Collection | None = None,
    text_layer: Collection | None = None, trusted_reason: str | None = None,
) -> tuple[list[str], list[str], float | None]:  # fmt: skip
    """(blocking reasons, baseline_untrusted, uncertain_share) of a decision.
    Without a profile the reasons are returned as they are. Under
    ``tesseract_baseline`` the ``BASELINE_UNTRUSTED_REASONS`` move to the
    second list (reported, not blocking), the near-empty pages are judged by
    their ink (``near_empty_by_ink``) and ``uncertain_share_high`` is added
    when too many of the new text's numbers are uncertain."""
    if profile != TESSERACT_PROFILE:
        return list(reasons), [], None
    untrusted = [r for r in reasons if r in BASELINE_UNTRUSTED_REASONS]
    blocking = [trusted_reason] if trusted_reason else []  # from ``trusted_loss``
    blocking += [r for r in reasons if r not in BASELINE_UNTRUSTED_REASONS]
    blocking += near_empty_by_ink(empty_pages or [], ink, text_layer)[1]
    share = uncertain_share(new_text)
    if share > UNCERTAIN_SHARE_MAX:
        blocking.append("uncertain_share_high")
    return blocking, untrusted, share


def review_reasons(
    lost: list[str], loss: dict, empty_pages: list[int], blank: Collection[int] = ()
) -> list[str]:
    """Reason codes that stop a rewrite (empty list: it may be written).
    A near-empty page alone is not a stop; a blank page (``blank``, #806)
    never counts toward ``near_empty_with_loss``."""
    reasons = []
    if lost:
        reasons.append("lost_values")
    if loss["missing_dates"] > REVIEW_MISSING_DATES:
        reasons.append("missing_dates")
    if loss["missing_numbers"] > REVIEW_MISSING_NUMBERS:
        reasons.append("missing_numbers")
    missed = [p for p in empty_pages if p not in set(blank)]
    if missed and (
        loss["missing_numbers"] > 0
        or loss["new_chars"] < NEAR_EMPTY_CHARS_RATIO * loss["old_chars"]
    ):
        reasons.append("near_empty_with_loss")
    if loss["new_chars"] < TEXT_SHRUNK_RATIO * loss["old_chars"]:
        reasons.append("text_shrunk")
    overlap = loss.get("word_overlap")
    if overlap is not None and overlap < MIN_WORD_OVERLAP:
        reasons.append("low_word_overlap")
    return reasons


@dataclass
class DocResult:
    document_id: int
    filename: str
    reasons: list[str]
    result: str = "pending"  # previewed | rewritten | review | failed | skipped
    method: str | None = None
    engine: str | None = None
    pages: int = 0
    uncertain_before: int = 0
    uncertain_after: int = 0
    facts_machine: int = 0
    facts_unverified: int = 0
    backup: str | None = None
    # review in a real run: Drive id of the kept new transcription in logs
    # (``_reocr-candidate-…``), or the exception class name when writing it failed
    candidate: str | None = None
    candidate_error: str | None = None
    # #805: codes of values the old text had and the new one drops or re-dates,
    # with how often; never the value or its date (job reports carry codes only)
    lost_codes: dict[str, int] = field(default_factory=dict)
    error: str | None = None
    dpi: list[int] = field(default_factory=list)  # #593 A/B
    passes_per_page: list[int] = field(default_factory=list)
    skipped_second_pass_pages: list[int] = field(default_factory=list)
    # #800: per-pass LLM usage (``usage_summary``); counts only
    llm_passes: list[dict] = field(default_factory=list)
    reasoning_tokens_max: int | None = None
    completion_tokens_max: int | None = None
    budget: int = REOCR_BUDGET
    truncated_passes: list[dict] = field(default_factory=list)  # {"page", "pass"}
    # generic loss guard: counts and page numbers only, never tokens
    missing_numbers: int = 0
    missing_dates: int = 0
    # #831 diagnostic: masked shapes of the lost dates (digits 9, letters a; top 5)
    # and how many parse to a plausible day; never a value, never a decision input
    lost_date_shapes: dict[str, int] = field(default_factory=dict)
    lost_dates_plausible: int = 0
    lost_dates_implausible: int = 0
    near_empty_pages: list[int] = field(default_factory=list)
    old_chars: int = 0
    new_chars: int = 0
    review_reasons: list[str] = field(default_factory=list)
    decision: str | None = None  # rewrite | review (also on a dry run)
    # #806: rounded floats, page numbers and booleans only, never content
    word_overlap: float | None = None
    page_ink: list[float | None] = field(default_factory=list)
    page_text_layer: list[bool | None] = field(default_factory=list)
    blank_pages: list[int] = field(default_factory=list)
    retried_pages: list[int] = field(default_factory=list)
    # #831: guard profile of the decision (None = standard rules); reason codes
    # computed but not blocking under it; share of numbers on ``[?]`` lines
    profile: str | None = None
    baseline_untrusted: list[str] = field(default_factory=list)
    uncertain_share: float | None = None
    # #831: lost codes that have an active machine/verified/corrected stored fact
    lost_trusted_codes: dict[str, int] = field(default_factory=dict)
    # #609: per page rotation (degrees) and how it was decided; page numbers only
    rotation: list[int] = field(default_factory=list)
    rotation_source: list[str] = field(default_factory=list)
    chart_pages: list[int] = field(default_factory=list)
    # #882: ``orientation.tally`` of this document's read, counts only
    orientation: dict = field(default_factory=dict)


@dataclass
class ReocrReport:
    dry_run: bool
    documents: list[DocResult] = field(default_factory=list)
    warnings: list[dict] = field(default_factory=list)  # #800: reocr_pass_truncated

    def orientation_totals(self) -> dict:
        """#882: the run's direction questions vs pages decided without one."""
        total: dict = {}
        for d in self.documents:
            orientation.add_tally(total, d.orientation)
        return total

    def to_dict(self) -> dict:
        return {"dry_run": self.dry_run, "documents": [asdict(d) for d in self.documents],
                "warnings": [dict(w) for w in self.warnings],
                "orientation": self.orientation_totals()}  # fmt: skip


from oncofiles.curated.facts_rules import INLINE_CATEGORIES as _INLINE_CATEGORIES  # noqa: E402


def _facts_of(text: str, vocab) -> set[tuple]:
    """(code, value, day) of every coded fact a sidecar text yields."""
    from oncofiles.curated.facts_rules import extract_lab_facts
    from oncofiles.curated.indexer import category_for, parse_sidecar

    front, pages = parse_sidecar(text)
    day = str(front.get("doc_date") or "")[:10] or None
    if day and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        day = None  # a month-precision "YYYY-MM" (#919) is no report day
    category = category_for(str(front.get("doc_type") or "other")).value
    facts, _ = extract_lab_facts(pages, vocab, report_date=day,
                                 inline=category in _INLINE_CATEGORIES)  # fmt: skip
    return {
        (f["code"], f["value_num"] if f["value_num"] is not None else f["value_text"],
         (f["occurred_at"] or day or "")[:10])
        for f in facts if f.get("code")
    }  # fmt: skip


def lost_values(old_text: str, new_text: str, vocab) -> list[str]:
    """What the new transcription would silently drop (#660 guard): a code with
    its value the old text had, missing from the new one, or present with a
    different date. A re-OCR that loses anything is not written."""
    old, new = _facts_of(old_text, vocab), _facts_of(new_text, vocab)
    new_cv = {(c, v): d for c, v, d in new}
    out = []
    for c, v, d in sorted(old, key=str):
        if (c, v) not in new_cv:
            out.append(f"{c} {v} missing")
        elif new_cv[(c, v)] != d:
            out.append(f"{c} {v} re-dated {d}->{new_cv[(c, v)]}")
    return out


_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_.\-]{0,31}")


def lost_codes(lost: list[str]) -> dict[str, int]:
    """``lost_values`` output reduced to {code: count} for reports (#805).
    Only the leading code token survives; the value and dates never do. A
    token that does not look like a code is counted as ``unknown``."""
    out: dict[str, int] = {}
    for item in lost or []:
        head = str(item).split(" ", 1)[0]
        code = head if _CODE.fullmatch(head) else "unknown"
        out[code] = out.get(code, 0) + 1
    return dict(sorted(out.items()))


def redact_report(report):
    """Read-side redaction of a persisted job report (#805): rows written
    before the fix carry ``lost`` strings ("CODE value missing"); each becomes
    ``lost_codes``. Nothing is migrated or deleted in the DB."""
    if not isinstance(report, dict) or not isinstance(report.get("documents"), list):
        return report
    docs = []
    for d in report["documents"]:
        if isinstance(d, dict) and "lost" in d:
            raw = d.get("lost")
            d = {k: v for k, v in d.items() if k != "lost"}
            d["lost_codes"] = lost_codes(raw if isinstance(raw, list) else [])
        docs.append(d)
    return {**report, "documents": docs}


CANDIDATE_PREFIX = "_reocr-candidate-"
CANDIDATE_KIND = "reocr_candidate"
_CANDIDATE_HEAD = re.compile(r"\A---\n(.*?)\n---\n", re.S)


def candidate_text(new_sidecar: str, doc: dict, res: DocResult, *, passes: int, now) -> str:
    """A re-OCR candidate file: a header block that says what the file is
    (names, engine, dpi, reason CODES; never a value), then the complete
    sidecar text a rewrite would have written, verbatim."""
    import json

    head = [
        f"kind: {CANDIDATE_KIND}",
        f"source_file: {json.dumps(doc['filename'], ensure_ascii=False)}",
        f"document_id: {doc['document_id']}",
        f"method: {res.method or 'unknown'}",
        f"engine: {res.engine or 'unknown'}",
        f"dpi: [{', '.join(str(x) for x in res.dpi)}]",
        f"passes: {passes}",
        f"review_reasons: [{', '.join(res.review_reasons)}]",
        f"created: {now.isoformat()}",
    ]
    if res.page_ink:  # #831: lets a later promotion judge a near-empty page by its ink
        head[-1:-1] = [f"page_ink: {json.dumps(res.page_ink)}",
                       f"page_text_layer: {json.dumps(res.page_text_layer)}"]  # fmt: skip
    if res.profile:  # #831: only under a profile
        head[-1:-1] = [f"profile: {res.profile}",
                       f"baseline_untrusted: [{', '.join(res.baseline_untrusted)}]"]  # fmt: skip
    return "---\n" + "\n".join(head) + "\n---\n" + new_sidecar


def candidate_sidecar_text(text: str) -> str | None:
    """The sidecar text inside a candidate file (its header block removed);
    None when the file does not start with a ``kind: reocr_candidate`` header."""
    m = _CANDIDATE_HEAD.match(text or "")
    if not m or f"kind: {CANDIDATE_KIND}" not in m.group(1).splitlines():
        return None
    rest = text[m.end() :]
    return rest if rest.strip() else None


def candidate_page_ink(text: str) -> tuple[list | None, list | None]:
    """(page_ink, page_text_layer) recorded in a candidate's header block;
    (None, None) for a candidate written before the ink was recorded (#831)
    or with an unreadable value."""
    import json

    m = _CANDIDATE_HEAD.match(text or "")
    found: dict[str, list | None] = {"page_ink": None, "page_text_layer": None}
    for line in m.group(1).splitlines() if m else []:
        key, _, value = line.partition(":")
        if key in found:
            try:
                parsed = json.loads(value.strip())
            except ValueError:
                parsed = None
            found[key] = parsed if isinstance(parsed, list) else None
    if found["page_ink"] is None:
        return None, None
    return found["page_ink"], found["page_text_layer"]


# Skip reason for a document automatic selection leaves out (#674, #827, #835).
REOCR_HANDLED_BEFORE_SKIP = (
    "handled before: re-OCR'd (backup), restored (kept text) or sent to review "
    "with a candidate in logs; list it explicitly to read it again"
)


# Reason code of that skip in a plan's ``excluded_before_limit`` counts (#894).
HANDLED_BEFORE = "handled_before"


def handled_before(log_names: list[str], filename: str) -> bool:
    """Does the logs folder show this document was re-OCR'd before (a backup),
    deliberately restored (the kept re-OCR text, or the copy a restore or a
    candidate promotion keeps of the replaced sidecar) or sent to review with
    its new text kept (a candidate)? (#674, #894) Automatic selection skips
    it; an explicitly listed document is read again."""
    from oncofiles.curated.runner import nfc

    name = re.escape(nfc(filename))
    exact = re.compile(
        rf"_(?:reocr-(?:backup|text|candidate)|restore-backup)-\d{{8}}(?:-\d{{6}})?-{name}\.md"
    )
    return any(exact.fullmatch(nfc(n)) for n in log_names)


def auto_selection_skip(doc: dict, log_names: list[str]) -> str | None:
    """The ONE rule for leaving a document out of an automatic re-OCR (#894):
    ``HANDLED_BEFORE`` when it was not listed explicitly and the logs folder
    shows it was handled before, else ``None``. Planning (``start_reocr``,
    before ``limit``) and ``run_reocr`` both ask this."""
    if doc.get("explicit"):
        return None
    return HANDLED_BEFORE if handled_before(log_names, doc["filename"]) else None


def logs_listing(drive, root_id: str) -> tuple[str, list[str]]:
    """The contract's logs folder id and the NFC names in it: one walk, one
    README read and one listing, whatever the number of documents."""
    from oncofiles.curated.runner import nfc

    logs_id = _logs_folder_id(drive, root_id)
    return logs_id, [nfc(i.name) for i in drive.list_children(logs_id)]


def run_reocr(
    drive,
    root_id: str,
    docs: list[dict],
    vocab,
    *,
    dry_run: bool = True,
    passes: int = 2,
    now: datetime,
    stop=lambda: False,
    reader=None,
    rss_limit_mb: float | None = None,
    rss_mb=None,
) -> ReocrReport:
    """Blocking. ``docs``: document_id, filename, gdrive_id, sidecar_id, mime,
    engine, reasons, and ``trusted_codes`` (codes of the document's active
    machine/verified/corrected stored facts; missing or None = unknown, which
    fails closed under the Tesseract profile, #831).
    Writes only when ``dry_run`` is False (caller holds
    ``contract_writes()``); one document at a time, backup before update.
    ``reader`` reads a source (``reread_isolated`` in production, #667). With
    ``rss_limit_mb``, no document is started while RSS is above it."""
    import gc

    reader = reader or reread  # looked up at call time (tests patch reread)
    if rss_mb is None:
        from oncofiles.memory import get_rss_mb as rss_mb
    from oncofiles.curated.facts_rules import extract_lab_facts

    report = ReocrReport(dry_run=dry_run)
    logs_id, log_names = logs_listing(drive, root_id)
    for d in docs:
        res = DocResult(d["document_id"], d["filename"], list(d.get("reasons") or []))
        report.documents.append(res)
        llm_lanes.yield_to_interactive()  # #1021 checkpoint: a waiting chat goes first
        if stop():
            res.result, res.error = "skipped", "stopping"
            continue
        if auto_selection_skip(d, log_names):
            # #674: re-OCR'd before, its old sidecar was restored on purpose, or a
            # review already left a candidate in logs
            # #835: the message names all three cases, the candidate included (#827)
            # #894: start_reocr applies the same rule before ``limit``; this stays
            # as the last check (logs may change between plan and run)
            res.result, res.error = "skipped", REOCR_HANDLED_BEFORE_SKIP
            continue
        if rss_limit_mb and (now_rss := rss_mb()) > rss_limit_mb:
            res.result, res.error = "skipped", f"rss {now_rss:.0f} MB > {rss_limit_mb:.0f} MB"
            continue
        try:
            try:
                old = read_sidecar_text(drive, d["sidecar_id"], errors="replace")
                source = read_source(drive, d["gdrive_id"])
            except DownloadTooLargeError as exc:  # never read; the batch goes on
                res.result, res.error = "skipped", exc.code
                continue
            res.uncertain_before = old.count("[?]")
            rr = reader(d["filename"], source, d.get("mime") or "",
                        passes=passes, doc_ref=d["document_id"])  # fmt: skip
            # #800: usage is reported also for a failed read; report only, the
            # rewrite/review decision below is unchanged
            summary, warns = report_usage(d["document_id"], getattr(rr, "llm_passes", None) or [])
            for key, value in summary.items():
                setattr(res, key, value)
            report.warnings += warns
            if rr.error or not any(p.strip() for p in rr.pages):
                res.result, res.error = "failed", rr.error or "no text"
                continue
            res.method, res.engine, res.pages = rr.method, rr.engine, len(rr.pages)
            res.dpi, res.passes_per_page = rr.dpi, rr.passes_per_page
            res.skipped_second_pass_pages = rr.skipped_second_pass_pages
            res.profile = guard_profile(old)  # #831: decided by the old sidecar alone
            new = rewrite_sidecar(
                old, rr, previous_engine=d.get("engine") or "", now=now,
                replaced_engine=sidecar_engine(old) if res.profile else None,
            )  # fmt: skip
            res.uncertain_after = new.count("[?]")
            lost = lost_values(old, new, vocab)  # internal only: carries values (#805)
            res.lost_codes = lost_codes(lost)
            loss = token_loss(old, new)
            res.missing_numbers, res.missing_dates = loss["missing_numbers"], loss["missing_dates"]
            res.old_chars, res.new_chars = loss["old_chars"], loss["new_chars"]
            res.word_overlap = loss["word_overlap"]
            res.lost_date_shapes = loss["lost_date_shapes"]
            res.lost_dates_plausible = loss["lost_dates_plausible"]
            res.lost_dates_implausible = loss["lost_dates_implausible"]
            res.page_ink = list(getattr(rr, "page_ink", None) or [])
            res.page_text_layer = list(getattr(rr, "page_text_layer", None) or [])
            res.retried_pages = list(getattr(rr, "retried_pages", None) or [])
            res.near_empty_pages = near_empty_pages(rr.pages)
            res.blank_pages = blank_pages(res.near_empty_pages, res.page_ink,
                                          res.page_text_layer, old_page_chars(old))  # fmt: skip
            res.lost_trusted_codes, trusted_reason = trusted_loss(
                res.profile, res.lost_codes, d.get("trusted_codes")
            )
            res.review_reasons, res.baseline_untrusted, res.uncertain_share = profile_reasons(
                res.profile,
                review_reasons(lost, loss, res.near_empty_pages, res.blank_pages),
                new, empty_pages=res.near_empty_pages, ink=res.page_ink,
                text_layer=res.page_text_layer, trusted_reason=trusted_reason,
            )  # fmt: skip
            # #609: a chart, rotated region or unsure orientation is always a
            # person's decision (never loosened by a profile); a confident
            # rotation is reported in res.rotation / rotation_source only
            res.rotation = list(getattr(rr, "rotation", None) or [])
            res.rotation_source = list(getattr(rr, "rotation_source", None) or [])
            res.orientation = dict(getattr(rr, "orientation", None) or {})
            res.chart_pages = list(getattr(rr, "chart_pages", None) or [])
            res.review_reasons += [c for c in vision_review_codes(rr)
                                   if c not in res.review_reasons]  # fmt: skip
            if res.profile:  # #831: blank by the page's own ink, no old page markers needed
                res.blank_pages = near_empty_by_ink(res.near_empty_pages, res.page_ink,
                                                    res.page_text_layer)[0]  # fmt: skip
            if LOCAL_REREAD in (d.get("reasons") or ()):  # #1096: candidate only, never a rewrite
                res.review_reasons.append(LOCAL_REREAD_REVIEW)
            res.decision = "review" if res.review_reasons else "rewrite"
            logger.info(
                "re-OCR loss check doc=%s missing_numbers=%d missing_dates=%d "
                "near_empty_pages=%s blank_pages=%s retried_pages=%s old_chars=%d "
                "new_chars=%d word_overlap=%s decision=%s reasons=%s profile=%s "
                "baseline_untrusted=%s uncertain_share=%s uncertain_before=%d "
                "uncertain_after=%d",
                d["document_id"], res.missing_numbers, res.missing_dates,
                res.near_empty_pages, res.blank_pages, res.retried_pages, res.old_chars,
                res.new_chars, res.word_overlap, res.decision,
                ",".join(res.review_reasons) or "-", res.profile or "-",
                ",".join(res.baseline_untrusted) or "-", res.uncertain_share,
                res.uncertain_before, res.uncertain_after,  # #805: [?] line counts
            )  # fmt: skip
            facts, _ = extract_lab_facts(rr.pages, vocab, unreliable=rr.handwritten, inline=True)
            coded = [f for f in facts if f.get("code")]
            res.facts_machine = sum(1 for f in coded if f["verification"] == "machine")
            res.facts_unverified = len(coded) - res.facts_machine
            if dry_run:
                res.result = "previewed"
                continue
            if res.review_reasons:  # never shrink the record silently: a person decides
                res.result = "review"
                # the sidecar stays; the new text is kept next to it in logs.
                # One attempt, never retried; a failure does not stop the run.
                try:
                    res.candidate = drive.create_text(
                        logs_id,
                        f"{CANDIDATE_PREFIX}{now:%Y%m%d-%H%M%S}-{d['filename']}.md",
                        candidate_text(new, d, res, passes=passes, now=now),
                    )
                except Exception as exc:
                    res.candidate_error = type(exc).__name__
                    logger.warning("re-OCR candidate of doc %s not written: %s",
                                   d["document_id"], res.candidate_error)  # fmt: skip
                continue
            # time to the second (#674): a same-day retry gets its own backup;
            # create_text still refuses an existing name, it never overwrites
            name = f"_reocr-backup-{now:%Y%m%d-%H%M%S}-{d['filename']}.md"
            res.backup = drive.create_text(logs_id, name, old)  # before any change
            # #1052: a person's fact reviews survive the new transcription
            drive.update_text(d["sidecar_id"], fact_review_journal.carry(old, new))
            res.result = "rewritten"
        except Exception as exc:
            logger.exception("re-OCR of doc %s failed", d.get("document_id"))
            res.result, res.error = "failed", type(exc).__name__
        finally:
            gc.collect()
    return report


# ── restore a re-OCR backup (#806) ──────────────────────────────────────


def read_sidecar_text(drive, file_id: str, *, listed_size=0, errors: str = "strict") -> str:
    """A sidecar (or a sidecar-shaped file of the logs folder: a backup, a
    candidate) by id, within ``drive_ops.MAX_SIDECAR_BYTES``. A larger file
    raises ``DownloadTooLargeError`` and is never read."""
    data = drive.download_capped(
        file_id, max_bytes=drive_ops.MAX_SIDECAR_BYTES, listed_size=listed_size
    )
    return data.decode("utf-8", errors=errors)


def read_source(drive, file_id: str) -> bytes:
    """An original to read again, within the extractor's own file limit
    (``extract.MAX_FILE_BYTES``); a larger file raises ``DownloadTooLargeError``."""
    return drive.download_capped(file_id, max_bytes=extract_mod.MAX_FILE_BYTES)


class RestoreRefusedError(ValueError):
    """The restore request is not allowed; the message is a reason code."""


def _logs_folder_id(drive, root_id: str) -> str:
    from oncofiles.curated.contract import parse_contract
    from oncofiles.curated.runner import nfc, read_readme, walk

    tree = walk(drive, root_id)
    readme = next((i for i in tree.root_files if nfc(i.name) == "README.md"), None)
    if readme is None:
        raise RuntimeError("not a curated folder (no README.md)")
    contract = parse_contract(read_readme(drive, readme))
    logs = tree.folders.get(contract.logs)
    if logs is None:
        raise RuntimeError("the contract's logs folder is missing")
    return logs.id


def is_reocr_backup_of(name: str, filename: str) -> bool:
    """Is ``name`` a re-OCR backup of this document's sidecar
    (``_reocr-backup-<date>[-<time>]-<filename>.md``)?"""
    from oncofiles.curated.runner import nfc

    exact = re.compile(rf"_reocr-backup-\d{{8}}(?:-\d{{6}})?-{re.escape(nfc(filename))}\.md")
    return bool(exact.fullmatch(nfc(name or "")))


def is_reocr_candidate_of(name: str, filename: str) -> bool:
    """Is ``name`` a kept re-OCR candidate of this document
    (``_reocr-candidate-<date>-<time>-<filename>.md``)?"""
    from oncofiles.curated.runner import nfc

    exact = re.compile(
        rf"{re.escape(CANDIDATE_PREFIX)}\d{{8}}-\d{{6}}-{re.escape(nfc(filename))}\.md"
    )
    return bool(exact.fullmatch(nfc(name or "")))


def restore_counts(current: str, restored: str) -> dict:
    """What a restore would change: counts only, never a token (#806).
    ``old_*`` = the current sidecar, ``new_*`` = the backup's text;
    ``missing_*`` = tokens of the current text the backup does not have."""
    cur_nums, cur_dates = _tokens(current)
    new_nums, new_dates = _tokens(restored)
    return {
        "old_chars": _chars(current), "new_chars": _chars(restored),
        "old_numbers": len(cur_nums), "new_numbers": len(new_nums),
        "old_dates": len(cur_dates), "new_dates": len(new_dates),
        "missing_numbers": len(cur_nums - new_nums),
        "missing_dates": len(cur_dates - new_dates),
        "regained_numbers": len(new_nums - cur_nums),
        "regained_dates": len(new_dates - cur_dates),
    }  # fmt: skip


def with_front_keys(text: str, updates: dict[str, str]) -> str:
    """A sidecar text with these top-level front-matter keys set (replaced in
    place or appended). A text without front matter is returned unchanged."""
    m = _FRONT.match(text or "")
    if not m or not updates:
        return text
    out, seen = [], set()
    for line in m.group(1).splitlines():
        key = line.split(":", 1)[0].strip() if ":" in line and not line.startswith(" ") else None
        if key in updates:
            out.append(f"{key}: {updates[key]}")
            seen.add(key)
        else:
            out.append(line)
    out += [f"{k}: {v}" for k, v in updates.items() if k not in seen]
    return "---\n" + "\n".join(out) + "\n---\n" + text[m.end() :]


def restore_sidecar(
    drive, root_id: str, doc: dict, backup_id: str, *, dry_run: bool = True, now: datetime,
    logs_id: str | None = None, candidate_front: dict[str, str] | None = None,
) -> dict:  # fmt: skip
    """Put a re-OCR backup back as the document's sidecar (#806), or promote
    a kept re-OCR candidate to it. Blocking.

    ``doc``: document_id, filename, sidecar_id. ``backup_id`` must be a file
    in the contract's logs folder named ``_reocr-backup-*-<filename>.md`` or
    ``_reocr-candidate-*-<filename>.md`` (then its header block is removed and
    the rest is the new sidecar text; a file without that header is refused,
    ``candidate_malformed``); anything else raises ``RestoreRefusedError``.
    ``backup_kind`` in the result says which. A dry run only reports counts.
    A real run (caller holds ``contract_writes()``) first copies the CURRENT
    sidecar to logs (``_restore-backup-<ts>-<filename>.md``; ``create_text``
    refuses an existing name), then updates the sidecar in place with the
    backup's text (read-back verified by ``drive_ops``). Nothing is deleted.

    ``logs_id``: the logs folder when the caller already resolved it.
    ``candidate_front`` (#831, ``promote_candidates`` only): front-matter keys
    set on a promoted CANDIDATE's sidecar text; a backup is restored verbatim
    except the #1052 ``fact_review`` line, which is merged in from the CURRENT
    sidecar (``fact_review_journal.carry``) so a person's reviews survive."""
    logs_id = logs_id or _logs_folder_id(drive, root_id)
    backup = next((i for i in drive.list_children(logs_id) if i.id == backup_id), None)
    if backup is None:
        raise RestoreRefusedError("backup_not_in_logs")
    if is_reocr_backup_of(backup.name, doc["filename"]):
        kind = "reocr_backup"
    elif is_reocr_candidate_of(backup.name, doc["filename"]):
        kind = CANDIDATE_KIND
    else:
        raise RestoreRefusedError("backup_not_of_this_document")
    try:
        current = read_sidecar_text(drive, doc["sidecar_id"])
        restored = read_sidecar_text(drive, backup_id, listed_size=backup.size)
    except UnicodeDecodeError as exc:
        raise RestoreRefusedError("not_utf8") from exc
    except DownloadTooLargeError as exc:
        raise RestoreRefusedError("file_too_large") from exc
    if kind == CANDIDATE_KIND:
        restored = candidate_sidecar_text(restored)
        if restored is None:
            raise RestoreRefusedError("candidate_malformed")
        if candidate_front:
            restored = with_front_keys(restored, candidate_front)
    # #1052: the CURRENT sidecar's fact review journal is merged into the restored
    # text (a backup or candidate predates later reviews); everything else verbatim
    restored = fact_review_journal.carry(current, restored)
    out = {"document_id": doc["document_id"], "dry_run": dry_run, "backup_kind": kind,
           **restore_counts(current, restored)}  # fmt: skip
    if current == restored:
        out["result"] = "unchanged"
        return out
    if dry_run:
        out["result"] = "previewed"
        return out
    name = f"_restore-backup-{now:%Y%m%d-%H%M%S}-{doc['filename']}.md"
    out["restore_backup_id"] = drive.create_text(logs_id, name, current)  # before any change
    drive.update_text(doc["sidecar_id"], restored)
    out["result"] = "restored"
    return out


# ── promote kept candidates of Tesseract-era sidecars (#831) ────────────


def evaluate_candidate(
    old_text: str, new_text: str, vocab, *, ink: list | None = None,
    text_layer: list | None = None, trusted_codes: Collection | None = None,
) -> dict:  # fmt: skip
    """The rewrite guards for a kept candidate (``new_text``: the sidecar text
    inside it) against the current sidecar, without any model call. Codes and
    counts only. ``ink`` / ``text_layer``: what the candidate's header
    recorded (``candidate_page_ink``); a candidate without it cannot show a
    near-empty page to be blank (``near_empty_unknown_ink``)."""
    from oncofiles.curated.indexer import parse_sidecar

    profile = guard_profile(old_text)
    lost = lost_values(old_text, new_text, vocab)  # internal: carries values (#805)
    loss = token_loss(old_text, new_text)
    empty = near_empty_pages(parse_sidecar(new_text)[1])
    codes = lost_codes(lost)
    lost_trusted, trusted_reason = trusted_loss(profile, codes, trusted_codes)
    blocking, untrusted, share = profile_reasons(
        profile, review_reasons(lost, loss, empty), new_text,
        empty_pages=empty, ink=ink, text_layer=text_layer, trusted_reason=trusted_reason,
    )  # fmt: skip
    return {
        "lost_trusted_codes": lost_trusted,
        "blank_pages": near_empty_by_ink(empty, ink, text_layer)[0] if profile else [],
        "profile": profile, "decision": "review" if blocking else "rewrite",
        "review_reasons": blocking, "baseline_untrusted": untrusted,
        "uncertain_share": share, "lost_codes": codes,
        "missing_numbers": loss["missing_numbers"], "missing_dates": loss["missing_dates"],
        "old_chars": loss["old_chars"], "new_chars": loss["new_chars"],
        "word_overlap": loss["word_overlap"], "near_empty_pages": empty,
        "lost_date_shapes": loss["lost_date_shapes"],
        "lost_dates_plausible": loss["lost_dates_plausible"],
        "lost_dates_implausible": loss["lost_dates_implausible"],
    }  # fmt: skip


def promote_candidates(
    drive, root_id: str, docs: list[dict], vocab, *, dry_run: bool = True, now: datetime,
    explicit: bool = False, limit: int = PROMOTE_MAX_DOCS, stop=lambda: False,
) -> dict:  # fmt: skip
    """Promote the NEWEST kept re-OCR candidate of each Tesseract-era sidecar
    that passes the ``tesseract_baseline`` guards (#831). Blocking; the model
    is never called and the source file is never read.

    ``docs``: document_id, filename, sidecar_id, trusted_codes (as in
    ``run_reocr``; missing = unknown, fails closed). With ``explicit`` every
    listed document gets an entry (``refused`` with a reason code when it has
    no candidate or its sidecar is not Tesseract-era); otherwise documents
    without a candidate or with another engine are only counted and at most
    ``limit`` are evaluated (``remaining``: further documents with a
    candidate). A passing candidate goes through ``restore_sidecar`` (caller
    holds ``contract_writes()``): the current sidecar is copied to logs first,
    the update is read-back verified. The candidate file stays in logs;
    nothing is deleted. Codes, counts and ids only in the result."""
    from oncofiles.curated.runner import nfc

    logs_id = _logs_folder_id(drive, root_id)
    children = drive.list_children(logs_id)
    out: dict = {"dry_run": dry_run, "profile": TESSERACT_PROFILE, "documents": [],
                 "without_candidate": 0, "not_tesseract": 0, "remaining": 0}  # fmt: skip
    for d in docs:
        cands = sorted(
            (i for i in children if is_reocr_candidate_of(i.name, d["filename"])),
            key=lambda i: nfc(i.name),  # same prefix and filename: by timestamp
        )
        entry: dict = {"document_id": d["document_id"], "candidates": len(cands)}
        if not cands:
            if explicit:
                out["documents"].append({**entry, "result": "refused", "error": "no_candidate"})
            else:
                out["without_candidate"] += 1
            continue
        if not explicit and len(out["documents"]) >= limit:
            out["remaining"] += 1
            continue
        if stop():
            out["documents"].append({**entry, "result": "skipped", "error": "stopping"})
            continue
        entry["candidate"] = cands[-1].id
        try:
            try:
                old = read_sidecar_text(drive, d["sidecar_id"])
                if not is_tesseract_engine(sidecar_engine(old)):
                    if explicit:
                        raise RestoreRefusedError("not_tesseract_sidecar")
                    out["not_tesseract"] += 1
                    continue
                if guard_profile(old) is None:
                    raise RestoreRefusedError("tesseract_profile_disabled")
                raw = read_sidecar_text(drive, cands[-1].id, listed_size=cands[-1].size)
                new = candidate_sidecar_text(raw)
            except UnicodeDecodeError as exc:
                raise RestoreRefusedError("not_utf8") from exc
            except DownloadTooLargeError as exc:
                raise RestoreRefusedError("file_too_large") from exc
            if new is None:
                raise RestoreRefusedError("candidate_malformed")
            ink, layer = candidate_page_ink(raw)
            entry.update(evaluate_candidate(old, new, vocab, ink=ink, text_layer=layer,
                                            trusted_codes=d.get("trusted_codes")))  # fmt: skip
            logger.info(
                "re-OCR candidate check doc=%s decision=%s reasons=%s profile=%s "
                "baseline_untrusted=%s uncertain_share=%s dry_run=%s",
                d["document_id"], entry["decision"], ",".join(entry["review_reasons"]) or "-",
                entry["profile"], ",".join(entry["baseline_untrusted"]) or "-",
                entry["uncertain_share"], dry_run,
            )  # fmt: skip
            if entry["review_reasons"]:
                entry["result"] = "review"  # the candidate stays a candidate
            elif dry_run:
                entry["result"] = "previewed"
            else:
                done = restore_sidecar(
                    drive, root_id, d, cands[-1].id, dry_run=False, now=now, logs_id=logs_id,
                    candidate_front={"replaced_engine": short_engine(sidecar_engine(old))},
                )  # fmt: skip
                entry["restore_backup_id"] = done.get("restore_backup_id")
                entry["result"] = "promoted" if done["result"] == "restored" else done["result"]
        except RestoreRefusedError as exc:
            entry.update(result="refused", error=str(exc))
        except Exception as exc:
            logger.exception("promotion of a candidate of doc %s failed", d.get("document_id"))
            entry.update(result="failed", error=type(exc).__name__)
        out["documents"].append(entry)
    return out

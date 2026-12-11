"""Rehabilitation / exercise videos as a curated DocumentType (phase one).

A caregiver drops phone videos of physiotherapy or rehabilitation exercises
(iPhone ``.MOV``, also ``.mp4`` / ``.m4v``, tens to hundreds of MB) into a
curated inbox.

* **Type** (deterministic, no model): the extension (``VIDEO_EXTS``) AND the
  container's magic bytes (``sniff``: an ISO-BMFF / QuickTime ``ftyp`` box, or
  for ``.mov`` a leading ``moov`` / ``mdat`` / ``wide`` / ``free`` box). Filed
  as the DocumentType ``Video`` only when README §2 has that folder; existing
  READMEs are never edited by code, so without it the file waits in the inbox
  (``NO_FOLDER_NOTE``, code ``video_no_folder``).
* **Never in memory:** the runner streams the Drive download into an anonymous
  temp file under ``<DATA_DIR>/tmp-ingest`` (``temp_file``, the Apple Health
  pattern: unlinked at creation, gone when closed), capped at
  ``CURATED_VIDEO_MAX_BYTES`` (default one GiB; over it: ``video_too_large``,
  nothing downloaded). The 50 MB OCR cap does not apply here.
* **Date ONLY from the recording itself or the file name:** the QuickTime key
  ``com.apple.quicktime.creationdate`` (it carries the device's own time zone:
  its calendar day is taken as printed), else the ``mvhd`` creation time (UTC,
  converted to a Europe/Bratislava day). Zero, before 2000 or in the future:
  no value. A ``YYYYMMDD`` / ``YYYY-MM-DD`` in the file name also counts; a
  name and metadata that disagree, several name dates or none at all: the file
  waits (``video_no_date``). Never the Drive file time. The sidecar records
  ``doc_date_source: recording_metadata | file_name``. The metadata is read by
  a small pure-Python box reader (``read_container``) that seeks over the box
  index and reads only ``moov`` (which may sit at the end of the file).
* **Content:** duration, resolution and ``CURATED_VIDEO_FRAMES`` keyframes
  (default six, evenly spaced, skipping the first and last second), each
  described by the LOCAL vision model (caller ``video_frames``, task ``ocr``):
  body position, movement, equipment; never who the person is, never a
  diagnosis. A frame that cannot be decoded is said so in the sidecar, never
  a review reason. Frames sent to the model count against the per-patient
  daily page budget (one frame = one page).
* **Facts:** none. A video never feeds the lab / clinical extractors
  (``llm_input.video_exclusion``, reason ``video_recording``) nor the rule
  parsers of the curated index.
* **Audio:** phase two (a local speech-to-text endpoint, never cloud).
  ``transcribe_audio`` is the seam and answers ``asr_unavailable`` today.
* **Names:** ``naming.build_filename`` with DocumentType ``Video``;
  Institution / Doctor / HospitalName ``Unknown`` (nothing in a video is
  printed text, so no model guess and no vocabulary addition); the Subject
  comes from words of the original file name, else ``Exercises``.

Logs carry codes and counts only, never a file name or a patient id.
"""

from __future__ import annotations

import logging
import os
import re
import struct
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from oncofiles.curated import transcript
from oncofiles.curated.classify import Classification
from oncofiles.curated.contract import Contract
from oncofiles.curated.naming import UNKNOWN, NameFields, subject_token

logger = logging.getLogger(__name__)

DOC_TYPE = "Video"
CATEGORY = "video"  # models.DocumentCategory.VIDEO
FOLDER = "video — videá cvičení"
EXCLUSION_REASON = "video_recording"  # llm_input.video_exclusion
VIDEO_EXTS = frozenset({"mov", "mp4", "m4v"})
CALLER = "video_frames"  # llm.CALLERS, task ``ocr``
DEFAULT_SUBJECT = "Exercises"

DEFAULT_MAX_BYTES = 1 << 30  # one GiB
DEFAULT_FRAMES = 6
MAX_FRAMES = 24
EDGE_SKIP_S = 1.0  # the first and last second are often the phone being set down
FRAME_MAX_SIDE = 1024  # px, longest side of a frame sent to the model
ANSWER_BUDGET = 1200  # max_tokens of one frame description (thinking off)
DESCRIPTION_MAX_CHARS = 1500
MOOV_MAX_BYTES = 64 << 20  # a moov box larger than this is not read
MAX_TOP_BOXES = 256
MIN_YEAR = 2000  # a recording date before this is a camera without a clock
_EPOCH_1904 = datetime(1904, 1, 1, tzinfo=UTC)
TMP_DIR_NAME = "tmp-ingest"  # the same directory as the Apple Health import
# Bounds on decoding a file nobody vetted (security review of #1332). The
# decode runs in-process, so the wall-clock budget is checked cooperatively:
# before every seek and after every decoded frame (a single FFmpeg call is
# bounded by the frame cap and the pixel limit, not by the clock).
MAX_DECODE_FRAMES_PER_SEEK = 300  # frames decoded after one seek before giving up
# Pixel limit (infra review of #1334): the container has two GiB of memory
# and the decode runs in the main process, so 4K is the default; an 8K HEVC
# stream's reference frames alone can exhaust it. ``CURATED_VIDEO_MAX_PIXELS``
# (runtime env) may lower it, or raise it at most to ``HARD_MAX_PIXELS``.
MAX_PIXELS = 3840 * 2160  # 4K UHD (either orientation): the default limit
HARD_MAX_PIXELS = 7680 * 4320  # 8K: the env can never allow more
# Decoder threads (infra review): slice threading with a fixed count matching
# the container's CPU limit. Frame threading multiplies the frame buffers, and
# FFmpeg's automatic count reads the host's cores, not the container quota.
DECODE_THREAD_TYPE = "SLICE"
DECODE_THREADS = 2
DEFAULT_DECODE_BUDGET_S = 120.0  # CURATED_VIDEO_DECODE_BUDGET_S
OPEN_OPTIONS = {"probesize": str(4 << 20), "analyzeduration": str(5_000_000)}  # bytes, us
SKIP_DIMENSIONS = "video_dimensions"  # frames not decoded: the picture is too large
SKIP_BUDGET = "decode_budget"  # the wall-clock budget ran out
SKIP_NO_STREAM = "no_video_stream"
SKIP_NOT_OPENED = "not_opened"

# Review sentences (codes in ``review_codes``; the dashboard explains each).
NO_FOLDER_NOTE = (
    "video, but README §2 has no Video folder: add the row "
    f"`{FOLDER}` | `{DOC_TYPE}`, then rename or re-upload the file"
)
NO_DATE_NOTE = (
    "video without a recording date: put the date in the file name (YYYYMMDD)"
)  # fmt: skip
SEVERAL_NAME_DATES_NOTE = "video without a clear date: the file name holds several dates"
DATES_DISAGREE_NOTE = (
    "video without a clear date: the file name and the recording metadata give different dates"
)
UNREADABLE_NOTE = "video file is not a readable MP4 / QuickTime container"


def too_large_note(limit: int) -> str:
    return f"video larger than {limit >> 20} MB: not read (CURATED_VIDEO_MAX_BYTES)"


# Extraction failures an older run wrote into an inbox sidecar of a video
# before video support existed: such a file is read again by the video path
# (``runner._awaiting_review``). Only failures about size or type, never a
# person's decision.
_REQUEUE_RE = re.compile(
    r"^(extraction failed: (file larger than \d+ MB|unsupported file type\b)|no text to classify)"
)

SYSTEM_PROMPT = (
    "You describe one still frame from a phone video of a physiotherapy or "
    "rehabilitation exercise, for the patient's own records.\n"
    "In two to four short plain sentences, describe only what is visible: the body "
    "position (lying, sitting, standing, kneeling, on all fours), which body parts are "
    "moving or held and in which direction, the exercise movement, and any equipment "
    "(mat, ball, band, weights, chair, step, wall bars).\n"
    "Never identify, name or describe a person's face, age or identity. Never diagnose, "
    "never judge whether the exercise is done well and never give medical advice.\n"
    "If no person or exercise is visible, say in one sentence what the frame shows."
)


def max_bytes() -> int:
    """``CURATED_VIDEO_MAX_BYTES`` (runtime env), default one GiB; an unusable
    value falls back to the default."""
    raw = os.environ.get("CURATED_VIDEO_MAX_BYTES", "").strip()
    try:
        value = int(raw) if raw else DEFAULT_MAX_BYTES
    except ValueError:
        return DEFAULT_MAX_BYTES
    return value if value > 0 else DEFAULT_MAX_BYTES


def frame_count() -> int:
    """``CURATED_VIDEO_FRAMES`` (runtime env), default six, at most ``MAX_FRAMES``;
    zero = describe no frames (metadata only)."""
    raw = os.environ.get("CURATED_VIDEO_FRAMES", "").strip()
    try:
        value = int(raw) if raw else DEFAULT_FRAMES
    except ValueError:
        return DEFAULT_FRAMES
    return max(0, min(value, MAX_FRAMES))


def decode_budget_s() -> float:
    """``CURATED_VIDEO_DECODE_BUDGET_S`` (runtime env), default 120 seconds per
    video for decoding and describing its frames; unusable → the default."""
    raw = os.environ.get("CURATED_VIDEO_DECODE_BUDGET_S", "").strip()
    try:
        value = float(raw) if raw else DEFAULT_DECODE_BUDGET_S
    except ValueError:
        return DEFAULT_DECODE_BUDGET_S
    return value if value > 0 else DEFAULT_DECODE_BUDGET_S


def max_pixels() -> int:
    """``CURATED_VIDEO_MAX_PIXELS`` (runtime env), default ``MAX_PIXELS`` (4K),
    never above ``HARD_MAX_PIXELS``; an unusable value falls back to the
    default."""
    raw = os.environ.get("CURATED_VIDEO_MAX_PIXELS", "").strip()
    try:
        value = int(raw) if raw else MAX_PIXELS
    except ValueError:
        return MAX_PIXELS
    return min(value, HARD_MAX_PIXELS) if value > 0 else MAX_PIXELS


def decoder_options() -> dict[str, str]:
    """FFmpeg options set on the codec context: the decoder's own pixel limit
    (it refuses a larger picture whatever the container declared)."""
    return {"max_pixels": str(max_pixels())}


def demuxer_for(info) -> str:
    """The FFmpeg demuxer forced for this file (no format probing): ``mov`` for
    QuickTime (brand ``qt`` or an old file without ``ftyp``), else ``mp4``."""
    brand = (getattr(info, "brand", "") or "").strip().lower()
    return "mov" if brand in ("qt", "") else "mp4"


def too_many_pixels(width, height) -> bool:
    """True = refused (``video_dimensions``). Fails closed: a zero, missing or
    unreadable width or height is refused as well as a picture above
    ``max_pixels()``."""
    try:
        w, h = int(width), int(height)
    except (TypeError, ValueError):
        return True  # unreadable dimensions: unsure, never decoded
    return w <= 0 or h <= 0 or w * h > max_pixels()


def _ext(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in (name or "") else ""


def is_video_name(name: str) -> bool:
    """A file name with a video extension (the first half of the detection;
    ``sniff`` on the bytes is the second)."""
    return _ext(name) in VIDEO_EXTS


def requeue_reason(reason: str) -> bool:
    """An extraction failure about size or type that a pre-video run wrote."""
    return bool(_REQUEUE_RE.match((reason or "").strip()))


# ── temp file ────────────────────────────────────────────────────────────


def temp_file():
    """An anonymous temp file under ``<DATA_DIR>/tmp-ingest`` (0700): unlinked
    at creation, so nothing is visible on disk, nothing reaches a backup and
    nothing needs a delete call; gone when closed. On the data volume, never
    the container's memory-backed /tmp."""
    import tempfile
    from pathlib import Path

    from oncofiles import config

    path = Path(config.DATA_DIR) / TMP_DIR_NAME
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return tempfile.TemporaryFile(dir=path)


# ── container: a small ISO-BMFF / QuickTime box reader ───────────────────

_LEADING_MOV_BOXES = {b"moov", b"mdat", b"wide", b"free", b"skip"}
_CONTAINERS = {b"trak", b"mdia", b"udta", b"minf"}


def sniff(head: bytes, name: str = "") -> bool:
    """The magic bytes of an MP4 / QuickTime file: the first box is ``ftyp``
    (any brand: ``qt  ``, ``isom``, ``mp42``, ``M4V ``…), or, for ``.mov``
    only, an old QuickTime file starting with ``moov`` / ``mdat`` / ``wide`` /
    ``free`` / ``skip``."""
    if len(head) < 8:
        return False
    kind = head[4:8]
    if kind == b"ftyp":
        return len(head) >= 12
    return _ext(name) == "mov" and kind in _LEADING_MOV_BOXES


@dataclass
class ContainerInfo:
    brand: str = ""
    duration_s: float | None = None
    width: int | None = None
    height: int | None = None
    rotation: int = 0  # clockwise degrees to display upright (tkhd matrix)
    qt_creationdate: str | None = None  # com.apple.quicktime.creationdate as stored
    mvhd_created: datetime | None = None  # UTC, None when zero

    @property
    def display_size(self) -> tuple[int, int] | None:
        if not self.width or not self.height:
            return None
        if self.rotation in (90, 270):
            return self.height, self.width
        return self.width, self.height


def _boxes(buf: bytes, start: int = 0, end: int | None = None):
    """(type, payload start, payload end) of the boxes in ``buf[start:end]``."""
    end = len(buf) if end is None else end
    pos = start
    while pos + 8 <= end:
        size, kind = struct.unpack(">I4s", buf[pos : pos + 8])
        head = 8
        if size == 1:
            if pos + 16 > end:
                return
            size = struct.unpack(">Q", buf[pos + 8 : pos + 16])[0]
            head = 16
        elif size == 0:
            size = end - pos
        if size < head or pos + size > end:
            return  # a broken box: stop, never read past it
        yield kind, pos + head, pos + size
        pos += size


def _top_level_moov(fh) -> tuple[bytes | None, str]:
    """(moov payload or None, ftyp brand). Seeks over the top-level boxes;
    reads only ``ftyp`` and ``moov``."""
    fh.seek(0, os.SEEK_END)
    total = fh.tell()
    pos, brand = 0, ""
    for _ in range(MAX_TOP_BOXES):
        if pos + 8 > total:
            break
        fh.seek(pos)
        header = fh.read(16)
        if len(header) < 8:
            break
        size, kind = struct.unpack(">I4s", header[:8])
        head = 8
        if size == 1:
            if len(header) < 16:
                break
            size, head = struct.unpack(">Q", header[8:16])[0], 16
        elif size == 0:
            size = total - pos
        if size < head or pos + size > total:
            break
        if kind == b"ftyp":
            fh.seek(pos + head)
            brand = fh.read(4).decode("latin-1", errors="replace").strip()
        elif kind == b"moov":
            if size - head > MOOV_MAX_BYTES:
                return None, brand
            fh.seek(pos + head)
            return fh.read(size - head), brand
        pos += size
    return None, brand


def _mvhd(buf: bytes, s: int, e: int, info: ContainerInfo) -> None:
    if e - s < 4:
        return
    version = buf[s]
    try:
        if version == 1:
            created, _mod, scale, duration = struct.unpack(">QQIQ", buf[s + 4 : s + 32])
        else:
            created, _mod, scale, duration = struct.unpack(">IIII", buf[s + 4 : s + 20])
    except struct.error:
        return
    if created:
        try:
            info.mvhd_created = _EPOCH_1904 + timedelta(seconds=created)
        except OverflowError:
            info.mvhd_created = None
    if scale:
        info.duration_s = round(duration / scale, 3)


def _rotation(a: int, b: int, c: int, d: int) -> int:
    """Clockwise display rotation from the 16.16 tkhd matrix (multiples of 90°)."""
    one = 1 << 16
    table = {(one, 0, 0, one): 0, (0, one, -one, 0): 90, (-one, 0, 0, -one): 180,
             (0, -one, one, 0): 270}  # fmt: skip
    return table.get((a, b, c, d), 0)


def _trak(buf: bytes, s: int, e: int, info: ContainerInfo) -> None:
    handler, tkhd = None, None
    stack = [(s, e)]
    while stack:
        a, b = stack.pop()
        for kind, ps, pe in _boxes(buf, a, b):
            if kind == b"tkhd":
                tkhd = (ps, pe)
            elif kind == b"hdlr" and pe - ps >= 12 and buf[ps + 4 : ps + 8] != b"dhlr":
                # QuickTime also has a DATA handler (component type ``dhlr``,
                # subtype ``alis`` / ``url ``) inside ``minf``: it says where the
                # media lives, not what it is, and must not replace the media
                # handler (``mhlr`` / ``vide``) of ``mdia`` (iPhone MOV files).
                handler = handler or buf[ps + 8 : ps + 12]
            elif kind in _CONTAINERS:
                stack.append((ps, pe))
    if handler != b"vide" or tkhd is None or info.width:
        return
    ps, pe = tkhd
    version = buf[ps]
    matrix_at = ps + (52 if version == 1 else 40)
    if matrix_at + 36 + 8 > pe:
        return
    a, b, _u, c, d = struct.unpack(">iiiii", buf[matrix_at : matrix_at + 20])
    w, h = struct.unpack(">II", buf[matrix_at + 36 : matrix_at + 44])
    info.width, info.height = w >> 16, h >> 16
    info.rotation = _rotation(a, b, c, d)


def _meta(buf: bytes, s: int, e: int, info: ContainerInfo) -> None:
    """QuickTime ``meta`` (``keys`` + ``ilst``): the creation date key.
    ISO ``meta`` is a full box (four bytes of version / flags first)."""
    if e - s >= 12 and buf[s + 4 : s + 8] != b"hdlr":
        s += 4
    keys: list[bytes] = []
    ilst = None
    for kind, ps, pe in _boxes(buf, s, e):
        if kind == b"keys" and pe - ps >= 8:
            count = struct.unpack(">I", buf[ps + 4 : ps + 8])[0]
            pos = ps + 8
            for _ in range(min(count, 1024)):
                if pos + 8 > pe:
                    break
                size = struct.unpack(">I", buf[pos : pos + 4])[0]
                if size < 8 or pos + size > pe:
                    break
                keys.append(buf[pos + 8 : pos + size])
                pos += size
        elif kind == b"ilst":
            ilst = (ps, pe)
    if ilst is None:
        return
    for kind, ps, pe in _boxes(buf, *ilst):
        index = struct.unpack(">I", kind)[0]
        if not 1 <= index <= len(keys) or keys[index - 1] != b"com.apple.quicktime.creationdate":
            continue
        for sub, ds, de in _boxes(buf, ps, pe):
            if sub == b"data" and de - ds > 8:
                value = buf[ds + 8 : de].decode("utf-8", errors="replace").strip()
                info.qt_creationdate = value[:64] or None
                return


def parse_moov(moov: bytes, brand: str = "") -> ContainerInfo:
    info = ContainerInfo(brand=brand)
    for kind, ps, pe in _boxes(moov):
        if kind == b"mvhd":
            _mvhd(moov, ps, pe, info)
        elif kind == b"trak":
            _trak(moov, ps, pe, info)
        elif kind == b"meta":
            _meta(moov, ps, pe, info)
        elif kind == b"udta":
            for sub, ss, se in _boxes(moov, ps, pe):
                if sub == b"meta" and not info.qt_creationdate:
                    _meta(moov, ss, se, info)
    return info


def read_container(fh, name: str = "") -> ContainerInfo | None:
    """The container metadata of an open video file, or None when the bytes
    are not an MP4 / QuickTime file (``sniff``) or hold no ``moov``."""
    fh.seek(0)
    if not sniff(fh.read(16), name):
        return None
    moov, brand = _top_level_moov(fh)
    fh.seek(0)
    if moov is None:
        return None
    return parse_moov(moov, brand)


# ── date ─────────────────────────────────────────────────────────────────

_QT_DATE_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?(Z|[+-]\d{2}:?\d{2})$"
)


def _plausible(day: date, today: date) -> bool:
    return day.year >= MIN_YEAR and day <= today


def qt_day(value: str | None, today: date) -> str | None:
    """The calendar day of a QuickTime creation date as the device wrote it
    (its own offset), or None when unreadable, before 2000 or in the future."""
    m = _QT_DATE_RE.match((value or "").strip())
    if not m:
        return None
    try:
        day = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        datetime(day.year, day.month, day.day, int(m.group(4)), int(m.group(5)))
    except ValueError:
        return None
    return day.isoformat() if _plausible(day, today) else None


def _local_zone():
    from oncofiles.chat import clock  # Europe/Bratislava unless CHAT_TIMEZONE says otherwise

    return clock.zone()


def mvhd_day(created: datetime | None, today: date) -> str | None:
    """The Europe/Bratislava day of the ``mvhd`` creation time (UTC), or None."""
    if created is None:
        return None
    day = created.astimezone(_local_zone()).date()
    return day.isoformat() if _plausible(day, today) else None


def metadata_day(info: ContainerInfo, today: date) -> str | None:
    """The QuickTime creation date (has a time zone: preferred), else ``mvhd``."""
    return qt_day(info.qt_creationdate, today) or mvhd_day(info.mvhd_created, today)


# ── assess / classify ────────────────────────────────────────────────────

SOURCE_METADATA = "recording_metadata"
SOURCE_FILE_NAME = "file_name"


@dataclass(frozen=True)
class Assessment:
    """What the deterministic rules decided before any frame is described."""

    doc_type: str  # ``Video``, or ``Other`` when README §2 has no such folder
    doc_date: str | None
    date_source: str | None  # SOURCE_METADATA | SOURCE_FILE_NAME
    reasons: tuple[str, ...]  # non-empty: the file waits in the inbox


def assess(contract: Contract, name: str, info: ContainerInfo, *, today: date) -> Assessment:
    reasons: list[str] = []
    has_folder = DOC_TYPE in contract.doc_types
    if not has_folder:
        reasons.append(NO_FOLDER_NOTE)
    names = transcript.filename_dates(name)
    meta = metadata_day(info, today)
    iso, source = None, None
    if len(names) > 1:
        reasons.append(SEVERAL_NAME_DATES_NOTE)
    elif names and meta and next(iter(names)) != meta:
        reasons.append(DATES_DISAGREE_NOTE)
    elif meta:
        iso, source = meta, SOURCE_METADATA
    elif names:
        iso, source = next(iter(names)), SOURCE_FILE_NAME
    else:
        reasons.append(NO_DATE_NOTE)
    if iso is not None and (bad := transcript.date_problem(iso, contract, today)):
        reasons.append(bad)
        iso, source = None, None
    return Assessment(DOC_TYPE if has_folder else "Other", iso, source, tuple(reasons))


def review(reasons, doc_type: str = "Other") -> Classification:
    """A video the rules keep in the inbox (no frame was described)."""
    return Classification(
        fields=None, doc_type=doc_type, raw={}, review_needed=True, reasons=list(reasons)
    )


_CAMERA_PREFIX_RE = re.compile(r"^(img|vid|mov|pxl|dsc|dji|gopr|video|trim)$", re.I)
_DIGITS_RE = re.compile(r"\d+")


def subject_of(name: str) -> str:
    """Words of the original file name (dates, camera prefixes such as ``IMG``
    and digit runs dropped), else ``Exercises``."""
    stem = name.rsplit(".", 1)[0] if "." in (name or "") else (name or "")
    for rx in (transcript._NAME_COMPACT_RE, transcript._NAME_DASHED_RE):
        stem = rx.sub(" ", stem)
    words = [
        w
        for w in re.split(r"[\s_\-.()]+", _DIGITS_RE.sub(" ", stem))
        if len(w) >= 2 and not _CAMERA_PREFIX_RE.match(w)
    ]
    return subject_token(" ".join(words)) or DEFAULT_SUBJECT


def classify(contract: Contract, name: str, *, doc_date: str) -> Classification:
    """The classification of a dated video in a README with the folder: no
    model, every field but the date and the Subject is ``Unknown``."""
    fields = NameFields(
        date=doc_date.replace("-", ""),
        patient=contract.patient_token,
        institution=UNKNOWN,
        doc_type=DOC_TYPE,
        doctor=UNKNOWN,
        hospital=UNKNOWN,
        subject=subject_of(name),
    )
    return Classification(fields=fields, doc_type=DOC_TYPE, raw={}, review_needed=False)


# ── frames ───────────────────────────────────────────────────────────────


def frame_times(duration_s: float | None, k: int) -> list[float]:
    """``k`` evenly spaced times (seconds), skipping the first and last second
    when the video is long enough; one frame at zero when the duration is
    unknown."""
    if k <= 0:
        return []
    if not duration_s or duration_s <= 0:
        return [0.0]
    lo, hi = 0.0, duration_s
    if duration_s > 3 * EDGE_SKIP_S:
        lo, hi = EDGE_SKIP_S, duration_s - EDGE_SKIP_S
    span = hi - lo
    return [round(lo + span * (i + 0.5) / k, 3) for i in range(k)]


def stamp(seconds: float) -> str:
    whole = int(seconds)
    return f"{whole // 60:02d}:{whole % 60:02d}"


@dataclass
class Frame:
    at_s: float
    description: str | None = None
    error: str | None = None  # a code: decode_failed | answer_failed


def _png_from_frame(frame, rotation: int) -> bytes:
    """One decoded frame as a PNG, longest side at most ``FRAME_MAX_SIDE``,
    turned upright by the container's display rotation."""
    import pymupdf

    from oncofiles.curated import orientation

    w, h = frame.width, frame.height
    scale = min(1.0, FRAME_MAX_SIDE / max(w, h, 1))
    w2, h2 = max(2, int(w * scale) // 2 * 2), max(2, int(h * scale) // 2 * 2)
    rgb = frame.reformat(width=w2, height=h2, format="rgb24")
    plane = rgb.planes[0]
    stride, raw = plane.line_size, bytes(plane)
    row = w2 * 3
    samples = raw if stride == row else b"".join(
        raw[y * stride : y * stride + row] for y in range(h2)
    )  # fmt: skip
    png = pymupdf.Pixmap(pymupdf.csRGB, w2, h2, samples, False).tobytes("png")
    return orientation.rotate_png(png, rotation)


def decode_frames(
    fh,
    times: list[float],
    rotation: int = 0,
    *,
    demuxer: str = "mov",
    deadline: float | None = None,
    clock=None,
) -> tuple[list[tuple[float, bytes | None]], str | None]:
    """((time, PNG or None) per requested time, skip code or None).

    Never raises. Bounded for a hostile file: the demuxer is forced (no
    probing), a stream above ``MAX_PIXELS`` is refused before any decode
    (``video_dimensions``), at most ``MAX_DECODE_FRAMES_PER_SEEK`` frames are
    decoded after each seek, a frame without a timestamp stops that seek, and
    ``deadline`` (a ``clock()`` value) is checked before every seek and after
    every decoded frame (``decode_budget``)."""
    import time

    clock = clock or time.monotonic
    out: list[tuple[float, bytes | None]] = [(t, None) for t in times]
    if not times:
        return out, None
    try:
        import av
    except ImportError:
        logger.warning("video: PyAV not installed, frames skipped")
        return out, SKIP_NOT_OPENED

    def late() -> bool:
        return deadline is not None and clock() >= deadline

    fh.seek(0)
    try:
        container = av.open(fh, mode="r", format=demuxer, options=dict(OPEN_OPTIONS))
    except Exception as exc:
        logger.info("video: container not opened (%s)", type(exc).__name__)
        return out, SKIP_NOT_OPENED
    skipped = None
    try:
        streams = container.streams.video
        if not streams:
            return out, SKIP_NO_STREAM
        stream = streams[0]
        ctx = stream.codec_context
        if too_many_pixels(getattr(ctx, "width", None), getattr(ctx, "height", None)):
            logger.info("video: stream dimensions refused, frames skipped")
            return out, SKIP_DIMENSIONS
        # FFmpeg enforces the limit itself too (the decoder refuses a larger
        # picture whatever the container declared); set before the first decode,
        # together with the bounded thread pool
        ctx.options = {**dict(getattr(ctx, "options", None) or {}), **decoder_options()}
        ctx.thread_type = DECODE_THREAD_TYPE
        ctx.thread_count = DECODE_THREADS
        base = stream.time_base
        for i, t in enumerate(times):
            if late():
                skipped = SKIP_BUDGET
                break
            try:
                container.seek(int(t / base) if base else 0, stream=stream, backward=True)
                picked = None
                for n, frame in enumerate(container.decode(stream), start=1):
                    if frame.time is None:
                        break  # no timestamp: never decode on blindly
                    picked = frame
                    if frame.time >= t - 1e-3 or n >= MAX_DECODE_FRAMES_PER_SEEK:
                        break
                    if late():
                        skipped = SKIP_BUDGET
                        break
                if picked is not None and too_many_pixels(picked.width, picked.height):
                    skipped = SKIP_DIMENSIONS
                    break
                if picked is not None and skipped is None:
                    out[i] = (t, _png_from_frame(picked, rotation))
                if skipped:
                    break
            except Exception as exc:
                logger.info("video: frame %d not decoded (%s)", i + 1, type(exc).__name__)
    finally:
        container.close()
    if skipped:
        logger.info("video: frames stopped (%s)", skipped)
    return out, skipped


def _clean(text: str) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text[:DESCRIPTION_MAX_CHARS]


@dataclass
class FrameReading:
    """What ``describe_frames`` returns: one ``Frame`` per requested time, and
    the code of a bound that stopped the reading (None = read as asked)."""

    frames: list[Frame] = field(default_factory=list)
    skipped: str | None = None


def describe_frames(fh, info: ContainerInfo, k: int, *, clock=None) -> FrameReading:
    """Decode ``k`` keyframes and have the local model describe each.

    A frame that cannot be decoded is ``decode_failed``; a bad model answer
    for one frame is ``answer_failed`` (the rest go on). A picture larger than
    ``MAX_PIXELS`` (from the container, then the stream) is never decoded
    (``video_dimensions``, no frames). ``CURATED_VIDEO_DECODE_BUDGET_S`` bounds
    the whole reading (decode and model calls): frames left when it runs out
    are ``decode_budget``. The local model being down raises
    ``llm.LocalLLMError`` (the runner aborts, as for OCR)."""
    import time

    from oncofiles.curated import llm, ocr_mode

    clock = clock or time.monotonic
    deadline = clock() + decode_budget_s()
    times = frame_times(info.duration_s, k)
    if not times:
        return FrameReading()
    if too_many_pixels(info.width, info.height):
        logger.info("video: container dimensions refused, frames skipped")
        return FrameReading(skipped=SKIP_DIMENSIONS)
    decoded, skipped = decode_frames(
        fh, times, info.rotation, demuxer=demuxer_for(info), deadline=deadline, clock=clock
    )
    if skipped == SKIP_DIMENSIONS:
        return FrameReading(skipped=SKIP_DIMENSIONS)
    frames: list[Frame] = []
    for i, (t, png) in enumerate(decoded, start=1):
        if png is None:
            frames.append(
                Frame(t, error=SKIP_BUDGET if skipped == SKIP_BUDGET else "decode_failed")
            )
            continue
        if clock() >= deadline:
            skipped = SKIP_BUDGET
            frames.append(Frame(t, error=SKIP_BUDGET))
            continue
        content = [
            {"type": "text", "text": f"Frame {i} of {len(times)}, at {stamp(t)} of the video."},
            llm.image_part(png),
        ]
        try:
            answer = llm.chat(
                SYSTEM_PROMPT,
                content,
                max_tokens=ANSWER_BUDGET,
                caller="video_frames",  # = CALLER
                **ocr_mode.ingest_mode(),
            )
        except llm.LocalLLMError as exc:
            if exc.failure != llm.ANSWER:
                raise
            frames.append(Frame(t, error="answer_failed"))
            continue
        text = _clean(answer)
        frames.append(Frame(t, description=text) if text else Frame(t, error="answer_failed"))
    return FrameReading(frames, skipped)


def transcribe_audio(fh) -> tuple[str | None, str]:
    """Phase two seam: the audio track as text through a LOCAL speech-to-text
    endpoint (never a cloud service). No such endpoint exists yet."""
    return None, "asr_unavailable"


# ── the reading the sidecar is rendered from ─────────────────────────────


@dataclass
class VideoExtraction:
    """Duck-types ``extract.Extraction`` for ``runner.render_sidecar``."""

    info: ContainerInfo | None = None
    frames: list[Frame] = field(default_factory=list)
    engine: str = "-"
    date_source: str | None = None
    doc_date: str | None = None
    error: str | None = None
    method: str = "video"
    handwritten: bool = False
    asr: str = "asr_unavailable"
    frames_skipped: str | None = None  # a decode bound's code (FrameReading.skipped)

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def pages(self) -> int:
        """Frames the local model was asked about (the page budget's unit)."""
        return sum(1 for f in self.frames if f.description or f.error == "answer_failed")

    @property
    def text(self) -> str:
        return render_body(self)

    def front_matter(self) -> dict:
        info = self.info or ContainerInfo()
        size = info.display_size
        keys = {
            "kind": "video",
            "frames": len(self.frames),
            "duration_s": info.duration_s,
            "resolution": f"{size[0]}x{size[1]}" if size else None,
            "doc_date_source": self.date_source,
            "audio_transcript": self.asr,
        }
        if self.frames_skipped:
            keys["frames_skipped"] = self.frames_skipped
        failed = [i for i, f in enumerate(self.frames, start=1) if f.error]
        if failed:
            keys["frames_not_described"] = failed
        return keys

    def review_notes(self) -> list[str]:
        return []  # a frame that cannot be read is never a review reason


def render_body(ex: VideoExtraction) -> str:
    info = ex.info or ContainerInfo()
    size = info.display_size
    lines = ["## Video summary", ""]
    lines.append(
        f"- Duration: {info.duration_s:.1f} s" if info.duration_s else "- Duration: unknown"
    )
    lines.append(f"- Resolution: {size[0]} x {size[1]}" if size else "- Resolution: unknown")
    if ex.doc_date:
        how = "recording metadata" if ex.date_source == SOURCE_METADATA else "file name"
        lines.append(f"- Recorded: {ex.doc_date} (from the {how})")
    else:
        lines.append("- Recorded: no usable date")
    described = sum(1 for f in ex.frames if f.description)
    lines.append(f"- Frames described by the local model: {described} of {len(ex.frames)}")
    lines.append("- Audio: not transcribed (no local speech-to-text yet)")
    if ex.error:
        lines.append(f"- Not read: {ex.error}")
    if ex.frames_skipped == SKIP_DIMENSIONS:
        lines.append("- Frames: not decoded, the picture is larger than the decoding limit")
    elif ex.frames_skipped == SKIP_BUDGET:
        lines.append("- Frames: the time budget for reading this video ran out")
    if ex.frames:
        lines += ["", "## Frames", ""]
        for f in ex.frames:
            lines.append(f"### {stamp(f.at_s)}")
            lines.append("")
            if f.description:
                lines.append(f.description)
            elif f.error == "decode_failed":
                lines.append("(this frame could not be decoded)")
            elif f.error == SKIP_BUDGET:
                lines.append("(not read: the time budget ran out)")
            else:
                lines.append("(the local model gave no usable description)")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"

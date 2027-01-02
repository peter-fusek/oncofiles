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
* **Audio (#1353 phase 5, off by default):** ``transcribe_audio`` reads the
  video's own audio with a LOCAL speech-to-text model (``curated/asr.py``:
  ``LOCAL_LLM_MODEL_ASR``, validated against the LiteLLM model list, never a
  cloud service). Off = ``audio_transcript: asr_unavailable`` and nothing is
  decoded or sent (the sidecar as before). On: the first decodable audio
  stream (AAC before an undecodable multichannel track) is resampled in
  memory to 16 kHz mono 16-bit (``decode_audio``), at most
  ``CURATED_VIDEO_AUDIO_MAX_S`` seconds (longer: only the first part,
  ``audio_truncated``) within ``CURATED_VIDEO_AUDIO_BUDGET_S``; no audio
  stream = ``no_audio``; a clip whose loudest window stays below
  ``CURATED_VIDEO_AUDIO_SILENCE_DBFS`` = ``no_speech_audio`` with no request.
  The segments become an ``## Audio transcript`` section of ``[mm:ss]`` lines;
  every spoken word is unverified (a video never feeds an extractor). A
  failed request is ``failed:<code>`` and never stops the filing.
* **Recording time:** ``recorded_at`` (ISO 8601 with its offset) from the
  QuickTime creation date (the device's own wall clock), else the ``mvhd``
  creation time in UTC, with ``recorded_at_source``; only when known.
* **Names:** ``naming.build_filename`` with DocumentType ``Video``;
  Institution / Doctor / HospitalName ``Unknown`` (nothing in a video is
  printed text, so no model guess and no vocabulary addition); the Subject
  comes from words of the original file name, else ``Exercises``.

Logs carry codes and counts only, never a file name or a patient id.
"""

from __future__ import annotations

import contextlib
import logging
import math
import os
import re
import struct
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone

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
# decode runs in a child process (``video_child``) that is killed a little
# after the budget; inside it the clock is also checked before every seek and
# after every decoded frame.
MAX_DECODE_FRAMES_PER_SEEK = 300  # frames decoded after one seek before giving up
# Pixel limit (infra review of #1334): the container has two GiB of memory
# and the decode shares it, so 4K is the default; an 8K HEVC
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
# The only formats ever decoded: what phones record. FFmpeg gets the same list
# (``codec_whitelist``), so opening a file never probes another decoder.
VIDEO_CODECS = frozenset({"h264", "hevc"})
AUDIO_CODECS = frozenset(
    {"aac", "pcm_s16le", "pcm_s16be", "pcm_s24le", "pcm_s24be", "pcm_s32le", "pcm_s32be",
     "pcm_f32le", "pcm_f32be"}
)  # fmt: skip
OPEN_OPTIONS = {
    "probesize": str(4 << 20),  # bytes
    "analyzeduration": str(5_000_000),  # us
    "codec_whitelist": ",".join(sorted(VIDEO_CODECS | AUDIO_CODECS)),
}
SKIP_CODEC = "video_codec"  # frames not decoded: not a format of VIDEO_CODECS
SKIP_DIMENSIONS = "video_dimensions"  # frames not decoded: the picture is too large
SKIP_BUDGET = "decode_budget"  # the wall-clock budget ran out
SKIP_NO_STREAM = "no_video_stream"
SKIP_NOT_OPENED = "not_opened"

# Audio (#1353 phase 5). ``audio_transcript`` states (front matter):
ASR_UNAVAILABLE = "asr_unavailable"  # speech-to-text off: nothing decoded or sent
AUDIO_DONE = "done"
NO_AUDIO = "no_audio"  # the container has no audio stream
NO_SPEECH = "no_speech_audio"  # near-silence (no request), or the model heard nothing
AUDIO_FAILED = "failed"  # "failed:<code>"
AUDIO_CALLER = "video_audio"  # llm.CALLERS, task ``asr`` (curated/asr.py)
AUDIO_RATE = 16_000  # Hz, mono, 16-bit: what speech-to-text models expect
DEFAULT_AUDIO_MAX_S = 600.0  # CURATED_VIDEO_AUDIO_MAX_S: about 19 MB of WAV
HARD_AUDIO_MAX_S = 2000.0  # 64 MB of 16 kHz 16-bit mono (the endpoint's limit), less a margin
DEFAULT_AUDIO_BUDGET_S = 60.0  # CURATED_VIDEO_AUDIO_BUDGET_S, decoding only
DEFAULT_SILENCE_DBFS = -50.0  # CURATED_VIDEO_AUDIO_SILENCE_DBFS
AUDIO_WINDOW_S = 0.5  # the loudness window of the silence check
MAX_AUDIO_CHANNELS = 16  # a stream declaring more is never decoded
AUDIO_TRUNC_LENGTH = "max_duration"
AUDIO_TRUNC_BUDGET = "decode_budget"
AUDIO_NOT_DECODED = "audio_not_decoded"
SILENCE_FLOOR_DBFS = -120.0

# Review sentences (codes in ``review_codes``; the dashboard explains each).
NO_FOLDER_NOTE = (
    "video, but README §2 has no Video folder: add the row "
    f"`{FOLDER}` | `{DOC_TYPE}`; the next run then files it"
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


def _env_float(name: str, default: float, *, positive: bool = True) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        return default
    if not math.isfinite(value) or (positive and value <= 0):
        return default
    return value


def audio_max_s() -> float:
    """``CURATED_VIDEO_AUDIO_MAX_S`` (runtime env), default ten minutes: only
    the first part of a longer audio track is transcribed (flagged). Never
    above ``HARD_AUDIO_MAX_S`` (the endpoint takes at most 64 MB of WAV)."""
    return min(_env_float("CURATED_VIDEO_AUDIO_MAX_S", DEFAULT_AUDIO_MAX_S), HARD_AUDIO_MAX_S)


def audio_budget_s() -> float:
    """``CURATED_VIDEO_AUDIO_BUDGET_S`` (runtime env), default one minute of
    wall clock for decoding one video's audio (the request has its own timeout)."""
    return _env_float("CURATED_VIDEO_AUDIO_BUDGET_S", DEFAULT_AUDIO_BUDGET_S)


def silence_dbfs() -> float:
    """``CURATED_VIDEO_AUDIO_SILENCE_DBFS`` (runtime env), default -50: a clip
    whose loudest half-second stays below it is sent nowhere."""
    value = _env_float("CURATED_VIDEO_AUDIO_SILENCE_DBFS", DEFAULT_SILENCE_DBFS, positive=False)
    return min(value, 0.0)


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
    from oncofiles.disk_space import ensure_free

    ensure_free(path)  # security review 2026-12-15: never fill the DB's volume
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
    if pe - ps < 1:  # empty tkhd (#1618): unreadable dimensions, fail closed
        return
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


RECORDED_QT = "quicktime_creationdate"  # the device's own wall clock and offset
RECORDED_MVHD = "mvhd_utc"  # the container's creation time, UTC


def qt_timestamp(value: str | None, today: date) -> str | None:
    """A QuickTime creation date as ISO 8601 with its own offset
    (``2031-12-02T09:15:30+01:00``; ``Z`` = ``+00:00``), or None when
    unreadable or its day fails ``qt_day``."""
    m = _QT_DATE_RE.match((value or "").strip())
    if not m or qt_day(value, today) is None:
        return None
    raw = m.group(7)
    if raw == "Z":
        offset = timedelta(0)
    else:
        sign = -1 if raw[0] == "-" else 1
        digits = raw[1:].replace(":", "")
        hours, minutes = int(digits[:2]), int(digits[2:])
        if hours > 23 or minutes > 59:
            return None
        offset = sign * timedelta(hours=hours, minutes=minutes)
    try:
        stamp_at = datetime(
            int(m.group(1)), int(m.group(2)), int(m.group(3)),
            int(m.group(4)), int(m.group(5)), int(m.group(6) or 0),
            tzinfo=timezone(offset),
        )  # fmt: skip
    except ValueError:
        return None
    return stamp_at.isoformat()


def recorded_at(info: ContainerInfo | None, today: date) -> tuple[str, str] | None:
    """``(ISO 8601 timestamp with offset, source)`` of the recording's start on
    a wall clock, to align a video with a visit transcript; the same
    preference as ``metadata_day``: the QuickTime creation date (the device's
    own time and offset), else the ``mvhd`` time in UTC. None when unknown."""
    if info is None:
        return None
    if stamp_at := qt_timestamp(info.qt_creationdate, today):
        return stamp_at, RECORDED_QT
    if info.mvhd_created is not None and mvhd_day(info.mvhd_created, today) is not None:
        return info.mvhd_created.astimezone(UTC).replace(microsecond=0).isoformat(), RECORDED_MVHD
    return None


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
    # #1589: the description call was cut at its answer budget
    # (``finish_reason=length``); a flag only, noted in the sidecar front matter
    truncated: bool = False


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
    """``decode_frames_inprocess`` in its own process (``video_child``); in
    this one only with ``PDF_RENDER_ISOLATION=off`` (tests, rollback)."""
    import time

    from oncofiles.curated import video_child

    if not times or not video_child.enabled():
        return decode_frames_inprocess(
            fh, times, rotation, demuxer=demuxer, deadline=deadline, clock=clock
        )
    left = decode_budget_s() if deadline is None else deadline - (clock or time.monotonic)()
    if left <= 0:
        return [(t, None) for t in times], SKIP_BUDGET
    return video_child.frames(fh, times, rotation, demuxer=demuxer, budget_s=left)


def decode_frames_inprocess(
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
    probing), a stream of another codec than ``VIDEO_CODECS`` (``video_codec``)
    or above ``MAX_PIXELS`` (``video_dimensions``) is refused before any
    decode, at most ``MAX_DECODE_FRAMES_PER_SEEK`` frames are decoded after
    each seek, a frame without a timestamp stops that seek, and ``deadline``
    (a ``clock()`` value) is checked before every seek and after every decoded
    frame (``decode_budget``)."""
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
        if (getattr(ctx, "name", None) or "").lower() not in VIDEO_CODECS:
            logger.info("video: codec refused, frames skipped")
            return out, SKIP_CODEC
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
    ``llm.LocalLLMError`` (the runner aborts, as for OCR).
    #1589: a description cut at ``finish_reason=length`` is flagged
    (``Frame.truncated``, sidecar key ``frames_truncated``); with
    ``LOCAL_LLM_OCR_TRUNCATION_GUARD`` on it is not kept (``answer_failed``,
    noted in the sidecar like any bad answer, never a review)."""
    import time

    from oncofiles.curated import call_budget, llm, ocr_mode

    guard = call_budget.truncation_guard_on()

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
    if skipped in (SKIP_DIMENSIONS, SKIP_CODEC):
        return FrameReading(skipped=skipped)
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
        call: dict = {}
        try:
            answer = llm.chat(
                SYSTEM_PROMPT,
                content,
                max_tokens=ANSWER_BUDGET,
                caller="video_frames",  # = CALLER
                info=call,
                **ocr_mode.ingest_mode(),
            )
        except llm.LocalLLMError as exc:
            if exc.failure != llm.ANSWER:
                raise
            # #1589: an empty answer whose budget went to reasoning is cut too
            cut = call.get("finish_reason") == "length"
            frames.append(Frame(t, error="answer_failed", truncated=cut))
            continue
        finally:
            cut = call.get("finish_reason") == "length"  # #1589
            call.clear()  # the raw answer channels never outlive the call
        text = _clean(answer)
        if text and not (cut and guard):
            frames.append(Frame(t, description=text, truncated=cut))
        else:
            frames.append(Frame(t, error="answer_failed", truncated=cut))
    return FrameReading(frames, skipped)


# ── audio (#1353 phase 5) ────────────────────────────────────────────────


@dataclass
class AudioClip:
    """Decoded audio: 16 kHz mono signed 16-bit little-endian PCM."""

    pcm: bytes = b""
    truncated: str | None = None  # AUDIO_TRUNC_LENGTH | AUDIO_TRUNC_BUDGET

    @property
    def seconds(self) -> float:
        return round(len(self.pcm) / 2 / AUDIO_RATE, 3)


def _audio_candidates(container) -> list:
    """Audio streams worth trying, AAC first, then in file order. An iPhone
    MOV holds AAC next to a multichannel APAC track FFmpeg may not decode; a
    stream of a codec outside ``AUDIO_CODECS`` or with more than
    ``MAX_AUDIO_CHANNELS`` is skipped."""
    out = []
    for stream in container.streams.audio:
        try:
            ctx = stream.codec_context
            name = (getattr(ctx, "name", None) or "").lower()
            channels = int(getattr(ctx, "channels", 0) or 0)
        except Exception:
            continue
        if name not in AUDIO_CODECS or channels > MAX_AUDIO_CHANNELS:
            continue
        out.append((0 if name == "aac" else 1, len(out), stream))
    return [s for _rank, _i, s in sorted(out, key=lambda x: (x[0], x[1]))]


def _decode_stream(container, stream, av, max_samples: int, late) -> AudioClip | None:
    """One stream resampled to 16 kHz mono s16, at most ``max_samples``
    samples; None when not a single frame decodes."""
    resampler = av.AudioResampler(format="s16", layout="mono", rate=AUDIO_RATE)
    buf = bytearray()
    truncated = None
    decoded = False

    def take(frames) -> None:
        nonlocal decoded
        for out in frames:
            decoded = True
            buf.extend(bytes(out.planes[0])[: out.samples * 2])

    for packet in container.demux(stream):
        if late():
            truncated = AUDIO_TRUNC_BUDGET
            break
        if len(buf) >= max_samples * 2 and getattr(packet, "size", 0):
            truncated = AUDIO_TRUNC_LENGTH  # more audio follows: only the first part
            break
        try:
            frames = packet.decode()
        except Exception as exc:
            if not decoded:
                logger.info("video: audio stream not decoded (%s)", type(exc).__name__)
                return None
            continue
        for frame in frames:
            take(resampler.resample(frame))
    else:
        with contextlib.suppress(Exception):
            take(resampler.resample(None))  # flush what the resampler holds
    if not decoded:
        return None
    return AudioClip(bytes(buf[: max_samples * 2]), truncated)


def decode_audio(
    fh, *, demuxer: str = "mov", max_s: float | None = None, deadline: float | None = None,
    clock=None,
) -> tuple[AudioClip | None, str | None]:  # fmt: skip
    """``decode_audio_inprocess`` in its own process (``video_child``); in
    this one only with ``PDF_RENDER_ISOLATION=off`` (tests, rollback)."""
    import time

    from oncofiles.curated import video_child

    if not video_child.enabled():
        return decode_audio_inprocess(
            fh, demuxer=demuxer, max_s=max_s, deadline=deadline, clock=clock
        )
    left = audio_budget_s() if deadline is None else deadline - (clock or time.monotonic)()
    if left <= 0:
        return None, AUDIO_NOT_DECODED
    return video_child.audio(
        fh, demuxer=demuxer, max_s=max_s if max_s is not None else audio_max_s(), budget_s=left
    )


def decode_audio_inprocess(
    fh, *, demuxer: str = "mov", max_s: float | None = None, deadline: float | None = None,
    clock=None,
) -> tuple[AudioClip | None, str | None]:  # fmt: skip
    """(clip, code): the first decodable audio stream, at most ``max_s``
    seconds, as 16 kHz mono 16-bit PCM in memory. Codes: ``no_audio`` (no
    audio stream), ``audio_not_decoded`` (not opened, or no stream decodes).
    Never raises. Bounded like ``decode_frames``: the demuxer is forced, the
    probe is bounded, ``deadline`` (a ``clock()`` value) is checked per packet."""
    import time

    clock = clock or time.monotonic
    max_samples = int((max_s if max_s is not None else audio_max_s()) * AUDIO_RATE)
    try:
        import av
    except ImportError:
        logger.warning("video: PyAV not installed, audio skipped")
        return None, AUDIO_NOT_DECODED
    fh.seek(0)
    try:
        container = av.open(fh, mode="r", format=demuxer, options=dict(OPEN_OPTIONS))
    except Exception as exc:
        logger.info("video: container not opened for audio (%s)", type(exc).__name__)
        return None, AUDIO_NOT_DECODED
    try:
        if not container.streams.audio:
            return None, NO_AUDIO
        for stream in _audio_candidates(container):
            clip = _decode_stream(
                container, stream, av, max_samples,
                lambda: deadline is not None and clock() >= deadline,
            )  # fmt: skip
            if clip is not None:
                return clip, None
            container.seek(0)  # the next candidate starts from the beginning
        return None, AUDIO_NOT_DECODED
    except Exception as exc:
        logger.info("video: audio not decoded (%s)", type(exc).__name__)
        return None, AUDIO_NOT_DECODED
    finally:
        container.close()


def loudest_dbfs(pcm: bytes, window_s: float = AUDIO_WINDOW_S) -> float:
    """The RMS level (dBFS) of the loudest window of 16-bit mono PCM; computed
    locally, nothing is sent. ``SILENCE_FLOOR_DBFS`` for no samples."""
    import array
    import operator
    import sys

    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) // 2 * 2])
    if sys.byteorder != "little":
        samples.byteswap()
    step = max(1, int(window_s * AUDIO_RATE))
    loudest = 0.0
    for i in range(0, len(samples), step):
        window = samples[i : i + step]
        if window:
            loudest = max(loudest, sum(map(operator.mul, window, window)) / len(window))
    if loudest <= 0:
        return SILENCE_FLOOR_DBFS
    return max(SILENCE_FLOOR_DBFS, 10 * math.log10(loudest / (32768.0 * 32768.0)))


def wav_bytes(pcm: bytes) -> bytes:
    """16 kHz mono 16-bit PCM as a WAV file in memory."""
    import io
    import wave

    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(AUDIO_RATE)
        w.writeframes(pcm)
    return out.getvalue()


@dataclass
class AudioReading:
    """What ``transcribe_audio`` returns: the ``audio_transcript`` state and,
    when the model was asked, its engine, segments and language."""

    state: str = ASR_UNAVAILABLE
    segments: list = field(default_factory=list)  # asr.Segment
    engine: str | None = None  # local:<alias>, set whenever a request was sent
    language: str | None = None
    truncated: str | None = None
    seconds: float | None = None  # audio sent (or measured)

    @property
    def failed_code(self) -> str | None:
        prefix = AUDIO_FAILED + ":"
        return self.state[len(prefix) :] if self.state.startswith(prefix) else None


def transcribe_audio(fh, info: ContainerInfo | None = None, *, clock=None) -> AudioReading:
    """The video's own audio through the LOCAL speech-to-text model (never a
    cloud service). Never raises.

    Off (``asr.alias()`` is None: ``LOCAL_LLM_MODEL_ASR`` unset, or not
    confirmed by the LiteLLM model list): ``asr_unavailable``, nothing is
    decoded or sent. Else the audio is decoded in memory (``decode_audio``);
    no audio stream = ``no_audio``; a clip whose loudest window stays below
    ``silence_dbfs()`` = ``no_speech_audio`` and no request; a request that
    fails = ``failed:<code>``; an answer without words = ``no_speech_audio``."""
    import time

    from oncofiles.curated import asr

    model = asr.alias()
    if model is None:
        return AudioReading()
    clock = clock or time.monotonic
    try:
        clip, code = decode_audio(
            fh, demuxer=demuxer_for(info) if info is not None else "mov",
            deadline=clock() + audio_budget_s(), clock=clock,
        )  # fmt: skip
        if clip is None:
            return AudioReading(state=NO_AUDIO if code == NO_AUDIO else f"failed:{code}")
        if not clip.pcm:
            return AudioReading(state=NO_AUDIO)
        if loudest_dbfs(clip.pcm) < silence_dbfs():
            logger.info("video: audio near-silent, not sent (%.0f s)", clip.seconds)
            return AudioReading(state=NO_SPEECH, truncated=clip.truncated, seconds=clip.seconds)
        engine = f"local:{model}"
        try:
            result = asr.transcribe(wav_bytes(clip.pcm), audio_s=clip.seconds)
        except asr.ASRError as exc:
            sent = exc.code not in (asr.UNAVAILABLE, "host_refused", "lane_busy")
            return AudioReading(state=f"failed:{exc.code}", engine=engine if sent else None,
                                truncated=clip.truncated, seconds=clip.seconds)  # fmt: skip
        state = AUDIO_DONE if result.segments else NO_SPEECH
        logger.info("video: audio transcribed, segments=%d seconds=%.0f",
                    len(result.segments), clip.seconds)  # fmt: skip
        return AudioReading(state=state, segments=result.segments, engine=engine,
                            language=result.language, truncated=clip.truncated,
                            seconds=clip.seconds)  # fmt: skip
    except Exception as exc:  # the audio is optional: never stop a filing
        logger.warning("video: audio reading failed (%s)", type(exc).__name__)
        return AudioReading(state="failed:error")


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
    asr: str = ASR_UNAVAILABLE  # the audio_transcript state (AudioReading.state)
    frames_skipped: str | None = None  # a decode bound's code (FrameReading.skipped)
    audio: AudioReading | None = None  # #1353: what transcribe_audio returned
    recorded: tuple[str, str] | None = None  # (recorded_at, recorded_at_source)

    def set_audio(self, reading: AudioReading) -> None:
        self.audio, self.asr = reading, reading.state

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
            # #1353: only when known (sidecars without it are unchanged)
            **recorded_keys(self.recorded),
            "audio_transcript": self.asr,
            **audio_keys(self.audio),
        }
        if self.frames_skipped:
            keys["frames_skipped"] = self.frames_skipped
        failed = [i for i, f in enumerate(self.frames, start=1) if f.error]
        if failed:
            keys["frames_not_described"] = failed
        cut = [i for i, f in enumerate(self.frames, start=1) if f.truncated]
        if cut:  # #1589, only then: every other sidecar stays byte-identical
            keys["frames_truncated"] = cut
        return keys

    def review_notes(self) -> list[str]:
        return []  # a frame that cannot be read is never a review reason


AUDIO_LINE_PREFIX = "- Audio: "
AUDIO_HEADING = "## Audio transcript"
AUDIO_NOTE = (
    "Spoken words as heard by the local speech-to-text model: unverified, they may hold errors."
)


def recorded_keys(recorded: tuple[str, str] | None) -> dict:
    """Front-matter keys of the recording time, only when known."""
    if not recorded:
        return {}
    return {"recorded_at": recorded[0], "recorded_at_source": recorded[1]}


def audio_keys(reading: AudioReading | None) -> dict:
    """Front-matter keys next to ``audio_transcript``: none while speech-to-text
    is off (the sidecar as before #1353); the engine whenever a request was
    sent, the reported language, the number of segments and a truncation."""
    if reading is None:
        return {}
    keys: dict = {}
    if reading.engine:
        keys["audio_engine"] = reading.engine
    if reading.state == AUDIO_DONE:
        keys["audio_segments"] = len(reading.segments)
        if reading.language:
            keys["audio_language"] = reading.language
    if reading.truncated:
        keys["audio_truncated"] = reading.truncated
        if reading.seconds is not None:
            keys["audio_transcribed_s"] = reading.seconds
    return keys


def audio_line(reading: AudioReading | None) -> str:
    """The "Audio: …" line of the video summary."""
    state = reading.state if reading is not None else ASR_UNAVAILABLE
    if state == ASR_UNAVAILABLE:
        return AUDIO_LINE_PREFIX + "not transcribed (no local speech-to-text yet)"
    if state == NO_AUDIO:
        return AUDIO_LINE_PREFIX + "the video has no audio track"
    if state == NO_SPEECH:
        return AUDIO_LINE_PREFIX + "no speech heard"
    if state == AUDIO_DONE:
        line = (
            f"{AUDIO_LINE_PREFIX}transcribed by the local speech-to-text model "
            f"({len(reading.segments)} segments, unverified)"
        )
        if reading.truncated and reading.seconds is not None:
            line += f"; only the first {reading.seconds:.0f} s"
        return line
    return (
        f"{AUDIO_LINE_PREFIX}not transcribed (local speech-to-text failed: {reading.failed_code})"
    )


def audio_section(reading: AudioReading | None) -> str:
    """The ``## Audio transcript`` section (``[mm:ss] text`` per segment), or
    an empty string when nothing was transcribed."""
    if reading is None or reading.state != AUDIO_DONE or not reading.segments:
        return ""
    lines = [AUDIO_HEADING, "", AUDIO_NOTE, ""]
    lines += [f"[{stamp(seg.start)}] {seg.text}" for seg in reading.segments]
    if reading.truncated and reading.seconds is not None:
        lines += ["", f"(only the first {reading.seconds:.0f} s of the audio were transcribed)"]
    return "\n".join(lines) + "\n"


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
    lines.append(audio_line(ex.audio))
    if ex.error:
        lines.append(f"- Not read: {ex.error}")
    if ex.frames_skipped == SKIP_DIMENSIONS:
        lines.append("- Frames: not decoded, the picture is larger than the decoding limit")
    elif ex.frames_skipped == SKIP_CODEC:
        lines.append("- Frames: not decoded, the video is not H.264 or HEVC")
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
    body = "\n".join(lines).rstrip() + "\n"
    section = audio_section(ex.audio)
    return f"{body}\n{section}" if section else body

"""Rehabilitation / exercise videos as a curated DocumentType (curated/video.py).

Synthetic data only: every container is built box by box in this file (or
encoded by PyAV from flat colour frames), with invented dates (2031+). No
binary fixture is copied from anywhere.
"""

from __future__ import annotations

import ast
import asyncio
import io
import json
import struct
import sys
import textwrap
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from oncofiles import doc_thumbnails, vocab
from oncofiles.curated import indexer, llm, llm_input, review_codes, video
from oncofiles.curated.contract import parse_contract
from oncofiles.curated.drive_ops import DownloadTooLargeError, download_to
from oncofiles.curated.naming import iso_of
from oncofiles.curated.runner import RunOptions, run_curated
from oncofiles.filename_parser import _TOKEN_TO_CATEGORY, CATEGORY_FILENAME_TOKENS
from oncofiles.gdrive_folders import (
    ALL_FOLDERS,
    _folders_for_patient_type,
    bilingual_name,
    en_key_from_folder_name,
)
from oncofiles.models import DocumentCategory
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_curated_runner import INBOX, FakeDrive, fake_extract

SRC = Path(__file__).parent.parent / "src" / "oncofiles"
README = (Path(__file__).parent / "fixtures" / "curated" / "README_oncology.md").read_text()
FOLDER = video.FOLDER
README_V = README.replace(
    "| `other — ostatné` |",
    f"| `{FOLDER}` | `Video` | Exercise videos |\n| `other — ostatné` |",
)
YEAR, MONTH, DAY = 2031, 12, 2
REC = date(YEAR, MONTH, DAY)
REC_ISO = REC.isoformat()
REC_COMPACT = REC_ISO.replace("-", "")
OTHER_ISO = date(YEAR, MONTH, DAY + 3).isoformat()
NOW = datetime(YEAR + 1, 1, 15, 6, 30, tzinfo=UTC)
TODAY = NOW.date()
QT_DATE = f"{REC_ISO}T09:15:30+0100"
FILED = f"{REC_COMPACT}-JanaNovakova-Unknown-Video-Unknown-Unknown-Exercises.mov"
ONE = 1 << 16
W_ONE = 1 << 30
ZERO = 0
QUARTER = 90
W, H = 64, 48  # a small synthetic frame


# ── synthetic containers, box by box ───────────────────────────────────


def box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def full(kind: bytes, payload: bytes, version: int = 0) -> bytes:
    return box(kind, bytes([version]) + bytes(3) + payload)


def secs_1904(when: datetime) -> int:
    return int((when - datetime(1904, 1, 1, tzinfo=UTC)).total_seconds())


def mvhd(created: int = 0, duration_s: float = 12.0, version: int = 0) -> bytes:
    scale = 600
    if version == 1:
        head = struct.pack(">QQIQ", created, created, scale, int(duration_s * scale))
    else:
        head = struct.pack(">IIII", created, created, scale, int(duration_s * scale))
    return full(b"mvhd", head + bytes(80), version)


def matrix(rotation: int) -> tuple[int, int, int, int]:
    """The 16.16 tkhd matrix (a, b, c, d) turning a frame by ``rotation``."""
    z = ZERO
    if rotation == QUARTER:
        return (z, ONE, -ONE, z)
    if rotation == 2 * QUARTER:
        return (-ONE, z, z, -ONE)
    if rotation == 3 * QUARTER:
        return (z, -ONE, ONE, z)
    return (ONE, z, z, ONE)


def trak(handler: bytes, width: int, height: int, rotation: int = 0) -> bytes:
    a, b, c, d = matrix(rotation)
    tkhd = (
        bytes(20)  # creation, modification, track id, reserved, duration
        + bytes(8)  # reserved
        + bytes(8)  # layer, alternate group, volume, reserved
        + struct.pack(">iiiiiiiii", a, b, ZERO, c, d, ZERO, ZERO, ZERO, W_ONE)
        + struct.pack(">II", width << 16, height << 16)
    )
    hdlr = full(b"hdlr", bytes(4) + handler + bytes(12) + b"\x00")
    return box(b"trak", full(b"tkhd", tkhd) + box(b"mdia", hdlr))


def qt_meta(creation: str) -> bytes:
    key = b"com.apple.quicktime.creationdate"
    keys = full(b"keys", struct.pack(">I", 1) + struct.pack(">I", 8 + len(key)) + b"mdta" + key)
    data = box(b"data", struct.pack(">II", 1, 0) + creation.encode())
    ilst = box(b"ilst", box(struct.pack(">I", 1), data))
    hdlr = full(b"hdlr", bytes(4) + b"mdta" + bytes(12) + b"\x00")
    return box(b"meta", hdlr + keys + ilst)


def container(
    *,
    qt_date: str | None = QT_DATE,
    created: int = 0,
    duration_s: float = 12.0,
    size=(1920, 1080),
    rotation: int = 0,
    brand: bytes = b"qt  ",
    moov_at_end: bool = True,
    mvhd_version: int = 0,
    audio_first: bool = True,
) -> bytes:
    traks = (trak(b"soun", 0, 0) if audio_first else b"") + trak(b"vide", *size, rotation)
    moov = box(b"moov", mvhd(created, duration_s, mvhd_version) + traks
               + (qt_meta(qt_date) if qt_date else b""))  # fmt: skip
    ftyp = box(b"ftyp", brand + bytes(4) + brand)
    mdat = box(b"mdat", b"\x00" * 64)  # no real media: nothing decodes
    return ftyp + (mdat + moov if moov_at_end else moov + mdat)


def info_of(data: bytes, name: str = "clip.mov"):
    return video.read_container(io.BytesIO(data), name)


def contract(text: str = README_V):
    return parse_contract(text)


# ── detection: extension + magic bytes ─────────────────────────────────


def test_extension_and_magic_both_decide():
    assert video.is_video_name("IMG_0001.MOV") and video.is_video_name("klip.mp4")
    assert video.is_video_name("x.m4v") and not video.is_video_name("x.pdf")
    assert not video.is_video_name("mov") and not video.is_video_name("x.avi")
    assert video.sniff(container()[:16], "a.mov")
    assert video.sniff(box(b"ftyp", b"isom" + bytes(8)), "a.mp4")
    old_head = box(b"moov", b"")[:8] + bytes(8)
    assert video.sniff(old_head, "old.mov")  # old QuickTime
    assert not video.sniff(old_head, "old.m" + "p4")  # never for an ISO file
    assert not video.sniff(b"%PDF-1.7\n" + bytes(8), "a.mov")
    assert not video.sniff(b"\x00\x00", "a.mov")
    assert info_of(b"%PDF-1.7 not a video" * 4) is None
    assert info_of(box(b"ftyp", b"qt  " + bytes(8)) + box(b"mdat", b"")) is None  # no moov


# ── the box reader ─────────────────────────────────────────────────────


@pytest.mark.parametrize("moov_at_end", [True, False])
def test_metadata_is_read_wherever_moov_stands(moov_at_end):
    info = info_of(container(moov_at_end=moov_at_end, duration_s=42.5))
    assert info.brand == "qt" and info.duration_s == 42.5
    assert (info.width, info.height, info.rotation) == (1920, 1080, 0)
    assert info.qt_creationdate == QT_DATE and info.mvhd_created is None


def test_portrait_rotation_and_display_size():
    info = info_of(container(size=(1920, 1080), rotation=90))
    assert info.rotation == 90 and info.display_size == (1080, 1920)


def test_mvhd_version_one_and_its_creation_time():
    when = datetime(YEAR, MONTH, DAY, 8, 0, tzinfo=UTC)
    info = info_of(container(qt_date=None, created=secs_1904(when), mvhd_version=1))
    assert info.mvhd_created == when and info.duration_s == 12.0


def test_only_the_moov_box_is_read(monkeypatch):
    big = container()
    reads: list[int] = []

    class Spy(io.BytesIO):
        def read(self, n=-1):
            reads.append(n)
            return super().read(n)

    assert video.read_container(Spy(big), "a.mov") is not None
    assert all(n != -1 for n in reads)  # never "read everything"
    monkeypatch.setattr(video, "MOOV_MAX_BYTES", 16)
    assert video.read_container(io.BytesIO(big), "a.mov") is None  # an oversized moov


def test_a_broken_box_never_reads_past_its_end():
    data = container()
    broken = data[:-10]  # the moov at the end is cut short
    assert info_of(broken) is None


# ── date: recording metadata or file name only ─────────────────────────


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (QT_DATE, REC_ISO),
        (f"{REC_ISO}T23:59:00-0500", REC_ISO),  # the device's own day, as written
        (f"{REC_ISO}T00:10:00Z", REC_ISO),
        (f"{REC_ISO}T09:15:30.250+01:00", REC_ISO),
        ("1999-12-31T10:00:00+0100", None),  # before 2000: a camera without a clock
        (f"{YEAR + 2}-01-01T10:00:00+0100", None),  # in the future
        (f"{YEAR}-02-30T10:00:00+0100", None),  # no such day
        ("yesterday", None),
        (None, None),
    ],
)
def test_quicktime_creation_date(value, expected):
    assert video.qt_day(value, TODAY) == expected


def test_mvhd_is_utc_converted_to_the_bratislava_day():
    late = datetime(YEAR, MONTH, DAY, tzinfo=UTC) - timedelta(minutes=30)  # the eve, UTC
    assert video.mvhd_day(late, TODAY) == REC_ISO
    assert video.mvhd_day(None, TODAY) is None
    assert video.mvhd_day(datetime(1904, 1, 1, tzinfo=UTC), TODAY) is None  # zero
    assert video.mvhd_day(datetime(YEAR + 2, MONTH, DAY, tzinfo=UTC), TODAY) is None


def test_quicktime_date_wins_over_mvhd():
    other = secs_1904(datetime(YEAR, MONTH, DAY + 5, 8, tzinfo=UTC))
    assert video.metadata_day(info_of(container(created=other)), TODAY) == REC_ISO
    no_qt = info_of(container(qt_date=None, created=other))
    assert video.metadata_day(no_qt, TODAY) == date(YEAR, MONTH, DAY + 5).isoformat()


def test_assess_dated_by_metadata_or_by_name():
    a = video.assess(contract(), "IMG_0001.MOV", info_of(container()), today=TODAY)
    assert (a.doc_type, a.doc_date, a.date_source, a.reasons) == (
        "Video",
        REC_ISO,
        video.SOURCE_METADATA,
        (),
    )
    b = video.assess(contract(), f"cvik {REC_COMPACT}.mov", info_of(container(qt_date=None)),
                     today=TODAY)  # fmt: skip
    assert (b.doc_date, b.date_source, b.reasons) == (REC_ISO, video.SOURCE_FILE_NAME, ())
    same = video.assess(contract(), f"{REC_ISO} cvik.mov", info_of(container()), today=TODAY)
    assert same.doc_date == REC_ISO and same.reasons == ()


@pytest.mark.parametrize(
    "name, data",
    [
        ("IMG_0002.MOV", container(qt_date=None)),  # nothing at all
        ("IMG_0002.MOV", container(qt_date="1990-01-01T10:00:00+0100")),  # implausible only
        (f"cvik {OTHER_ISO}.mov", container()),  # name and metadata disagree
        (f"{REC_COMPACT} {OTHER_ISO}.mov", container(qt_date=None)),  # two name dates
    ],
)
def test_no_clear_date_keeps_it_for_review(name, data):
    a = video.assess(contract(), name, info_of(data), today=TODAY)
    assert a.doc_date is None
    assert review_codes.codes_of(list(a.reasons)) == ["video_no_date"]


def test_the_date_passes_the_usual_checks():
    c = contract()
    [birth] = c.birth_dates
    iso = iso_of(birth)
    a = video.assess(c, f"{iso} cvik.mov", info_of(container(qt_date=None)), today=TODAY)
    assert a.doc_date is None and review_codes.codes_of(list(a.reasons)) == ["birth_date"]


def test_a_readme_without_the_video_folder_sends_it_to_review():
    a = video.assess(contract(README), "IMG_0001.MOV", info_of(container()), today=TODAY)
    assert a.doc_type == "Other"
    assert review_codes.codes_of(list(a.reasons)) == ["video_no_folder"]


def test_classify_is_by_rule_and_every_field_but_date_is_unknown():
    cls = video.classify(contract(), "IMG_1234.MOV", doc_date=REC_ISO)
    f = cls.fields
    assert not cls.review_needed and cls.doc_type == "Video" and cls.additions == []
    assert (f.date, f.patient, f.doc_type) == (REC_COMPACT, "JanaNovakova", "Video")
    assert (f.institution, f.doctor, f.hospital) == ("Unknown",) * 3
    assert f.subject == "Exercises"


@pytest.mark.parametrize(
    ("name", "subject"),
    [
        ("IMG_1234.MOV", "Exercises"),
        ("VID_20311202_101500.mp4", "Exercises"),
        (f"{REC_ISO} cvicenie koleno.mov", "CvicenieKoleno"),
        ("drep_na_stolicke 2.m4v", "DrepNaStolicke"),
    ],
)
def test_subject_from_the_file_name(name, subject):
    assert video.subject_of(name) == subject


# ── frames ─────────────────────────────────────────────────────────────


def test_frame_times_skip_the_edges():
    assert video.frame_times(12.0, 4) == [2.25, 4.75, 7.25, 9.75]
    assert all(1.0 <= t <= 11.0 for t in video.frame_times(12.0, 6))
    assert video.frame_times(2.0, 2) == [0.5, 1.5]  # too short to skip
    assert video.frame_times(None, 6) == [0.0] and video.frame_times(10.0, 0) == []


def test_env_settings(monkeypatch):
    assert video.max_bytes() == 1 << 30 and video.frame_count() == 6
    monkeypatch.setenv("CURATED_VIDEO_MAX_BYTES", "1000")
    monkeypatch.setenv("CURATED_VIDEO_FRAMES", "99")
    assert video.max_bytes() == 1000 and video.frame_count() == video.MAX_FRAMES
    monkeypatch.setenv("CURATED_VIDEO_MAX_BYTES", "lots")
    monkeypatch.setenv("CURATED_VIDEO_FRAMES", "-3")
    assert video.max_bytes() == 1 << 30 and video.frame_count() == 0


def test_a_container_without_media_decodes_no_frame():
    fh = io.BytesIO(container())
    frames, skipped = video.decode_frames(fh, [1.0, 2.0])
    assert [png for _, png in frames] == [None, None]
    # no real media: refused (fail closed on undeclared size) or nothing decodes
    assert skipped in (
        None, video.SKIP_NOT_OPENED, video.SKIP_NO_STREAM, video.SKIP_DIMENSIONS, video.SKIP_CODEC,
    )  # fmt: skip


def _encode(
    path: Path, *, seconds: int = 4, fps: int = 10, size=(64, 48), codec: str = "h264"
) -> None:
    """A real (synthetic) MP4 encoded by PyAV: flat colour frames, an invented
    creation time in the container metadata."""
    av = pytest.importorskip("av")
    with av.open(str(path), mode="w") as out:
        out.metadata["creation_time"] = f"{REC_ISO}T08:15:00.000000Z"
        stream = out.add_stream(codec, rate=fps)
        stream.width, stream.height, stream.pix_fmt = size[0], size[1], "yuv420p"
        for i in range(seconds * fps):
            frame = av.VideoFrame(size[0], size[1], "rgb24")
            shade = (i * 5) % 256
            frame.planes[0].update(bytes([shade, 100, 255 - shade]) * (size[0] * size[1]))
            for packet in stream.encode(frame.reformat(format="yuv420p")):
                out.mux(packet)
        for packet in stream.encode():
            out.mux(packet)


def test_a_real_video_is_read_and_described_frame_by_frame(tmp_path, monkeypatch):
    path = tmp_path / "synthetic.mp4"
    _encode(path)
    calls = []

    def fake_chat(system, content, **kw):
        assert system == video.SYSTEM_PROMPT and kw["caller"] == "video_frames"
        assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")
        calls.append(kw)
        return "Osoba leží na podložke a dvíha pravú nohu."

    monkeypatch.setattr(llm, "chat", fake_chat)
    with path.open("rb") as fh:
        info = video.read_container(fh, path.name)
        assert info.width == 64 and info.height == 48 and 3.5 <= info.duration_s <= 4.5
        assert video.metadata_day(info, TODAY) == REC_ISO  # mvhd, set by the encoder
        reading = video.describe_frames(fh, info, 3)
    frames = reading.frames
    assert reading.skipped is None and len(frames) == 3 and len(calls) == 3
    assert all(f.description and f.error is None for f in frames)
    assert calls[0]["max_tokens"] == video.ANSWER_BUDGET


def test_a_bad_answer_is_noted_and_a_down_model_raises(tmp_path, monkeypatch):
    path = tmp_path / "synthetic.mp4"
    _encode(path, seconds=3)
    answers = iter([llm.LocalLLMAnswerError("bad"), "Stoj na jednej nohe.", "  "])

    def flaky(system, content, **kw):
        a = next(answers)
        if isinstance(a, Exception):
            raise a
        return a

    monkeypatch.setattr(llm, "chat", flaky)
    with path.open("rb") as fh:
        info = video.read_container(fh, path.name)
        frames = video.describe_frames(fh, info, 3).frames
    assert [f.error for f in frames] == ["answer_failed", None, "answer_failed"]

    def down(system, content, **kw):
        raise llm.LocalLLMTransportError("down")

    monkeypatch.setattr(llm, "chat", down)
    with path.open("rb") as fh, pytest.raises(llm.LocalLLMError):
        video.describe_frames(fh, video.read_container(fh, path.name), 2)


def test_audio_is_off_without_a_validated_asr_model():
    """#1353 phase 5: speech-to-text is off until LOCAL_LLM_MODEL_ASR is set and
    confirmed by the model list (tests/test_1353_video_audio.py covers it on)."""
    reading = video.transcribe_audio(io.BytesIO(b""))
    assert reading.state == "asr_unavailable" and reading.segments == []
    assert reading.engine is None


def test_the_temp_file_is_anonymous_under_the_data_dir(tmp_path, monkeypatch):
    from oncofiles import config

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    with video.temp_file() as fh:
        fh.write(b"x" * 10)
        assert list((tmp_path / video.TMP_DIR_NAME).iterdir()) == []  # never visible
    assert oct((tmp_path / video.TMP_DIR_NAME).stat().st_mode & 0o777) == "0o700"


# ── the streamed Drive download ────────────────────────────────────────


class _Downloader:
    """Stands in for googleapiclient's MediaIoBaseDownload: writes 4-byte chunks."""

    data = b""

    def __init__(self, fh, request, chunksize=0):
        self.fh, self.pos = fh, 0

    def next_chunk(self):
        chunk = self.data[self.pos : self.pos + 4]
        self.fh.write(chunk)
        self.pos += 4
        return None, self.pos >= len(self.data)


def test_download_to_streams_into_the_file_and_stops_at_the_cap(monkeypatch):
    import googleapiclient.http as gh

    monkeypatch.setattr(gh, "MediaIoBaseDownload", _Downloader)
    _Downloader.data = b"0123456789abcdef"
    fh = io.BytesIO(b"stale bytes from an earlier try")
    assert download_to(MagicMock(), "fid", fh, max_bytes=100) == 16
    assert fh.getvalue() == _Downloader.data
    with pytest.raises(DownloadTooLargeError):
        download_to(MagicMock(), "fid", io.BytesIO(), max_bytes=7)


# ── the runner ─────────────────────────────────────────────────────────


def _drive(*, with_folder: bool = True) -> FakeDrive:
    d = FakeDrive()
    if with_folder:
        d.items[d.find(d.root, "README.md")]["content"] = README_V.encode()
        d.folder[FOLDER] = d.add(FOLDER, d.root, folder=True)
    return d


class Describe:
    def __init__(self, error: Exception | None = None):
        self.calls, self.error = 0, error

    def __call__(self, fh, info, k):
        self.calls += 1
        if self.error:
            raise self.error
        assert fh.read(4)  # the video's bytes are in the temp file
        return video.FrameReading([video.Frame(t, description=f"Cvik {i}.")
                for i, t in enumerate(video.frame_times(info.duration_s, k), start=1)])  # fmt: skip


def _run(d: FakeDrive, describe=None, pages=None, **opts):
    def no_model(contract, text):
        raise AssertionError("a video never asks the classifier")

    o = RunOptions(now=NOW, run_id="video-test", **{"dry_run": False, **opts})
    return run_curated(d, d.root, o, extract_fn=fake_extract, propose_fn=no_model,
                       video_describe_fn=describe or Describe(), on_model_pages=pages)  # fmt: skip


def _sidecar(d: FakeDrive, folder: str, name: str) -> str:
    return d.items[d.find(d.folder[folder], name)]["content"].decode()


def test_a_dated_video_is_filed_with_its_sidecar(monkeypatch):
    monkeypatch.setattr(llm, "model_for", lambda caller=None: "mock-vision")
    d = _drive()
    data = container()
    src = d.add("IMG_0001.MOV", d.folder[INBOX], data)
    describe, counted = Describe(), []
    r = _run(d, describe, counted.append)
    assert r.status == "ok", r.message
    [doc] = r.documents
    assert doc["result"] == "filed" and doc["to"] == f"{FOLDER}/{FILED}"
    assert d.items[src]["parent"] == d.folder[FOLDER] and d.items[src]["name"] == FILED
    assert d.items[src]["content"] == data  # the original is never re-encoded
    side = _sidecar(d, FOLDER, f"{FILED}.md")
    assert 'kind: "video"' in side and "frames: 6" in side and "duration_s: 12.0" in side
    assert 'doc_date_source: "recording_metadata"' in side and 'resolution: "1920x1080"' in side
    assert f'doc_date: "{REC_ISO}"' in side and 'doc_type: "Video"' in side
    assert 'extraction: "video"' in side and "review_needed: false" in side
    assert "## Video summary" in side and "### 00:" in side and "Cvik 1." in side
    assert describe.calls == 1 and counted == [6]
    assert d.streamed == [src]  # streamed, never downloaded into memory by the runner


def test_the_dry_run_plans_the_same_and_writes_nothing():
    d = _drive()
    d.add("IMG_0001.MOV", d.folder[INBOX], container())
    r = _run(d, dry_run=True)
    assert [x["result"] for x in r.documents] == ["filed"] and d.writes == []


def test_a_video_without_a_date_waits_without_a_frame_described():
    d = _drive()
    src = d.add("IMG_0002.MOV", d.folder[INBOX], container(qt_date=None))
    describe = Describe()
    r = _run(d, describe)
    [doc] = r.documents
    assert doc["result"] == "review_needed" and doc["stays_in"] == INBOX
    assert review_codes.codes_of(doc["reasons"]) == ["video_no_date"]
    assert describe.calls == 0 and d.items[src]["parent"] == d.folder[INBOX]
    side = _sidecar(d, INBOX, "IMG_0002.MOV.md")
    assert "review_needed: true" in side and "Recorded: no usable date" in side
    # the next run leaves it parked: a person must act
    again = _run(d, describe)
    assert again.awaiting_review and describe.calls == 0


def test_a_readme_without_the_folder_keeps_it_in_the_inbox():
    d = _drive(with_folder=False)
    d.add("IMG_0001.MOV", d.folder[INBOX], container())
    r = _run(d)
    [doc] = r.documents
    assert review_codes.codes_of(doc["reasons"]) == ["video_no_folder"]


def test_a_too_large_video_is_never_downloaded(monkeypatch):
    monkeypatch.setenv("CURATED_VIDEO_MAX_BYTES", "100")
    d = _drive()
    d.add("IMG_0003.MOV", d.folder[INBOX], container())
    r = _run(d)
    [doc] = r.documents
    assert review_codes.codes_of(doc["reasons"]) == ["video_too_large"]
    assert getattr(d, "streamed", []) == []


def test_a_wrong_listed_size_is_caught_by_the_streamed_cap(monkeypatch):
    d = _drive()
    src = d.add("IMG_0003.MOV", d.folder[INBOX], container())
    monkeypatch.setenv("CURATED_VIDEO_MAX_BYTES", str(len(container()) - 1))
    real = d._item

    def zero_size(fid):  # Drive listed no size
        item = real(fid)
        return item.__class__(**{**item.__dict__, "size": 0}) if fid == src else item

    monkeypatch.setattr(d, "_item", zero_size)
    [doc] = _run(d).documents
    assert review_codes.codes_of(doc["reasons"]) == ["video_too_large"] and d.streamed == [src]


def test_a_file_that_is_not_a_container_is_unreadable():
    d = _drive()
    d.add("IMG_0004.MOV", d.folder[INBOX], b"%PDF-1.7 not a video at all")
    [doc] = _run(d).documents
    assert review_codes.codes_of(doc["reasons"]) == ["video_unreadable"]


def test_a_down_model_aborts_the_run():
    d = _drive()
    src = d.add("IMG_0001.MOV", d.folder[INBOX], container())
    r = _run(d, Describe(llm.LocalLLMTransportError("down")))
    assert r.status == "aborted" and "local model unavailable" in r.message
    assert d.items[src]["parent"] == d.folder[INBOX]


def _held_sidecar(source: str, data: bytes, reasons: list[str]) -> bytes:
    import hashlib

    sha = hashlib.sha256(data).hexdigest()
    return "\n".join([
        "---", f'source_file: "{source}"', 'extraction: "none"', 'ocr_engine: "-"',
        f'sha256: "{sha}"', "review_needed: true", f"review_reasons: {json.dumps(reasons)}",
        "---", "", "(no text extracted)", "",
    ]).encode()  # fmt: skip


@pytest.mark.parametrize(
    "reasons",
    [
        ["extraction failed: file larger than 50 MB"],
        ["extraction failed: unsupported file type .mov"],
        ["no text to classify"],
    ],
)
def test_a_video_held_before_video_support_is_read_again(reasons):
    d = _drive()
    data = container()
    src = d.add("IMG_0005.MOV", d.folder[INBOX], data)
    d.add("IMG_0005.MOV.md", d.folder[INBOX], _held_sidecar("IMG_0005.MOV", data, reasons))
    describe = Describe()
    r = _run(d, describe)
    [doc] = r.documents
    assert doc["result"] == "filed" and describe.calls == 1
    assert ("update", "IMG_0005.MOV.md") in d.writes  # the journaled sidecar rewrite
    assert any(a.get("action") == "update_sidecar" for a in r.actions)
    assert d.items[src]["content"] == data and d.items[src]["name"] == FILED
    side = _sidecar(d, FOLDER, f"{FILED}.md")
    assert 'kind: "video"' in side and "file larger than" not in side


@pytest.mark.parametrize(
    ("name", "reasons"),
    [
        ("IMG_0006.MOV", [video.NO_DATE_NOTE]),  # a video decision: a person acts
        ("IMG_0006.MOV", ["extraction failed: file larger than 50 MB", "other person"]),
        ("scan.pdf", ["extraction failed: file larger than 50 MB"]),  # not a video
    ],
)
def test_other_held_sidecars_stay_parked(name, reasons):
    d = _drive()
    data = container()
    d.add(name, d.folder[INBOX], data)
    d.add(f"{name}.md", d.folder[INBOX], _held_sidecar(name, data, reasons))
    describe = Describe()
    r = _run(d, describe)
    assert r.awaiting_review and describe.calls == 0 and r.documents == []


def test_a_video_held_for_a_missing_folder_is_read_once_the_folder_exists():
    d = _drive()  # README_V has the Video row and the folder exists
    data = container()
    d.add("IMG_0007.MOV", d.folder[INBOX], data)
    held = _held_sidecar("IMG_0007.MOV", data, [video.NO_FOLDER_NOTE])
    d.add("IMG_0007.MOV.md", d.folder[INBOX], held)
    describe = Describe()
    r = _run(d, describe)
    [doc] = r.documents
    assert doc["result"] == "filed" and describe.calls == 1


def test_a_video_held_for_a_missing_folder_stays_while_the_folder_is_missing():
    d = _drive(with_folder=False)
    data = container()
    d.add("IMG_0008.MOV", d.folder[INBOX], data)
    held = _held_sidecar("IMG_0008.MOV", data, [video.NO_FOLDER_NOTE])
    d.add("IMG_0008.MOV.md", d.folder[INBOX], held)
    describe = Describe()
    r = _run(d, describe)
    assert r.awaiting_review and describe.calls == 0 and r.documents == []


def test_a_missing_folder_plus_another_reason_stays_parked():
    d = _drive()
    data = container()
    d.add("IMG_0009.MOV", d.folder[INBOX], data)
    held = _held_sidecar("IMG_0009.MOV", data, [video.NO_FOLDER_NOTE, video.NO_DATE_NOTE])
    d.add("IMG_0009.MOV.md", d.folder[INBOX], held)
    describe = Describe()
    r = _run(d, describe)
    assert r.awaiting_review and describe.calls == 0 and r.documents == []


def qt_trak(width: int, height: int) -> bytes:
    """A QuickTime video track: ``mdia`` holds the media handler (``mhlr`` /
    ``vide``) and ``minf`` a data handler (``dhlr`` / ``alis``), as phones
    write it."""
    a, b, c, d = matrix(0)
    tkhd = (
        bytes(20) + bytes(8) + bytes(8)
        + struct.pack(">iiiiiiiii", a, b, ZERO, c, d, ZERO, ZERO, ZERO, W_ONE)
        + struct.pack(">II", width << 16, height << 16)
    )  # fmt: skip
    media = full(b"hdlr", b"mhlr" + b"vide" + bytes(12) + b"\x00")
    data = full(b"hdlr", b"dhlr" + b"alis" + bytes(12) + b"\x00")
    minf = box(b"minf", data)
    return box(b"trak", full(b"tkhd", tkhd) + box(b"mdia", media + minf))


def test_a_quicktime_data_handler_does_not_hide_the_video_track():
    moov = video.parse_moov(mvhd(duration_s=9.0) + qt_trak(3840, 2160), "qt")
    assert (moov.width, moov.height) == (3840, 2160)
    assert not video.too_many_pixels(moov.width, moov.height)


def test_requeue_reasons_are_only_size_or_type_failures():
    assert video.requeue_reason("extraction failed: file larger than 50 MB")
    assert video.requeue_reason("extraction failed: unsupported file type .mov")
    assert video.requeue_reason("no text to classify")
    for other in ("extraction failed: FileDataError", video.NO_DATE_NOTE, "other_person", ""):
        assert not video.requeue_reason(other)


def test_the_tool_counts_video_frames_against_the_page_budget():
    src = (SRC / "tools" / "curated.py").read_text(encoding="utf-8")
    assert '"on_model_pages": _count' in src


# ── facts: never; extractors: never ────────────────────────────────────

VIDEO_SIDECAR = "\n".join(
    [
        "---",
        f'doc_date: "{REC_ISO}"',
        'doc_type: "Video"',
        'ocr_engine: "qwen-local"',
        'kind: "video"',
        "---",
        "",
        "## Video summary",
        "",
        "Hematológia,",
        f"Krvný obraz: Hemoglobín [HGB] ...{137.4}  [g/l] {{{111.1} - {166.6} }}",
    ]
)


@pytest.fixture
def index_env():
    d = _drive()
    gdrive = MagicMock()
    with (
        patch(
            "oncofiles.server._create_patient_clients",
            AsyncMock(return_value=(gdrive, None, None, d.root)),
        ),
        patch("oncofiles.curated.drive_ops.DriveOps", lambda _own: d),
    ):
        yield d


async def test_a_filed_video_is_indexed_as_video_without_facts(db, index_env):
    d = index_env
    src = d.add(FILED, d.folder[FOLDER], container())
    d.add(f"{FILED}.md", d.folder[FOLDER], VIDEO_SIDECAR.encode())
    stats = await tool.index_patient(db, PRIMARY_TEST_UUID)
    assert stats["errors"] == 0
    doc = await db.get_document_by_gdrive_id(src, patient_id=PRIMARY_TEST_UUID)
    assert doc.category == DocumentCategory.VIDEO and doc.document_date == REC
    async with db.db.execute(
        "SELECT COUNT(*) FROM clinical_records WHERE source_document_id = ? AND deleted_at IS NULL",
        (doc.id,),
    ) as cur:
        assert (await cur.fetchone())[0] == 0  # the same line in a lab sheet would be a fact
    pages = await db.get_ocr_pages(doc.id, patient_id=PRIMARY_TEST_UUID)
    excluded = await llm_input.load_for_llm(
        db, PRIMARY_TEST_UUID,
        {"id": doc.id, "filename": doc.filename, "category": "video", "mime_type": "x"},
    )  # fmt: skip
    assert pages and excluded == llm_input.Excluded("video_recording")


@pytest.mark.parametrize(
    "row",
    [
        {"filename": "x.pdf", "category": "video"},
        {"filename": "IMG_0001.MOV", "category": "other"},
        {"filename": "x", "mime_type": "video/quicktime"},
    ],
)
def test_video_exclusion(row):
    assert llm_input.video_exclusion(row) == "video_recording"


def test_video_exclusion_leaves_other_documents_alone():
    assert llm_input.video_exclusion({"filename": "x.pdf", "category": "labs"}) is None


def test_auto_extract_skips_video():
    from oncofiles import auto_extract_loop

    assert "video" in auto_extract_loop.CLINICAL_SKIP_CATEGORIES
    assert "video" not in auto_extract_loop.LAB_CATEGORIES


def test_a_video_preview_is_only_drive_s_own_thumbnail():
    """A video gets Drive's own frame as its preview; never a download."""
    doc = MagicMock(
        structured_metadata=None,
        category=DocumentCategory.VIDEO,
        mime_type="video/mp4",
        filename=FILED,
        original_filename="IMG_0001.MOV",
    )
    assert not doc_thumbnails.excluded(doc)
    assert "video/mp4" not in doc_thumbnails.FALLBACK_MIMES
    assert "video/quicktime" not in doc_thumbnails.FALLBACK_MIMES


async def test_a_video_without_a_drive_thumbnail_is_never_downloaded():
    gdrive = MagicMock()
    gdrive.get_thumbnail.return_value = {
        "mime": "video/quicktime",
        "size": 900_000_000,
        "trashed": False,
        "has_thumbnail": False,
        "image": None,
        "image_state": "none",
    }
    loop = asyncio.get_running_loop()
    out = await doc_thumbnails._fetch_one(gdrive, "abc123DEF456ghi", "s", loop.time() + 5)
    assert out.image is None and out.reason == "no_preview"
    gdrive.download_capped.assert_not_called()


def test_caller_code_routes_to_the_ocr_task():
    assert "video_frames" in llm.CALLERS and llm.CALLER_TASKS["video_frames"] == "ocr"


def test_frames_go_only_to_the_local_model_path():
    tree = ast.parse((SRC / "curated" / "video.py").read_text(encoding="utf-8"))
    imports = {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
               for a in n.names} | {n.module for n in ast.walk(tree)
                                     if isinstance(n, ast.ImportFrom)}  # fmt: skip
    assert not {"enhance", "anthropic", "files_api", "oncofiles.enhance"} & imports


def test_no_log_line_names_a_file_or_a_patient():
    """Codes and counts only: no logger call of the video path gets a name."""
    runner_src = (SRC / "curated" / "runner.py").read_text(encoding="utf-8")
    start = runner_src.index("    def _read_video(")
    body = runner_src[start : runner_src.index("    def _file_document(", start)]
    sources = [body, (SRC / "curated" / "video.py").read_text(encoding="utf-8")]
    for src in sources:
        for n in ast.walk(ast.parse(textwrap.dedent(src) if src is body else src)):
            if (
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and n.func.attr in {"info", "warning", "error", "debug", "exception"}
            ):
                for sub in ast.walk(n):
                    bad_attr = isinstance(sub, ast.Attribute) and sub.attr in {"name", "id"}
                    bad_name = isinstance(sub, ast.Name) and sub.id in {"name", "pid", "patient_id"}
                    assert not (bad_attr or bad_name), ast.unparse(n)


def test_index_version_bumped_for_the_new_category():
    assert indexer.INDEX_VERSION >= 34
    assert indexer.category_for("Video") == DocumentCategory.VIDEO


# ── vocabulary, tokens, folders, templates, dashboard ──────────────────


def test_category_labels_and_filename_token():
    assert DocumentCategory("video") is DocumentCategory.VIDEO
    assert vocab.label("document_category", "video", "sk") == "Video (cvičenia, rehabilitácia)"
    assert vocab.label("document_category", "video", "en") == "Video (exercises, rehabilitation)"
    assert CATEGORY_FILENAME_TOKENS[DocumentCategory.VIDEO] == "Video"
    assert _TOKEN_TO_CATEGORY["video"] == DocumentCategory.VIDEO


def test_folder_name_is_known_but_never_created_in_a_legacy_layout():
    assert bilingual_name("video") == FOLDER
    assert "video" in ALL_FOLDERS and en_key_from_folder_name(FOLDER) == "video"
    for ptype in ("oncology", "general"):
        assert "video" not in _folders_for_patient_type(ptype)


@pytest.mark.parametrize("ptype", ["oncology", "general"])
def test_templates_carry_the_video_folder(ptype):
    text = (SRC / "curated" / "templates" / f"README_{ptype}.md").read_text(encoding="utf-8")
    filled = (
        text.replace("${display}", "Alma Vzorova")
        .replace("${token}", "AlmaVzorova")
        .replace("${dob}", "01.01.1990")
        .replace("${created}", REC_ISO)
    )
    assert parse_contract(filled).folder_for("Video") == FOLDER


def test_dashboard_labels_the_category_and_explains_every_review_code():
    js = (SRC / "dashboard.js").read_text(encoding="utf-8")
    assert "video: ['Video (cvičenia, rehabilitácia)', 'Video (exercises, rehabilitation)']" in js
    codes = ("video_no_folder", "video_no_date", "video_too_large", "video_unreadable")
    for code in codes:
        assert code in review_codes.KNOWN_CODES and f"      {code}: [" in js
    assert "var VIDEO_EXT = {" in js and "m4v: 1 }" in js and "'tm-film'" in js
    notes = {
        video.NO_FOLDER_NOTE: "video_no_folder",
        video.NO_DATE_NOTE: "video_no_date",
        video.SEVERAL_NAME_DATES_NOTE: "video_no_date",
        video.DATES_DISAGREE_NOTE: "video_no_date",
        video.too_large_note(1 << 30): "video_too_large",
        video.UNREADABLE_NOTE: "video_unreadable",
    }
    for note, code in notes.items():
        assert review_codes.code_of(note) == code, note


# ── security review of #1332: gate parity and bounded decoding ─────────


def test_an_override_on_a_video_sidecar_never_skips_the_page_budget():
    d = _drive()
    data = container()
    d.add("IMG_0007.MOV", d.folder[INBOX], data)
    side = _held_sidecar("IMG_0007.MOV", data, ["chart on page 1"]).decode()
    side = side.replace("review_needed: true", 'review_needed: true\nreview_override: "ok"')
    d.add("IMG_0007.MOV.md", d.folder[INBOX], side.encode())
    describe = Describe()
    r = _run(d, describe, ocr_gate=lambda: "daily_page_budget")
    assert r.held == [{"source": f"{INBOX}/IMG_0007.MOV", "reason": "daily_page_budget"}]
    assert describe.calls == 0 and r.documents == []
    assert not [w for w in d.writes if any("IMG_000" in str(x) for x in w)]  # file untouched


def test_the_gate_is_asked_again_right_before_the_frames():
    answers = iter([None, "daily_page_budget"])  # free at the start, used up by now
    d = _drive()
    src = d.add("IMG_0008.MOV", d.folder[INBOX], container())
    describe = Describe()
    r = _run(d, describe, ocr_gate=lambda: next(answers))
    assert r.held == [{"source": f"{INBOX}/IMG_0008.MOV", "reason": "daily_page_budget"}]
    assert describe.calls == 0 and r.documents == []
    assert not [w for w in d.writes if any("IMG_000" in str(x) for x in w)]  # file untouched
    assert d.items[src]["parent"] == d.folder[INBOX]


class _FakeFrame:
    def __init__(self, time, width=64, height=48):
        self.time, self.width, self.height = time, width, height


class _FakeContainer:
    def __init__(self, frames, width=64, height=48, codec="h264"):
        ctx = SimpleNamespace(name=codec, width=width, height=height)
        stream = SimpleNamespace(time_base=Fraction(1, 1000), codec_context=ctx)
        self.streams = SimpleNamespace(video=[stream])
        self.frames, self.decoded, self.seeks, self.closed = frames, 0, 0, False

    def seek(self, *a, **kw):
        self.seeks += 1

    def decode(self, stream):
        for f in self.frames():
            self.decoded += 1
            yield f

    def close(self):
        self.closed = True


@pytest.fixture
def fake_av(monkeypatch):
    """A fake ``av`` module: records the forced demuxer, hands out one container."""
    state = SimpleNamespace(formats=[], open_options=[], box=None)

    def open_(fh, mode="r", format=None, options=None):
        state.formats.append(format)
        state.open_options.append(options)
        return state.box

    monkeypatch.setitem(sys.modules, "av", SimpleNamespace(open=open_))
    monkeypatch.setattr(video, "_png_from_frame", lambda frame, rotation: b"png")
    return state


def _endless():
    """A hostile stream: timestamps that never reach the requested time."""

    def gen():
        while True:
            yield _FakeFrame(0.0)

    return gen


def test_frames_decoded_per_seek_are_capped(fake_av):
    fake_av.box = _FakeContainer(_endless())
    frames, skipped = video.decode_frames(io.BytesIO(b""), [5.0])
    assert fake_av.box.decoded == video.MAX_DECODE_FRAMES_PER_SEEK
    assert frames == [(5.0, b"png")] and skipped is None and fake_av.box.closed


def test_a_frame_without_a_timestamp_stops_the_seek(fake_av):
    fake_av.box = _FakeContainer(lambda: iter([_FakeFrame(None)] + [_FakeFrame(9.0)] * 50))
    frames, skipped = video.decode_frames(io.BytesIO(b""), [1.0])
    assert fake_av.box.decoded == 1 and frames == [(1.0, None)] and skipped is None


def test_a_giant_stream_is_never_decoded(fake_av):
    fake_av.box = _FakeContainer(lambda: iter([_FakeFrame(1.0)]), width=7681, height=4320)
    frames, skipped = video.decode_frames(io.BytesIO(b""), [1.0, 2.0])
    assert skipped == video.SKIP_DIMENSIONS and fake_av.box.decoded == 0
    assert [png for _, png in frames] == [None, None]


def test_a_giant_decoded_frame_is_refused(fake_av):
    fake_av.box = _FakeContainer(lambda: iter([_FakeFrame(1.0, 9000, 9000)]))
    frames, skipped = video.decode_frames(io.BytesIO(b""), [1.0])
    assert skipped == video.SKIP_DIMENSIONS and frames == [(1.0, None)]


def test_giant_container_dimensions_skip_before_opening(fake_av, monkeypatch):
    monkeypatch.setattr(llm, "chat", lambda *a, **k: pytest.fail("no model call"))
    info = info_of(container(size=(7700, 4400)))
    reading = video.describe_frames(io.BytesIO(b""), info, 4)
    assert reading.skipped == video.SKIP_DIMENSIONS and reading.frames == []
    assert fake_av.formats == []  # never even opened


@pytest.mark.parametrize(("brand", "demuxer"), [(b"qt  ", "mov"), (b"isom", "mp4"),
                                                (b"M4V ", "mp4")])  # fmt: skip
def test_the_demuxer_is_forced_by_the_detected_container(fake_av, brand, demuxer):
    fake_av.box = _FakeContainer(lambda: iter([_FakeFrame(9.0)]))
    info = info_of(container(brand=brand))
    assert video.demuxer_for(info) == demuxer
    video.decode_frames(io.BytesIO(b""), [1.0], demuxer=video.demuxer_for(info))
    assert fake_av.formats == [demuxer]


def test_the_wall_clock_budget_stops_decoding_and_describing(fake_av, monkeypatch):
    monkeypatch.setenv("CURATED_VIDEO_DECODE_BUDGET_S", "10")
    now = [0.0]

    def clock():
        now[0] += 4.0  # every look at the clock costs four seconds
        return now[0]

    fake_av.box = _FakeContainer(lambda: iter([_FakeFrame(99.0)]))
    calls = []
    monkeypatch.setattr(llm, "chat", lambda *a, **k: calls.append(1) or "Drep.")
    reading = video.describe_frames(io.BytesIO(b""), info_of(container()), 6, clock=clock)
    assert reading.skipped == video.SKIP_BUDGET and len(reading.frames) == 6
    assert video.SKIP_BUDGET in {f.error for f in reading.frames}
    assert fake_av.box.seeks < 6 and len(calls) < 6


def test_decode_budget_env(monkeypatch):
    assert video.decode_budget_s() == video.DEFAULT_DECODE_BUDGET_S
    monkeypatch.setenv("CURATED_VIDEO_DECODE_BUDGET_S", "30")
    assert video.decode_budget_s() == 30.0
    monkeypatch.setenv("CURATED_VIDEO_DECODE_BUDGET_S", "-1")
    assert video.decode_budget_s() == video.DEFAULT_DECODE_BUDGET_S


def test_a_skip_is_recorded_in_the_sidecar():
    ex = video.VideoExtraction(info=info_of(container()), frames_skipped=video.SKIP_DIMENSIONS)
    assert ex.front_matter()["frames_skipped"] == video.SKIP_DIMENSIONS
    assert "larger than the decoding limit" in ex.text and ex.pages == 0


@pytest.mark.parametrize(
    ("width", "height"),
    [(ZERO, ZERO), (ZERO, H), (W, ZERO), (None, H), ("x", H), (-W, H)],
)
def test_missing_or_zero_dimensions_are_refused(width, height):
    assert video.too_many_pixels(width, height)


def test_ordinary_dimensions_pass():
    assert not video.too_many_pixels(1920, 1080)
    assert not video.too_many_pixels(3840, 2160) and not video.too_many_pixels(2160, 3840)


def test_above_4k_is_refused_by_default(monkeypatch):
    monkeypatch.delenv("CURATED_VIDEO_MAX_PIXELS", raising=False)
    assert video.max_pixels() == 3840 * 2160
    assert video.too_many_pixels(7680, 4320) and video.too_many_pixels(4096, 2160)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", 3840 * 2160),
        ("2073600", 2073600),
        ("999999999999", 7680 * 4320),
        ("0", 3840 * 2160),
        ("-5", 3840 * 2160),
        ("x", 3840 * 2160),
    ],
)
def test_the_pixel_limit_env_is_bounded_by_8k(monkeypatch, raw, expected):
    monkeypatch.setenv("CURATED_VIDEO_MAX_PIXELS", raw)
    assert video.max_pixels() == expected
    assert video.decoder_options() == {"max_pixels": str(expected)}


def test_a_stream_declaring_zero_by_zero_is_never_decoded(fake_av):
    fake_av.box = _FakeContainer(lambda: iter([_FakeFrame(1.0)]), width=0, height=0)
    frames, skipped = video.decode_frames(io.BytesIO(b""), [1.0])
    assert skipped == video.SKIP_DIMENSIONS and fake_av.box.decoded == 0
    assert frames == [(1.0, None)]


def test_a_container_declaring_zero_by_zero_is_never_opened(fake_av, monkeypatch):
    monkeypatch.setattr(llm, "chat", lambda *a, **k: pytest.fail("no model call"))
    flat = info_of(container(size=(ZERO, ZERO)))
    reading = video.describe_frames(io.BytesIO(b""), flat, video.DEFAULT_FRAMES)
    assert reading.skipped == video.SKIP_DIMENSIONS and reading.frames == []
    assert fake_av.formats == []


def test_ffmpeg_gets_the_pixel_limit_and_bounded_probing(fake_av):
    fake_av.box = _FakeContainer(lambda: iter([_FakeFrame(9.0)]))
    video.decode_frames(io.BytesIO(b""), [1.0], demuxer="mov")
    [opts] = fake_av.open_options
    assert opts == video.OPEN_OPTIONS and int(opts["probesize"]) <= 8 << 20
    ctx = fake_av.box.streams.video[0].codec_context
    assert ctx.options["max_pixels"] == str(video.MAX_PIXELS)
    assert ctx.thread_type == "SLICE" and ctx.thread_count == 2


def test_the_real_decoder_enforces_max_pixels(tmp_path, monkeypatch):
    """With PyAV itself: a limit below the picture makes FFmpeg refuse to decode."""
    path = tmp_path / "synthetic.mp4"
    _encode(path, seconds=2)
    monkeypatch.setattr(video, "decoder_options", lambda: {"max_pixels": "1000"})
    with path.open("rb") as fh:
        frames, _ = video.decode_frames(fh, [0.5], demuxer="mp4")
    assert frames == [(0.5, None)]
    monkeypatch.setattr(video, "decoder_options", lambda: {"max_pixels": str(video.MAX_PIXELS)})
    with path.open("rb") as fh:
        frames, skipped = video.decode_frames(fh, [0.5], demuxer="mp4")
    assert frames[0][1] is not None and skipped is None


def test_the_bundled_ffmpeg_is_an_lgpl_build():
    """Infra review of #1334: the FFmpeg inside the pinned PyAV wheel must be
    built without --enable-gpl / --enable-nonfree (LGPL, see NOTICE)."""
    from av._core import library_meta

    assert library_meta
    for name, meta in library_meta.items():
        config = meta.get("configuration", "")
        assert "--enable-gpl" not in config, name
        assert "--enable-nonfree" not in config, name
        assert "LGPL" in meta.get("license", ""), name

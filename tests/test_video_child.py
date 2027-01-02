"""Videos are decoded in their own process (``curated/video_child.py``) and
only in the formats phones record. Synthetic clips only."""

from __future__ import annotations

import ast
import io
import os
import sys
import time
from pathlib import Path

import pytest

from oncofiles.curated import pdf_child, video, video_child
from tests.test_1353_video_audio import encode
from tests.test_video_document_type import _encode

SRC = Path(__file__).resolve().parents[1] / "src" / "oncofiles"


@pytest.fixture
def isolated(monkeypatch):
    monkeypatch.setenv(pdf_child.ISOLATION_ENV, "on")

    def _never(*a, **k):
        raise AssertionError("decoded in the server process")

    monkeypatch.setattr(video, "decode_frames_inprocess", _never)
    monkeypatch.setattr(video, "decode_audio_inprocess", _never)


@pytest.fixture(scope="module")
def clip(tmp_path_factory) -> bytes:
    return encode(tmp_path_factory.mktemp("clip") / "synthetic.mov")


def test_frames_come_back_from_the_child(isolated, tmp_path, clip):
    path = tmp_path / "synthetic.mov"
    path.write_bytes(clip)
    with path.open("rb") as fh:
        frames, skipped = video.decode_frames(fh, [0.5, 1.5])
    assert skipped is None and [t for t, _ in frames] == [0.5, 1.5]
    assert all(png.startswith(b"\x89PNG") for _, png in frames)


def test_an_in_memory_file_is_handed_over_too(isolated, clip):
    frames, skipped = video.decode_frames(io.BytesIO(clip), [0.5])
    assert skipped is None and frames[0][1]


def test_audio_comes_back_from_the_child(isolated, clip):
    audio, code = video.decode_audio(io.BytesIO(clip), max_s=1.0)
    assert code is None and audio.seconds == 1.0
    assert audio.truncated == video.AUDIO_TRUNC_LENGTH
    assert video.loudest_dbfs(audio.pcm) > video.DEFAULT_SILENCE_DBFS


def test_no_audio_keeps_its_code(isolated, tmp_path):
    data = encode(tmp_path / "silent.mov", audio=False)
    assert video.decode_audio(io.BytesIO(data)) == (None, video.NO_AUDIO)


def test_the_childs_answer_equals_the_in_process_one(tmp_path, clip, monkeypatch):
    inside = video.decode_frames_inprocess(io.BytesIO(clip), [0.5, 2.0], 90)
    sound = video.decode_audio_inprocess(io.BytesIO(clip))
    monkeypatch.setenv(pdf_child.ISOLATION_ENV, "on")
    assert video.decode_frames(io.BytesIO(clip), [0.5, 2.0], 90) == inside
    assert video.decode_audio(io.BytesIO(clip)) == sound


@pytest.mark.parametrize("mode", ["in-process", "child"])
def test_another_video_format_is_never_decoded(tmp_path, monkeypatch, mode):
    path = tmp_path / "synthetic.mp4"
    _encode(path, seconds=1, codec="mpeg4")
    if mode == "child":
        monkeypatch.setenv(pdf_child.ISOLATION_ENV, "on")
    with path.open("rb") as fh:
        frames, skipped = video.decode_frames(fh, [0.5], demuxer="mp4")
    assert frames == [(0.5, None)] and skipped == video.SKIP_CODEC
    ex = video.VideoExtraction(frames_skipped=skipped, info=video.ContainerInfo())
    assert "not H.264 or HEVC" in ex.text


def test_an_unreadable_file_is_a_code(isolated):
    frames, skipped = video.decode_frames(io.BytesIO(b"no video at all"), [1.0])
    assert frames == [(1.0, None)] and skipped == video.SKIP_NOT_OPENED
    assert video.decode_audio(io.BytesIO(b"no video"))[1] == video.AUDIO_NOT_DECODED


def _stand_in(monkeypatch, tmp_path, body: str) -> None:
    """Another program in the child's place."""
    script = tmp_path / "stand_in.sh"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(0o700)
    monkeypatch.setattr(sys, "executable", str(script))


@pytest.mark.parametrize(
    ("body", "skipped"),
    [("kill -9 $$", None), ("exit 3", None), ("echo nonsense", None), ("exec sleep 30", "budget")],
)
def test_a_child_that_dies_or_hangs_costs_only_the_frames(
    isolated, monkeypatch, tmp_path, body, skipped
):
    _stand_in(monkeypatch, tmp_path, body)
    monkeypatch.setattr(video_child, "GRACE_S", 0.3)
    began = time.monotonic()
    frames, code = video.decode_frames(io.BytesIO(b"x"), [1.0], deadline=began + 0.2)
    assert frames == [(1.0, None)]
    assert code == (video.SKIP_BUDGET if skipped else None)
    assert video.decode_audio(io.BytesIO(b"x"), deadline=time.monotonic() + 0.2) == (
        None,
        video.AUDIO_NOT_DECODED,
    )
    assert time.monotonic() - began < 10


def test_an_answer_over_the_cap_is_refused(isolated, monkeypatch, tmp_path):
    _stand_in(monkeypatch, tmp_path, "exec head -c 5000 /dev/zero")
    monkeypatch.setattr(video_child, "OUTPUT_MAX", 1000)
    with pytest.raises(video_child.VideoChildError, match="output_too_large"):
        video_child.run("frames", io.BytesIO(b"x"), budget_s=5)


def test_the_child_sees_no_secret(isolated, monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_BEARER_TOKEN", "synthetic-token")
    monkeypatch.setenv("HOLDING_STORE_SECRET", "synthetic-secret")
    out = tmp_path / "env.txt"
    _stand_in(monkeypatch, tmp_path, f"env > {out}")
    video.decode_frames(io.BytesIO(b"x"), [1.0])
    seen = out.read_text()
    assert "synthetic-" not in seen and "ONCOFILES_NO_DOTENV=1" in seen


def test_an_answer_is_packed_and_unpacked():
    assert video_child._unpack(video_child._pack({"a": 1}, [b"x", b"\n\n"])) == (
        {"a": 1},
        [b"x", b"\n\n"],
    )
    bad_sizes = [b'{"blobs": ["long"]}\nabc', b'{"blobs": [-1]}\n', b'{"blobs": [1]}\n']
    for bad in (b"", b"{}\n", b"[]\n", *bad_sizes):
        with pytest.raises(video_child.VideoChildError, match="bad_output"):
            video_child._unpack(bad)


def test_no_budget_left_starts_nothing(isolated, monkeypatch):
    monkeypatch.setattr(video_child, "run", lambda *a, **k: pytest.fail("started"))
    past = time.monotonic() - 1
    assert video.decode_frames(io.BytesIO(b"x"), [1.0], deadline=past)[1] == video.SKIP_BUDGET
    assert video.decode_audio(io.BytesIO(b"x"), deadline=past)[1] == video.AUDIO_NOT_DECODED


@pytest.mark.skipif(sys.platform != "linux", reason="RLIMIT_AS is enforced on Linux only")
def test_a_4k_clip_fits_the_childs_memory_limit(isolated, tmp_path):
    path = tmp_path / "large.mp4"
    _encode(path, seconds=1, fps=5, size=(3840, 2160))
    with path.open("rb") as fh:
        frames, skipped = video.decode_frames(fh, [0.4], demuxer="mp4")
    assert skipped is None and frames[0][1] is not None


def test_av_is_used_only_by_the_child_bodies():
    """PyAV is imported in exactly two functions, both called only by the
    child, or in-process with the switch off."""
    importers, callers = [], []
    bodies = {"decode_frames_inprocess", "decode_audio_inprocess"}
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        name = str(path.relative_to(SRC))
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef | ast.Module):
                continue
            where = getattr(fn, "name", "<module>")
            nodes = fn.body if isinstance(fn, ast.Module) else ast.walk(fn)
            for node in nodes:
                if isinstance(node, ast.Import) and any(
                    a.name.split(".")[0] == "av" for a in node.names
                ):
                    importers.append((name, where))
                if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "av":
                    importers.append((name, where))
                if isinstance(node, ast.Call):
                    called = getattr(node.func, "attr", getattr(node.func, "id", ""))
                    if called in bodies:
                        callers.append((name, where))
    assert sorted(importers) == [("curated/video.py", b) for b in sorted(bodies)]
    assert set(callers) == {
        ("curated/video.py", "decode_frames"),
        ("curated/video.py", "decode_audio"),
        ("curated/video_child.py", "_dispatch"),
    }


def test_the_list_of_formats_reaches_ffmpeg():
    allowed = set(video.OPEN_OPTIONS["codec_whitelist"].split(","))
    assert allowed == video.VIDEO_CODECS | video.AUDIO_CODECS
    assert {"h264", "hevc"} == video.VIDEO_CODECS
    assert os.environ.get(pdf_child.ISOLATION_ENV) == "off"  # the suite's default

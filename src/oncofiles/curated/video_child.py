"""Video and audio decoding in a short-lived child process.

A phone video is a file nobody vetted, and FFmpeg is a large parser. It used
to run inside the server process, next to the database and every secret. Now
``video.decode_frames`` and ``video.decode_audio`` start this module, which
gets the file, no secret (``pdf_child.child_env``), no database and no network
use, and ends after one answer. A crash, a hang or a memory limit ends the
child, never the server.

Protocol: ``python -m oncofiles.curated.video_child <address space> <JSON>``
with the video file itself as stdin (a seekable regular file: nothing is read
into memory first). stdout is one JSON line, then the blobs it lists, one
after the other (PNG frames or PCM audio), never more than ``OUTPUT_MAX``.

The same switch as the PDF child (``PDF_RENDER_ISOLATION=off``) runs the
functions in-process: tests and rollback only.
"""

from __future__ import annotations

import contextlib
import json
import logging
import subprocess
import sys
import threading

from oncofiles.curated import pdf_child

logger = logging.getLogger(__name__)

# 64 MB of speech (``video.HARD_AUDIO_MAX_S``) or 24 frames, with room for the header
OUTPUT_MAX = 96 * 1024 * 1024
# start of the interpreter and the last FFmpeg call after the decode budget
GRACE_S = 20.0
HEADER_MAX = 64 * 1024


class VideoChildError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def enabled() -> bool:
    return pdf_child.enabled()


def _stdin_file(fh):
    """``(file to hand over, file to close or None)``: the open temp file
    itself, or a copy of an in-memory one."""
    try:
        fh.fileno()
    except (AttributeError, OSError, ValueError):
        from oncofiles.curated import video

        copy = video.temp_file()
        fh.seek(0)
        while chunk := fh.read(1024 * 1024):
            copy.write(chunk)
        copy.flush()
        return copy, copy
    with contextlib.suppress(OSError, ValueError):
        fh.flush()
    return fh, None


def run(op: str, fh, *, budget_s: float, **params) -> tuple[dict, list[bytes]]:
    """``op`` (``frames`` | ``audio``) on the file: its answer and its blobs.
    Raises ``VideoChildError``: ``timeout`` | ``killed`` | ``failed`` |
    ``bad_output`` | ``output_too_large``."""
    from oncofiles.curated import video

    address_space = max(pdf_child.current_limits()[0], pdf_child.AS_LIMIT_DEFAULT)
    budget_s = max(0.0, float(budget_s))
    header = {"op": op, "budget_s": budget_s, "max_pixels": video.max_pixels(), **params}
    source, own = _stdin_file(fh)
    try:
        try:
            proc = subprocess.Popen(  # noqa: S603 - our own module, fixed arguments
                [
                    sys.executable, "-m", "oncofiles.curated.video_child",
                    str(address_space), json.dumps(header),
                ],
                stdin=source,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=pdf_child.child_env(),
            )  # fmt: skip
        except OSError:
            raise VideoChildError("failed") from None
        timed_out = threading.Event()

        def _expire() -> None:
            timed_out.set()
            with contextlib.suppress(OSError):
                proc.kill()

        timer = threading.Timer(budget_s + GRACE_S, _expire)
        timer.daemon = True
        timer.start()
        try:
            data, too_large = pdf_child._read_capped(proc.stdout, OUTPUT_MAX)
            if too_large:
                with contextlib.suppress(OSError):
                    proc.kill()
            proc.wait()
        finally:
            timer.cancel()
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(OSError, ValueError):
                proc.stdout.close()
    finally:
        if own is not None:
            own.close()
    if timed_out.is_set():
        raise VideoChildError("timeout")
    if too_large:
        raise VideoChildError("output_too_large")
    if proc.returncode < 0:
        raise VideoChildError("killed")  # a signal: a crash, or the memory / CPU limit
    if proc.returncode != 0:
        raise VideoChildError("failed")
    return _unpack(data)


def _pack(answer: dict, blobs: list[bytes]) -> bytes:
    head = json.dumps({**answer, "blobs": [len(b) for b in blobs]}).encode()
    return b"".join([head, b"\n", *blobs])


def _unpack(data: bytes) -> tuple[dict, list[bytes]]:
    end = data.find(b"\n", 0, HEADER_MAX)
    try:
        answer = json.loads(data[:end]) if end >= 0 else None
        sizes = [int(n) for n in answer.pop("blobs")]
    except (ValueError, TypeError, KeyError, AttributeError):
        raise VideoChildError("bad_output") from None
    at = end + 1
    if any(n < 0 for n in sizes) or at + sum(sizes) != len(data):
        raise VideoChildError("bad_output")
    blobs = []
    for n in sizes:
        blobs.append(data[at : at + n])
        at += n
    return answer, blobs


# ── what video.py calls ─────────────────────────────────────────────────────


def frames(fh, times, rotation, *, demuxer, budget_s):
    """``video.decode_frames_inprocess`` in the child. Never raises: a child
    that ran out of time is the decode budget, any other end leaves every
    frame undecoded."""
    from oncofiles.curated import video

    empty = [(t, None) for t in times]
    try:
        answer, blobs = run(
            "frames", fh, budget_s=budget_s, times=list(times), rotation=int(rotation or 0),
            demuxer=demuxer,
        )  # fmt: skip
        found = answer["found"]
        if len(found) != len(empty) or sum(map(bool, found)) != len(blobs):
            raise VideoChildError("bad_output")
    except (VideoChildError, KeyError, TypeError) as exc:
        code = getattr(exc, "code", "bad_output")
        logger.warning("video: decoding process ended (%s)", code)
        return empty, video.SKIP_BUDGET if code == "timeout" else None
    pngs = iter(blobs)
    out = [(t, next(pngs) if ok else None) for (t, _), ok in zip(empty, found, strict=True)]
    return out, answer.get("skipped")


def audio(fh, *, demuxer, max_s, budget_s):
    """``video.decode_audio_inprocess`` in the child. Never raises."""
    from oncofiles.curated import video

    try:
        answer, blobs = run("audio", fh, budget_s=budget_s, demuxer=demuxer, max_s=float(max_s))
    except VideoChildError as exc:
        logger.warning("video: audio decoding process ended (%s)", exc.code)
        return None, video.AUDIO_NOT_DECODED
    if not blobs:
        return None, answer.get("code") or video.AUDIO_NOT_DECODED
    return video.AudioClip(blobs[0], answer.get("truncated")), None


# ── child side ──────────────────────────────────────────────────────────────


def _dispatch(header: dict, fh) -> bytes:
    import os
    import time

    from oncofiles.curated import video

    os.environ["CURATED_VIDEO_MAX_PIXELS"] = str(int(header["max_pixels"]))
    deadline = time.monotonic() + float(header["budget_s"])
    if header["op"] == "frames":
        out, skipped = video.decode_frames_inprocess(
            fh, [float(t) for t in header["times"]], int(header["rotation"]),
            demuxer=str(header["demuxer"]), deadline=deadline,
        )  # fmt: skip
        found = [png is not None for _, png in out]
        return _pack({"found": found, "skipped": skipped}, [png for _, png in out if png])
    if header["op"] == "audio":
        clip, code = video.decode_audio_inprocess(
            fh, demuxer=str(header["demuxer"]), max_s=float(header["max_s"]), deadline=deadline
        )
        if clip is None:
            return _pack({"code": code}, [])
        return _pack({"truncated": clip.truncated}, [clip.pcm])
    raise ValueError("unknown op")


def main() -> int:
    header = json.loads(sys.argv[2])
    from oncofiles.curated import video

    cpu_s = int((float(header["budget_s"]) + GRACE_S) * video.DECODE_THREADS)
    pdf_child._limits(int(sys.argv[1]), cpu_s=cpu_s)
    with open(0, "rb", closefd=False) as fh:
        sys.stdout.buffer.write(_dispatch(header, fh))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

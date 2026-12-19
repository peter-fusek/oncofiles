"""#1353 phase 5: a curated video's own audio through a LOCAL speech-to-text model.

* Off by default: ``LOCAL_LLM_MODEL_ASR`` unset, or an alias the LiteLLM model
  list does not confirm (one ERROR), means ``audio_transcript:
  asr_unavailable``, nothing decoded and nothing sent: the sidecar is the
  pre-#1353 one byte for byte (lock below, golden made from origin/main).
* On: the audio is decoded in memory (16 kHz mono 16-bit WAV), near-silence is
  ``no_speech_audio`` with no request, else ONE multipart POST to
  ``{LOCAL_LLM_BASE_URL}/audio/transcriptions`` (verbose_json) after the #925
  host check, holding a background slot of the ASR model's own lane.
* ``recorded_at`` (ISO 8601 with its offset) from the QuickTime creation date,
  else ``mvhd`` in UTC, only when known.
* ``curated_video_audio``: admin, dry run by default; a real run rewrites ONLY
  the sidecar (key-only front matter + the audio line + the new section).

A fake LiteLLM server on 127.0.0.1 (the network guard allows loopback only).
Synthetic media only: tones and silence encoded by PyAV in this file, invented
model ids, invented dates (2031) and invented Slovak sentences.
"""

from __future__ import annotations

import ast
import io
import json
import logging
import math
import re
import wave
from array import array
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from oncofiles import config, tool_surface
from oncofiles.curated import asr, llm, llm_lanes, video, video_audio
from oncofiles.models import ActivityLogQuery, DocumentCategory
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_1088_litellm_model_check import FakeLiteLLM
from tests.test_curated_runner import INBOX
from tests.test_video_document_type import (
    FILED,
    FOLDER,
    REC_ISO,
    TODAY,
    Describe,
    _drive,
    _run,
    _sidecar,
    container,
)

SRC = Path(__file__).parent.parent / "src" / "oncofiles"
PROD = "invented/production-dense"
ASR = "invented/whisper-local"
KEY = "sk-litellm-invented-1353"
SPEECH = "/v1/audio/transcriptions"
MVHD_AT = datetime.fromisoformat(f"{REC_ISO}T08:00:00+00:00")  # an invented mvhd time
VERBOSE = {
    "task": "transcribe",
    "language": "slovak",
    "duration": 3.0,
    "text": "Ľahnite si na podložku. Desaťkrát zopakujte, potom pauza.",
    "segments": [
        {"id": 0, "start": 0.2, "end": 1.4, "text": " Ľahnite si na podložku."},
        {"id": 1, "start": 65.0, "end": 67.5, "text": " Desaťkrát\nzopakujte,\x07 potom pauza. "},
        {"id": 2, "start": "x", "text": "no start: skipped"},
        {"id": 3, "start": 70.0, "text": "   "},
    ],
}


# ── fixtures ────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def fresh_routing(monkeypatch):
    """Nothing routed, fresh arbiters, every routing env empty."""
    monkeypatch.setattr(llm, "_ROUTES", {})
    monkeypatch.setattr(llm_lanes, "_ROUTING", {"state": "unconfigured", "routes": {},
                                                 "refused": {}})  # fmt: skip
    monkeypatch.setattr(llm, "_route_errors_logged", set())
    monkeypatch.setattr(llm_lanes, "_ARBITER", llm_lanes.Arbiter())
    monkeypatch.setattr(llm_lanes, "_MODEL_ARBITERS", {})
    monkeypatch.setattr(llm_lanes, "_slots_cache", {})
    monkeypatch.setattr(asr, "_warned", set())
    for name in llm.TASK_ENV.values():
        monkeypatch.setattr(config, name, "")
    for name in ("LOCAL_ASR_LANGUAGE", "LOCAL_ASR_TIMEOUT_S", "CURATED_VIDEO_AUDIO_MAX_S",
                 "CURATED_VIDEO_AUDIO_SILENCE_DBFS", "LLM_MODEL_SLOTS"):  # fmt: skip
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def litellm(monkeypatch):
    fake = FakeLiteLLM()
    fake.routes["/v1/models"] = (200, {"data": [{"id": m} for m in (PROD, ASR)]})
    fake.routes[SPEECH] = (200, VERBOSE)
    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", fake.url + "/v1")
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL", PROD)
    monkeypatch.setattr(config, "LOCAL_LLM_API_KEY", KEY)
    yield fake
    fake.close()


def asr_on(monkeypatch, alias: str = ASR) -> dict:
    """Set LOCAL_LLM_MODEL_ASR and run the #1162 model-list check."""
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL_ASR", alias)
    return llm.validate_routes()


def posts(fake) -> list[tuple[dict, bytes]]:
    return [(h, b) for m, p, h, b in fake.requests if m == "POST" and p == SPEECH]


def multipart(headers: dict, body: bytes) -> dict[str, bytes]:
    ctype = next(v for k, v in headers.items() if k.lower() == "content-type")
    boundary = ctype.split("boundary=", 1)[1].strip('"').encode()
    fields = {}
    for chunk in body.split(b"--" + boundary)[1:-1]:
        head, _, content = chunk[2:-2].partition(b"\r\n\r\n")
        name = re.search(rb'name="([^"]+)"', head).group(1).decode()
        fields[name] = content
    return fields


def encode(path: Path, *, seconds: float = 3.0, amp: float = 0.3, audio: bool = True,
           video_stream: bool = True) -> bytes:  # fmt: skip
    """A synthetic QuickTime file: flat colour frames and a 440 Hz tone
    (``amp`` 0 = digital silence), an invented creation time (mvhd)."""
    av = pytest.importorskip("av")
    rate = 22_050
    with av.open(str(path), mode="w", format="mov") as out:
        out.metadata["creation_time"] = f"{REC_ISO}T08:15:00.000000Z"
        if video_stream:
            vs = out.add_stream("mpeg4", rate=10)
            vs.width, vs.height, vs.pix_fmt = 64, 48, "yuv420p"
        if audio:
            aus = out.add_stream("aac", rate=rate)
            aus.layout = "mono"
            n, t = 1024, 0
            while t < seconds * rate:
                frame = av.AudioFrame(format="fltp", layout="mono", samples=n)
                tone = array("f", [amp * math.sin(2 * math.pi * 440 * (t + i) / rate)
                                   for i in range(n)])  # fmt: skip
                frame.planes[0].update(tone.tobytes())
                frame.sample_rate, frame.pts, frame.time_base = rate, t, Fraction(1, rate)
                for packet in aus.encode(frame):
                    out.mux(packet)
                t += n
            for packet in aus.encode():
                out.mux(packet)
        if video_stream:
            for i in range(int(seconds * 10)):
                frame = av.VideoFrame(64, 48, "rgb24")
                frame.planes[0].update(bytes([(i * 9) % 256, 90, 40]) * (64 * 48))
                for packet in vs.encode(frame.reformat(format="yuv420p")):
                    out.mux(packet)
            for packet in vs.encode():
                out.mux(packet)
    return path.read_bytes()


def _body(sidecar_text: str) -> str:
    """The sidecar after its front matter."""
    return sidecar_text.partition("\n---\n")[2]


def read(data: bytes):
    fh = io.BytesIO(data)
    return fh, video.read_container(fh, "clip.mov")


# ── off by default: byte for byte as before ─────────────────────────────

# made by origin/main's curated/video.py (before #1353) for the same input
GOLDEN_FRONT = {
    "kind": "video", "frames": 2, "duration_s": 12.0, "resolution": "1920x1080",
    "doc_date_source": "file_name", "audio_transcript": "asr_unavailable",
    "frames_not_described": [2],
}  # fmt: skip
GOLDEN_BODY = (
    "## Video summary\n\n- Duration: 12.0 s\n- Resolution: 1920 x 1080\n"
    "- Recorded: 2031-12-02 (from the file name)\n"
    "- Frames described by the local model: 1 of 2\n"
    "- Audio: not transcribed (no local speech-to-text yet)\n\n## Frames\n\n"
    "### 00:01\n\nCvik.\n\n### 00:06\n\n(this frame could not be decoded)\n"
)


def _golden_extraction(**kw):
    info = video.ContainerInfo(duration_s=12.0, width=1920, height=1080)
    frames = [video.Frame(1.5, description="Cvik."), video.Frame(6.0, error="decode_failed")]
    return video.VideoExtraction(info=info, frames=frames, date_source="file_name",
                                 doc_date="2031-12-02", **kw)  # fmt: skip


def test_env_off_sidecar_is_byte_identical_to_before():
    ex = _golden_extraction()
    ex.set_audio(video.transcribe_audio(io.BytesIO(b"")))
    assert ex.front_matter() == GOLDEN_FRONT
    assert list(ex.front_matter()) == list(GOLDEN_FRONT)
    assert ex.text == GOLDEN_BODY


def test_env_off_decodes_nothing_and_sends_nothing(litellm, monkeypatch, tmp_path):
    data = encode(tmp_path / "a.mov")
    monkeypatch.setattr(video, "decode_audio", MagicMock(side_effect=AssertionError("decoded")))
    assert llm.validate_routes() == {}  # nothing configured: not even the model list
    fh, info = read(data)
    reading = video.transcribe_audio(fh, info)
    assert reading.state == "asr_unavailable" and reading.engine is None
    assert asr.state() == "off" and litellm.requests == []


def test_env_off_run_files_the_video_as_before(litellm):
    d = _drive()
    # no recording time in the container: dated by the file name, no recorded_at
    d.add("20311202_IMG_0001.MOV", d.folder[INBOX], container(qt_date=None, created=0))
    r = _run(d)
    assert r.status == "ok", r.message
    side = _sidecar(d, FOLDER, f"{FILED}.md")
    front = side.partition("\n---\n")[0]
    keys = [line.partition(":")[0] for line in front.splitlines()[1:]]
    video_keys = keys[keys.index("kind") : keys.index("audio_transcript") + 1]
    assert video_keys == ["kind", "frames", "duration_s", "resolution", "doc_date_source",
                          "audio_transcript"]  # fmt: skip
    assert 'audio_transcript: "asr_unavailable"' in side and "audio_engine" not in side
    assert "## Audio transcript" not in side and "recorded_at" not in side
    assert "- Audio: not transcribed (no local speech-to-text yet)" in side
    assert litellm.requests == []


# ── the switch: validated alias only, never a fallback ───────────────────


def test_an_alias_the_model_list_confirms_turns_it_on(litellm, monkeypatch):
    assert asr_on(monkeypatch) == {"asr": ASR}
    assert asr.alias() == ASR and asr.state() == "ready"
    assert [p for m, p, _h, _b in litellm.requests] == ["/v1/models"]  # never a completion


def test_an_alias_not_in_the_model_list_stays_off(litellm, monkeypatch, caplog, tmp_path):
    caplog.set_level(logging.ERROR, logger="oncofiles.curated.llm")
    assert asr_on(monkeypatch, "invented/not-listed") == {}
    assert asr.alias() is None and asr.state() == "unchecked"
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and "task=asr" in errors[0]
    asr_on(monkeypatch, "invented/not-listed")  # a second check logs nothing new
    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1
    fh, info = read(encode(tmp_path / "a.mov"))
    assert video.transcribe_audio(fh, info).state == "asr_unavailable"
    assert posts(litellm) == []


def test_a_configured_but_unchecked_alias_is_off(monkeypatch):
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL", PROD)
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL_ASR", ASR)
    assert llm.configured_routes() == {"asr": ASR}
    assert asr.alias() is None and asr.state() == "unchecked"
    with pytest.raises(asr.ASRError) as exc:
        asr.transcribe(b"RIFF")
    assert exc.value.code == "asr_unavailable"


def test_the_production_model_is_never_the_asr_model(litellm, monkeypatch, caplog):
    caplog.set_level(logging.ERROR, logger="oncofiles.curated.llm")
    assert asr_on(monkeypatch, PROD) == {}
    assert asr.alias() is None and "stays off" in caplog.text
    assert llm.model_for("video_audio") == PROD  # the resolver; asr.py never uses it


def test_speech_to_text_is_never_a_chat_completion(litellm, monkeypatch):
    asr_on(monkeypatch)
    with pytest.raises(ValueError):
        llm.chat("S.", "U.", caller="video_audio")
    assert [p for _m, p, _h, _b in litellm.requests] == ["/v1/models"]


def test_the_caller_and_task_are_registered():
    assert "video_audio" in llm.CALLERS and llm.CALLER_TASKS["video_audio"] == "asr"
    assert llm.TASK_ENV["asr"] == "LOCAL_LLM_MODEL_ASR" and "asr" in llm.NO_FALLBACK_TASKS


def test_the_host_check_refuses_a_public_host(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", "https://asr.example.com/v1")
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL", PROD)
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL_ASR", ASR)
    with pytest.raises(llm.LocalLLMHostRefusedError):
        llm.validate_routes()  # the model list is never asked of a public host
    assert asr.alias() is None
    llm.install_routes({"asr": ASR})  # even a route installed by hand sends nothing
    with pytest.raises(asr.ASRError) as exc:
        asr.transcribe(b"RIFF")
    assert exc.value.code == "host_refused"
    fh, info = read(encode(tmp_path / "a.mov"))
    reading = video.transcribe_audio(fh, info)
    assert reading.state == "failed:host_refused" and reading.engine is None


# ── on: decode, silence, request, answer ─────────────────────────────────


def test_silence_is_no_speech_and_sends_nothing(litellm, monkeypatch, tmp_path):
    asr_on(monkeypatch)
    fh, info = read(encode(tmp_path / "quiet.mov", amp=0.0))
    reading = video.transcribe_audio(fh, info)
    assert reading.state == "no_speech_audio" and reading.engine is None
    assert posts(litellm) == []
    ex = video.VideoExtraction(info=info)
    ex.set_audio(reading)
    assert ex.front_matter()["audio_transcript"] == "no_speech_audio"
    assert "- Audio: no speech heard" in ex.text and "## Audio transcript" not in ex.text


def test_a_video_without_audio_is_no_audio(litellm, monkeypatch, tmp_path):
    asr_on(monkeypatch)
    fh, info = read(encode(tmp_path / "mute.mov", audio=False))
    reading = video.transcribe_audio(fh, info)
    assert reading.state == "no_audio" and posts(litellm) == []
    ex = video.VideoExtraction(info=info)
    ex.set_audio(reading)
    assert "- Audio: the video has no audio track" in ex.text


def test_speech_is_sent_once_as_wav_and_rendered(litellm, monkeypatch, tmp_path):
    asr_on(monkeypatch)
    seen = []
    real_post = httpx.Client.post

    def spy_post(self, url, *a, **kw):
        seen.append(llm_lanes.status(model=ASR)["active"].get(llm_lanes.BACKGROUND))
        return real_post(self, url, *a, **kw)

    monkeypatch.setattr(httpx.Client, "post", spy_post)
    fh, info = read(encode(tmp_path / "speech.mov", seconds=2.0))
    reading = video.transcribe_audio(fh, info)
    assert reading.state == "done" and reading.engine == f"local:{ASR}"
    assert seen == [1]  # one background slot of the ASR model's own lane, held while sent
    assert llm_lanes.status(model=ASR)["active"].get(llm_lanes.BACKGROUND, 0) == 0
    [(headers, body)] = posts(litellm)
    auth = next(v for k, v in headers.items() if k.lower() == "authorization")
    assert auth == f"Bearer {KEY}"
    fields = multipart(headers, body)
    assert set(fields) == {"model", "response_format", "file"}  # no language: auto-detect
    assert fields["model"] == ASR.encode() and fields["response_format"] == b"verbose_json"
    with wave.open(io.BytesIO(fields["file"])) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 16_000)
        assert 1.8 <= w.getnframes() / 16_000 <= 2.2
    assert [(s.start, s.text) for s in reading.segments] == [
        (0.2, "Ľahnite si na podložku."), (65.0, "Desaťkrát zopakujte, potom pauza.")]  # fmt: skip
    ex = video.VideoExtraction(info=info, recorded=video.recorded_at(info, TODAY))
    ex.set_audio(reading)
    front = ex.front_matter()
    assert front["audio_transcript"] == "done" and front["audio_engine"] == f"local:{ASR}"
    assert front["audio_segments"] == 2 and front["audio_language"] == "slovak"
    assert front["recorded_at"] == f"{REC_ISO}T08:15:00+00:00"
    assert front["recorded_at_source"] == "mvhd_utc"
    text = ex.text
    assert "- Audio: transcribed by the local speech-to-text model (2 segments, unverified)" in text
    assert text.endswith(
        "## Audio transcript\n\n" + video.AUDIO_NOTE + "\n\n"
        "[00:00] Ľahnite si na podložku.\n[01:05] Desaťkrát zopakujte, potom pauza.\n"
    )


def test_the_language_env_is_sent_only_when_it_is_a_code(litellm, monkeypatch, tmp_path):
    asr_on(monkeypatch)
    data = encode(tmp_path / "speech.mov", seconds=1.5)
    monkeypatch.setenv("LOCAL_ASR_LANGUAGE", "sk")
    video.transcribe_audio(*read(data))
    monkeypatch.setenv("LOCAL_ASR_LANGUAGE", "slovak; rm")
    video.transcribe_audio(*read(data))
    first, second = (multipart(h, b) for h, b in posts(litellm))
    assert first["language"] == b"sk" and "language" not in second


def test_a_long_clip_is_cut_and_flagged(litellm, monkeypatch, tmp_path):
    asr_on(monkeypatch)
    monkeypatch.setenv("CURATED_VIDEO_AUDIO_MAX_S", "1")
    fh, info = read(encode(tmp_path / "long.mov", seconds=3.0))
    reading = video.transcribe_audio(fh, info)
    assert reading.truncated == "max_duration" and reading.seconds == 1.0
    [(headers, body)] = posts(litellm)
    with wave.open(io.BytesIO(multipart(headers, body)["file"])) as w:
        assert w.getnframes() == 16_000
    ex = video.VideoExtraction(info=info)
    ex.set_audio(reading)
    assert ex.front_matter()["audio_truncated"] == "max_duration"
    assert ex.front_matter()["audio_transcribed_s"] == 1.0
    assert "; only the first 1 s" in ex.text
    assert "(only the first 1 s of the audio were transcribed)" in ex.text


@pytest.mark.parametrize(
    ("route", "code"),
    [((503, {"error": "busy"}), "http_503"), ((200, b"not json"), "bad_payload"),
     ((200, ["a list"]), "bad_payload"), ((404, {"error": "no model"}), "http_404")],
)  # fmt: skip
def test_a_failed_request_is_a_failed_state(litellm, monkeypatch, tmp_path, route, code):
    asr_on(monkeypatch)
    litellm.routes[SPEECH] = route
    fh, info = read(encode(tmp_path / "speech.mov", seconds=1.5))
    reading = video.transcribe_audio(fh, info)
    assert reading.state == f"failed:{code}" and reading.engine == f"local:{ASR}"
    ex = video.VideoExtraction(info=info)
    ex.set_audio(reading)
    assert f"local speech-to-text failed: {code}" in ex.text
    assert "## Audio transcript" not in ex.text


def test_an_empty_answer_is_no_speech(litellm, monkeypatch, tmp_path):
    asr_on(monkeypatch)
    litellm.routes[SPEECH] = (200, {"text": "", "segments": []})
    reading = video.transcribe_audio(*read(encode(tmp_path / "s.mov", seconds=1.5)))
    assert reading.state == "no_speech_audio" and reading.engine == f"local:{ASR}"


def test_parse_keeps_only_clean_bounded_segments():
    t = asr.parse({"text": " Len text bez segmentov "})
    assert [(s.start, s.end, s.text) for s in t.segments] == [(0.0, None, "Len text bez segmentov")]
    bad_end = asr.parse({"segments": [{"start": 4.0, "end": 1.0, "text": "raz dva tri"}]})
    assert bad_end.segments[0].end is None
    with pytest.raises(asr.ASRError):
        asr.parse("text")
    long = asr.parse({"segments": [{"start": 0, "text": "slovo " * 1000}]})
    assert len(long.segments[0].text) == asr.SEGMENT_MAX_CHARS


# What Whisper answers for a silent clip (infra measurement 2026-12-11): one
# segment, one word, no_speech_prob 0.0. It must never become a transcript.
SILENT_HALLUCINATION = {
    "task": "transcribe", "language": "sk", "duration": 4.0, "text": " Ďakujem.",
    "segments": [{"id": 0, "start": 0.0, "end": 2.0, "text": " Ďakujem.",
                  "avg_logprob": -0.31, "no_speech_prob": 0.0}],
}  # fmt: skip


def test_the_hallucination_filter_constants():
    assert asr.MIN_AVG_LOGPROB == -0.6 and asr.MAX_DROPPED_WORDS == 2


def test_a_silent_clip_hallucination_is_dropped():
    assert asr.parse(SILENT_HALLUCINATION).segments == []
    assert asr.parse({"text": "Ďakujem pekne."}).segments == []  # two words, text-only answer
    kept = asr.parse({"segments": [
        {"start": 0.0, "text": "Nohy pokrčte v kolenách.", "avg_logprob": -0.59,
         "no_speech_prob": 0.99},  # no_speech_prob is never read
        {"start": 3.0, "text": "Ruky položte vedľa tela.", "avg_logprob": -0.61},
        {"start": 6.0, "text": "Dýchajte pomaly a zhlboka."},  # no avg_logprob: words decide
    ]})  # fmt: skip
    assert [s.start for s in kept.segments] == [0.0, 6.0]


def test_a_hallucinated_answer_is_no_speech(litellm, monkeypatch, tmp_path):
    asr_on(monkeypatch)
    litellm.routes[SPEECH] = (200, SILENT_HALLUCINATION)
    reading = video.transcribe_audio(*read(encode(tmp_path / "s.mov", seconds=1.5)))
    assert reading.state == "no_speech_audio" and reading.segments == []


def test_a_wav_over_the_endpoint_limit_is_never_sent(litellm, monkeypatch):
    asr_on(monkeypatch)
    monkeypatch.setattr(asr, "MAX_WAV_BYTES", 100)
    with pytest.raises(asr.ASRError) as exc:
        asr.transcribe(b"R" * 101)
    assert exc.value.code == "audio_too_large" and posts(litellm) == []
    monkeypatch.setenv("CURATED_VIDEO_AUDIO_MAX_S", "99999")
    assert video.audio_max_s() == video.HARD_AUDIO_MAX_S
    assert video.HARD_AUDIO_MAX_S * 16_000 * 2 < 64 << 20


def test_logs_carry_codes_only(litellm, monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="oncofiles")
    asr_on(monkeypatch)
    video.transcribe_audio(*read(encode(tmp_path / "speech.mov", seconds=1.5)))
    text = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("oncofiles"))
    assert "local asr call: status=ok" in text
    assert "podložku" not in text and "Desaťkrát" not in text and KEY not in text
    assert litellm.url not in text


def test_loudness_is_measured_locally():
    silence = bytes(32_000)
    tone = array("h", [int(8000 * math.sin(i / 5)) for i in range(16_000)]).tobytes()
    assert video.loudest_dbfs(silence) == video.SILENCE_FLOOR_DBFS
    assert video.loudest_dbfs(b"") == video.SILENCE_FLOOR_DBFS
    assert -20 < video.loudest_dbfs(silence + tone) < -10  # the loudest window counts


# ── recorded_at ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("qt", "expected"),
    [
        ("2031-12-02T09:15:30+0100", "2031-12-02T09:15:30+01:00"),
        ("2031-12-02T09:15:30-05:30", "2031-12-02T09:15:30-05:30"),
        ("2031-12-02T09:15Z", "2031-12-02T09:15:00+00:00"),
        ("2031-12-02T09:15:30.250+0100", "2031-12-02T09:15:30+01:00"),
    ],
)
def test_recorded_at_keeps_the_device_offset(qt, expected):
    info = video.ContainerInfo(qt_creationdate=qt, mvhd_created=MVHD_AT)
    assert video.recorded_at(info, TODAY) == (expected, "quicktime_creationdate")


def test_recorded_at_falls_back_to_mvhd_in_utc_and_is_none_when_unknown():
    mvhd = datetime.fromisoformat(f"{REC_ISO}T08:15:00.123+00:00")
    info = video.ContainerInfo(qt_creationdate="garbage", mvhd_created=mvhd)
    assert video.recorded_at(info, TODAY) == ("2031-12-02T08:15:00+00:00", "mvhd_utc")
    assert video.recorded_at(video.ContainerInfo(), TODAY) is None
    assert video.recorded_at(None, TODAY) is None
    future = (datetime.now(UTC) + timedelta(days=40)).strftime("%Y-%m-%dT%H:%M:%S+0000")
    assert video.recorded_at(video.ContainerInfo(qt_creationdate=future), date.today()) is None
    old = video.ContainerInfo(mvhd_created=datetime(1999, 5, 1, tzinfo=UTC))
    assert video.recorded_at(old, TODAY) is None
    bad_offset = video.ContainerInfo(qt_creationdate="2031-12-02T09:15:30+2500")
    assert video.recorded_at(bad_offset, TODAY) is None


def test_a_filed_video_carries_recorded_at():
    d = _drive()
    d.add("IMG_0001.MOV", d.folder[INBOX], container())  # QuickTime date with +0100
    assert _run(d).status == "ok"
    side = _sidecar(d, FOLDER, f"{FILED}.md")
    assert f'recorded_at: "{REC_ISO}T09:15:30+01:00"' in side
    assert 'recorded_at_source: "quicktime_creationdate"' in side


# ── the runner ───────────────────────────────────────────────────────────


class Audio:
    def __init__(self, *readings):
        self.readings, self.calls = list(readings), 0

    def __call__(self, fh, info):
        self.calls += 1
        assert fh.read(4)  # the video's bytes are in the temp file
        return self.readings.pop(0)


def _done(n: int = 2) -> video.AudioReading:
    segs = [asr.Segment(float(i * 30), None, f"Pokyn {i}.") for i in range(n)]
    return video.AudioReading(state="done", segments=segs, engine=f"local:{ASR}",
                              language="sk", seconds=12.0)  # fmt: skip


def _run_audio(d, audio, **opts):
    from oncofiles.curated.runner import RunOptions, run_curated
    from tests.test_curated_runner import fake_extract
    from tests.test_video_document_type import NOW

    def no_model(contract, text):
        raise AssertionError("a video never asks the classifier")

    o = RunOptions(now=NOW, run_id="video-audio-test", **{"dry_run": False, **opts})
    return run_curated(d, d.root, o, extract_fn=fake_extract, propose_fn=no_model,
                       video_describe_fn=Describe(), video_audio_fn=audio)  # fmt: skip


def test_the_run_files_the_transcript_with_the_video():
    d = _drive()
    d.add("IMG_0001.MOV", d.folder[INBOX], container())
    audio = Audio(_done())
    r = _run_audio(d, audio)
    assert r.status == "ok", r.message and audio.calls == 1
    side = _sidecar(d, FOLDER, f"{FILED}.md")
    assert 'audio_transcript: "done"' in side and f'audio_engine: "local:{ASR}"' in side
    assert side.endswith("[00:00] Pokyn 0.\n[00:30] Pokyn 1.\n")
    assert "review_needed: false" in side


def test_a_preview_never_asks_for_the_audio():
    d = _drive()
    d.add("IMG_0001.MOV", d.folder[INBOX], container())
    audio = Audio()
    r = _run_audio(d, audio, dry_run=True)
    assert [x["result"] for x in r.documents] == ["filed"] and audio.calls == 0


def test_an_unusable_endpoint_is_asked_once_per_run():
    d = _drive()
    d.add("IMG_0001.MOV", d.folder[INBOX], container())
    d.add("IMG_0002.MOV", d.folder[INBOX], container(qt_date="2031-12-03T10:00:00+0100"))
    audio = Audio(video.AudioReading(state="failed:unreachable", engine=f"local:{ASR}"))
    r = _run_audio(d, audio)
    assert r.status == "ok" and audio.calls == 1  # the second video is not asked again
    assert [x["result"] for x in r.documents] == ["filed", "filed"]  # audio never holds a filing
    sides = [d.items[k]["content"].decode() for k, v in d.items.items()
             if v["name"].endswith(".mov.md")]  # fmt: skip
    assert len(sides) == 2
    assert all('audio_transcript: "failed:unreachable"' in s for s in sides)


def test_a_crashing_audio_reader_never_stops_a_filing():
    d = _drive()
    d.add("IMG_0001.MOV", d.folder[INBOX], container())

    def boom(fh, info):
        raise RuntimeError("synthetic")

    r = _run_audio(d, boom)
    assert r.status == "ok" and r.documents[0]["result"] == "filed"
    assert 'audio_transcript: "failed:error"' in _sidecar(d, FOLDER, f"{FILED}.md")


# ── the sidecar edit of an already filed video ──────────────────────────


def _filed_sidecar(**container_kw) -> str:
    d = _drive()
    d.add("IMG_0001.MOV", d.folder[INBOX], container(**container_kw))
    assert _run(d).status == "ok"
    return _sidecar(d, FOLDER, f"{FILED}.md")


def test_plan_changes_only_the_audio_keys_line_and_section():
    old = _filed_sidecar()
    reading = _done()
    new = video_audio.plan(old, reading)
    old_lines, new_lines = old.split("\n"), new.split("\n")
    removed = [line for line in old_lines if line not in new_lines]
    assert removed == ['audio_transcript: "asr_unavailable"',
                       "- Audio: not transcribed (no local speech-to-text yet)"]  # fmt: skip
    added = [line for line in new_lines if line not in old_lines]
    assert added[:5] == ['audio_transcript: "done"', f'audio_engine: "local:{ASR}"',
                         "audio_segments: 2", 'audio_language: "sk"',
                         video.audio_line(reading)]  # fmt: skip
    assert new.endswith("\n\n" + video.audio_section(reading))
    # the body is exactly what a fresh run with the same reading writes
    fresh_body = _body(new)
    assert video.AUDIO_HEADING in fresh_body and fresh_body.count(video.AUDIO_HEADING) == 1


def test_plan_body_equals_a_fresh_render():
    old = _filed_sidecar()
    d = _drive()
    d.add("IMG_0001.MOV", d.folder[INBOX], container())
    assert _run_audio(d, Audio(_done())).status == "ok"
    fresh = _sidecar(d, FOLDER, f"{FILED}.md")
    assert _body(video_audio.plan(old, _done())) == _body(fresh)


def test_plan_adds_recorded_at_only_when_missing():
    old = _filed_sidecar()  # recorded_at present (QuickTime date)
    new = video_audio.plan(old, _done(), recorded=("2031-01-01T00:00:00+00:00", "mvhd_utc"))
    assert new.count("recorded_at:") == 1 and "2031-01-01T00:00:00" not in new
    legacy = re.sub(r"^recorded_at(_source)?: .*\n", "", old, flags=re.M)  # pre-#1353 sidecar
    new = video_audio.plan(legacy, _done(), recorded=(f"{REC_ISO}T09:15:30+01:00",
                                                      "quicktime_creationdate"))  # fmt: skip
    assert f'recorded_at: "{REC_ISO}T09:15:30+01:00"' in new


def test_plan_refusals():
    old = _filed_sidecar()
    with pytest.raises(video_audio.AudioRefusedError) as exc:
        video_audio.plan(video_audio.plan(old, _done()), _done())
    assert exc.value.code == "audio_already_read"
    with pytest.raises(video_audio.AudioRefusedError) as exc:
        video_audio.plan(old, video.AudioReading(state="failed:timeout"))
    assert exc.value.code == "not_writable"
    with pytest.raises(video_audio.AudioRefusedError) as exc:
        video_audio.plan(old.replace('kind: "video"', 'kind: "scan"'), _done())
    assert exc.value.code == "not_a_video_sidecar"
    two_lines = old.replace("## Frames", "- Audio: planted\n\n## Frames")
    assert video_audio.refusal(two_lines) == "body_unexpected"
    assert video_audio.refusal("no front matter") == "no_front_matter"
    failed = old.replace('"asr_unavailable"', '"failed:timeout"')
    assert video_audio.refusal(failed) == "audio_already_read"
    assert video_audio.refusal(failed, explicit=True) is None  # a listed failure may be retried
    new = video_audio.plan(failed, video.AudioReading(state="no_speech_audio"), explicit=True)
    assert 'audio_transcript: "no_speech_audio"' in new


def test_the_requeue_module_writes_only_through_update_text():
    tree = ast.parse((SRC / "curated" / "video_audio.py").read_text(encoding="utf-8"))
    attrs = {n.func.attr for n in ast.walk(tree)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}  # fmt: skip
    writes = {"create_text", "move_rename", "upload_original", "create_folder", "trash_canary",
              "upload", "update", "trash_file", "rename_file", "move_file"}  # fmt: skip
    assert attrs & writes == set()
    assert "update_text" in attrs and "contract_writes" not in attrs


def test_only_the_asr_module_sends_audio():
    hits = {str(p.relative_to(SRC)) for p in SRC.rglob("*.py")
            if "audio/transcriptions" in p.read_text(encoding="utf-8")}  # fmt: skip
    assert hits == {"curated/asr.py"}
    src = (SRC / "curated" / "asr.py").read_text(encoding="utf-8")
    assert "require_private_base_url()" in src and "llm_lanes.slot(" in src


# ── the operator tool ───────────────────────────────────────────────────


@pytest.fixture
def filed_env(tmp_path):
    """A real (synthetic) video filed by a run with speech-to-text off, and
    the patient's Drive client patched to the fake Drive."""
    d = _drive()
    data = encode(tmp_path / "speech.mov", seconds=2.0)
    src = d.add("IMG_0001.MOV", d.folder[INBOX], data)
    assert _run(d).status == "ok"
    d.writes.clear()  # the filing run's own writes
    gdrive = MagicMock()
    with (
        patch("oncofiles.server._create_patient_clients",
              AsyncMock(return_value=(gdrive, None, None, d.root))),
        patch("oncofiles.curated.drive_ops.DriveOps", lambda _own: d),
    ):  # fmt: skip
        yield d, src, data


async def test_the_tool_reads_the_audio_and_rewrites_only_the_sidecar(
    db, litellm, monkeypatch, filed_env
):
    d, src, data = filed_env
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    doc = await db.get_document_by_gdrive_id(src, patient_id=PRIMARY_TEST_UUID)
    assert doc.category == DocumentCategory.VIDEO
    side_id = d.find(d.folder[FOLDER], f"{FILED}.md")
    old = d.items[side_id]["content"].decode()

    off = await tool.video_audio_for(db, PRIMARY_TEST_UUID, dry_run=False)
    assert off == {"error": "asr_unavailable", "asr": "off"}
    asr_on(monkeypatch)
    dry = await tool.video_audio_for(db, PRIMARY_TEST_UUID)
    assert dry["documents"] == [{"document_id": doc.id, "audio_transcript": "asr_unavailable",
                                 "result": "would_read"}]  # fmt: skip
    assert dry["asr"] == "ready" and posts(litellm) == [] and d.writes == []

    started = await tool.video_audio_for(db, PRIMARY_TEST_UUID, dry_run=False,
                                         caller_hash="hash-1353")  # fmt: skip
    assert started["kind"] == "video_audio" and started["state"] == "running"
    assert tool.run_active()  # CI deploys wait for it
    assert (await tool.video_audio_for(db, PRIMARY_TEST_UUID))["error"].startswith("busy")
    await tool._reocr_jobs[PRIMARY_TEST_UUID]["task"]
    job = tool._reocr_jobs[PRIMARY_TEST_UUID]
    assert job["state"] == "done", job
    [entry] = job["report"]["documents"]
    assert entry == {"document_id": doc.id, "audio_transcript": "done",
                     "audio_transcript_before": "asr_unavailable",
                     "state": "done", "result": "updated", "segments": 2}  # fmt: skip
    assert d.writes == [("update", f"{FILED}.md")]  # the sidecar only
    assert d.items[src]["content"] == data  # the original is never touched
    new = d.items[side_id]["content"].decode()
    assert new == video_audio.plan(old, video.transcribe_audio(*read(data)))
    assert len(posts(litellm)) == 2  # the job's request and the check above

    doc = await db.get_document_by_gdrive_id(src, patient_id=PRIMARY_TEST_UUID)
    assert doc.structured_metadata and '"audio_transcript": "done"' in doc.structured_metadata
    pages = await db.get_ocr_pages(doc.id, patient_id=PRIMARY_TEST_UUID)
    assert any("[01:05] Desaťkrát zopakujte, potom pauza." in p["extracted_text"] for p in pages)

    rows = await db.search_activity_log(ActivityLogQuery(patient_id=PRIMARY_TEST_UUID, limit=50))
    [row] = [r for r in rows if r.tool_name == "curated_video_audio"]
    assert json.loads(row.input_summary)["caller_email_hash"] == "hash-1353"
    assert json.loads(row.output_summary)["updated"] == [doc.id]
    assert FILED not in row.input_summary + row.output_summary
    assert "Desaťkrát" not in row.input_summary + row.output_summary

    again = await tool.video_audio_for(db, PRIMARY_TEST_UUID)
    assert again["documents"] == [] and again["skipped"] == {"audio_already_read": 1}


async def test_the_tool_writes_nothing_when_the_request_fails(db, litellm, monkeypatch, filed_env):
    d, src, _data = filed_env
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    doc = await db.get_document_by_gdrive_id(src, patient_id=PRIMARY_TEST_UUID)
    asr_on(monkeypatch)
    litellm.routes[SPEECH] = (503, {"error": "busy"})
    await tool.video_audio_for(db, PRIMARY_TEST_UUID, [doc.id], dry_run=False)
    await tool._reocr_jobs[PRIMARY_TEST_UUID]["task"]
    report = tool._reocr_jobs[PRIMARY_TEST_UUID]["report"]
    assert report["documents"][0]["result"] == "failed" and report["stopped"] == "http_503"
    # the reading's state, never the pre-run sidecar value (nothing was written)
    assert report["documents"][0]["audio_transcript"] == "failed:http_503"
    assert report["documents"][0]["audio_transcript_before"] == "asr_unavailable"
    assert d.writes == [] and "index" not in report


async def test_the_report_entry_carries_the_state_written_not_the_old_one(
    db, litellm, monkeypatch, tmp_path
):
    """Production finding: every entry of a real run said ``asr_unavailable``
    (the candidate's pre-run sidecar value) although the sidecars were
    rewritten to ``done`` / ``no_speech_audio``."""
    d = _drive()
    speech = d.add("IMG_0001.MOV", d.folder[INBOX], encode(tmp_path / "speech.mov", seconds=2.0))
    quiet = d.add("IMG_0002.MOV", d.folder[INBOX],
                  encode(tmp_path / "quiet.mov", seconds=2.0, amp=0.0))  # fmt: skip
    assert _run(d).status == "ok"
    with (
        patch("oncofiles.server._create_patient_clients",
              AsyncMock(return_value=(MagicMock(), None, None, d.root))),
        patch("oncofiles.curated.drive_ops.DriveOps", lambda _own: d),
    ):  # fmt: skip
        await tool.index_patient(db, PRIMARY_TEST_UUID)
        ids = {}
        for name, file_id in (("speech", speech), ("quiet", quiet)):
            doc = await db.get_document_by_gdrive_id(file_id, patient_id=PRIMARY_TEST_UUID)
            assert doc.category == DocumentCategory.VIDEO
            ids[doc.id] = name
        asr_on(monkeypatch)
        await tool.video_audio_for(db, PRIMARY_TEST_UUID, sorted(ids), dry_run=False)
        await tool._reocr_jobs[PRIMARY_TEST_UUID]["task"]
    job = tool._reocr_jobs[PRIMARY_TEST_UUID]
    assert job["state"] == "done", job
    by_name = {ids[e["document_id"]]: e for e in job["report"]["documents"]}
    assert by_name["speech"]["result"] == "updated"
    assert by_name["speech"]["audio_transcript"] == "done"
    assert by_name["quiet"]["result"] == "updated"
    assert by_name["quiet"]["audio_transcript"] == "no_speech_audio"
    for entry in by_name.values():
        assert entry["audio_transcript_before"] == "asr_unavailable"
        assert entry["audio_transcript"] == entry["state"]
    # the entry equals what the re-indexed sidecar now says
    for file_id, name in ((speech, "speech"), (quiet, "quiet")):
        doc = await db.get_document_by_gdrive_id(file_id, patient_id=PRIMARY_TEST_UUID)
        stored = f'"audio_transcript": "{by_name[name]["audio_transcript"]}"'
        assert stored in doc.structured_metadata


async def test_the_tool_refuses_foreign_or_unsuitable_ids(db, litellm, monkeypatch, filed_env):
    asr_on(monkeypatch)
    out = await tool.video_audio_for(db, PRIMARY_TEST_UUID, [987654])
    assert out["documents"] == [{"document_id": 987654, "result": "refused", "code": "not_found"}]
    many = await tool.video_audio_for(db, PRIMARY_TEST_UUID, list(range(1, 13)))
    assert (many["error"], many["max"]) == ("too_many", tool.VIDEO_AUDIO_MAX_DOCS)


async def test_the_mcp_tool_is_admin_only_and_needs_a_slug(monkeypatch):
    ctx = MagicMock()
    with patch("oncofiles.tools._helpers._require_admin_or_raise",
               side_effect=ValueError("admin only")):  # fmt: skip
        out = json.loads(await tool.curated_video_audio(ctx, "jana"))
    assert out == {"error": "forbidden"}
    with patch("oncofiles.tools._helpers._require_admin_or_raise"):
        out = json.loads(await tool.curated_video_audio(ctx, " "))
    assert out == {"error": "patient_slug_required"}


def test_the_tool_is_an_operator_tool():
    assert "curated_video_audio" in tool_surface.OPERATOR_TOOLS
    assert "curated_video_audio" not in tool_surface.USER_TOOLS
    assert "video_audio" not in tool._NO_WRITE_KINDS  # it writes: CI waits, runs are blocked

"""Local speech-to-text for a curated video's own audio (#1353 phase 5).

* **Off by default.** Only when the runtime env ``LOCAL_LLM_MODEL_ASR`` names a
  LiteLLM alias AND the #1162 startup check found that alias in the LiteLLM
  model list (``llm.validate_routes``: one GET of ``/models``, never a
  completion) is anything transcribed (``alias``). An alias the list does not
  name logs one ERROR and stays off (fail closed). There is no fallback: never
  ``LOCAL_LLM_MODEL`` (a chat model) and never a cloud service.
* **Request:** the OpenAI-compatible multipart ``POST
  {LOCAL_LLM_BASE_URL}/audio/transcriptions`` (``model``, ``file`` = a 16 kHz
  mono 16-bit WAV made in memory by ``video.decode_audio``,
  ``response_format=verbose_json``, and ``language`` only when
  ``LOCAL_ASR_LANGUAGE`` names one, else the model detects it), with
  ``LOCAL_LLM_API_KEY``, after the same #925 private-host check as every model
  call, within ``LOCAL_ASR_TIMEOUT_S``. The call holds one BACKGROUND slot of
  the ASR model's own lane (``llm_lanes``; ``LLM_MODEL_SLOTS``, default one).
* **Infra (2026-12-11):** the alias infra sets is ``stt-whisper-turbo``
  (never hardcoded here); it takes only WAV PCM16 at 16 kHz, at most
  ``MAX_WAV_BYTES`` per file, one transcription at a time (one lane slot).
* **Answer:** ``verbose_json`` segments → ``Segment`` (start / end seconds and
  the text, whitespace collapsed, control characters dropped, bounded); a
  segment ``hallucinated`` says is one (Whisper on a silent clip) is dropped. What
  was said is never a fact: a video never feeds the extractors
  (``llm_input.video_exclusion``).
* **Logs:** codes, counts and seconds only; never the text, the URL or the key.
"""

from __future__ import annotations

import logging
import math
import os
import re
import time
from dataclasses import dataclass, field

import httpx

from oncofiles import config
from oncofiles.curated import llm, llm_config, llm_lanes

logger = logging.getLogger(__name__)

TASK = "asr"  # llm.TASKS, env LOCAL_LLM_MODEL_ASR
CALLER = "video_audio"  # llm.CALLERS
ENDPOINT = "/audio/transcriptions"
RESPONSE_FORMAT = "verbose_json"
DEFAULT_TIMEOUT_S = 600.0  # LOCAL_ASR_TIMEOUT_S
MAX_WAV_BYTES = 64 << 20  # the endpoint's own limit per file (infra, 2026-12-11)
# Whisper hallucination filter (infra measurement 2026-12-11): on a silent clip
# it answers one segment with a single word and no_speech_prob 0.0, so that
# field is never trusted. A segment is dropped when its avg_logprob is below
# MIN_AVG_LOGPROB or it has at most MAX_DROPPED_WORDS words.
MIN_AVG_LOGPROB = -0.6
MAX_DROPPED_WORDS = 2
MAX_SEGMENTS = 2000
SEGMENT_MAX_CHARS = 1000
TEXT_MAX_CHARS = 60_000
_LANGUAGE_RE = re.compile(r"[a-z]{2,3}")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f​-‏ -‮⁠-⁯﻿]")

# Failure codes that mean the endpoint itself is unusable right now (every
# further video would fail the same way): a caller stops asking.
UNAVAILABLE = "asr_unavailable"
STOP_CODES = frozenset(
    {UNAVAILABLE, "host_refused", "unreachable", "timeout", "lane_busy", "http_401",
     "http_403", "http_404", "http_429", "http_500", "http_502", "http_503", "http_504"}
)  # fmt: skip

_warned: set[str] = set()


class ASRError(Exception):
    """No transcription came back; ``code`` says why (a short code, never text)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Segment:
    start: float  # seconds from the start of the audio
    end: float | None
    text: str


@dataclass
class Transcription:
    segments: list[Segment] = field(default_factory=list)
    language: str | None = None  # as the model reported it (a short code or name)


def _warn_once(key: str, message: str, *args) -> None:
    if key not in _warned:
        _warned.add(key)
        logger.warning(message, *args)


def configured() -> bool:
    """``LOCAL_LLM_MODEL_ASR`` names an alias (before any check)."""
    return bool(str(config.LOCAL_LLM_MODEL_ASR or "").strip())


def alias() -> str | None:
    """The validated ASR alias, or None = speech-to-text is off."""
    return llm.routed_model(TASK)


def state() -> str:
    """``off`` (env unset) | ``unchecked`` (set, not confirmed by the model
    list: off until it is) | ``ready``."""
    if alias() is not None:
        return "ready"
    return "unchecked" if configured() else "off"


def language() -> str | None:
    """``LOCAL_ASR_LANGUAGE`` (runtime env): a two- or three-letter ISO 639
    code sent as ``language``; unset (default) = the model detects it. Any
    other value is ignored with one warning."""
    raw = os.environ.get("LOCAL_ASR_LANGUAGE", "").strip().lower()
    if not raw:
        return None
    if _LANGUAGE_RE.fullmatch(raw):
        return raw
    _warn_once("language", "local asr: LOCAL_ASR_LANGUAGE is not an ISO 639 code; ignored")
    return None


def timeout_s() -> float:
    """``LOCAL_ASR_TIMEOUT_S`` (runtime env), default ten minutes per request."""
    raw = os.environ.get("LOCAL_ASR_TIMEOUT_S", "").strip()
    try:
        value = float(raw) if raw else DEFAULT_TIMEOUT_S
    except ValueError:
        return DEFAULT_TIMEOUT_S
    return value if value > 0 and math.isfinite(value) else DEFAULT_TIMEOUT_S


def clean_text(text) -> str:
    """One line of spoken text: control and format characters dropped,
    whitespace collapsed, at most ``SEGMENT_MAX_CHARS``."""
    if not isinstance(text, str):
        return ""
    text = re.sub(r"\s+", " ", _CONTROL_RE.sub(" ", text)).strip()
    return text[:SEGMENT_MAX_CHARS]


def _seconds(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    value = float(value)
    return round(value, 3) if math.isfinite(value) and value >= 0 else None


def _language_of(value) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    return value if re.fullmatch(r"[a-z][a-z ._-]{0,19}", value) else None


def hallucinated(text: str, avg_logprob=None) -> bool:
    """True = dropped: at most ``MAX_DROPPED_WORDS`` words, or an
    ``avg_logprob`` below ``MIN_AVG_LOGPROB``. ``no_speech_prob`` is never read."""
    if len(text.split()) <= MAX_DROPPED_WORDS:
        return True
    if isinstance(avg_logprob, int | float) and not isinstance(avg_logprob, bool):
        return math.isfinite(avg_logprob) and avg_logprob < MIN_AVG_LOGPROB
    return False


def parse(payload) -> Transcription:
    """The ``verbose_json`` answer as segments. Raises ``ASRError("bad_payload")``
    for anything but a JSON object. Segments without a usable start or text
    are skipped, and so is every segment ``hallucinated`` says is one; without
    any segment list a non-empty ``text`` is one segment at zero (the same
    word rule). At most ``MAX_SEGMENTS`` segments and ``TEXT_MAX_CHARS``
    characters. No segment left = no speech."""
    if not isinstance(payload, dict):
        raise ASRError("bad_payload")
    out: list[Segment] = []
    total = 0
    raw = payload.get("segments")
    if isinstance(raw, list):
        for seg in raw[:MAX_SEGMENTS]:
            if not isinstance(seg, dict):
                continue
            start, text = _seconds(seg.get("start")), clean_text(seg.get("text"))
            if start is None or not text or total + len(text) > TEXT_MAX_CHARS:
                continue
            if hallucinated(text, seg.get("avg_logprob")):
                continue
            end = _seconds(seg.get("end"))
            out.append(Segment(start, end if end is not None and end >= start else None, text))
            total += len(text)
    elif (
        (text := clean_text(payload.get("text")))
        and len(text) <= TEXT_MAX_CHARS
        and not hallucinated(text)
    ):
        out.append(Segment(0.0, None, text))
    return Transcription(out, _language_of(payload.get("language")))


def _headers() -> dict:
    # multipart: httpx sets the Content-Type with its boundary itself
    if config.LOCAL_LLM_API_KEY:
        return {"Authorization": f"Bearer {config.LOCAL_LLM_API_KEY}"}
    return {}


def transcribe(wav: bytes, *, audio_s: float | None = None) -> Transcription:
    """Send ``wav`` (16 kHz mono 16-bit) to the local speech-to-text model.

    Raises ``ASRError`` with a code: ``asr_unavailable`` (off: no validated
    alias), ``host_refused`` (#925), ``lane_busy`` (no slot of the ASR lane
    within the timeout), ``timeout``, ``unreachable``, ``http_<status>``,
    ``bad_payload``. Nothing is sent unless the alias is validated and the
    host is private."""
    model = alias()
    if model is None or not config.LOCAL_LLM_BASE_URL:
        raise ASRError(UNAVAILABLE)
    if len(wav) > MAX_WAV_BYTES:  # the endpoint refuses it anyway: never sent
        raise ASRError("audio_too_large")
    try:
        llm.require_private_base_url()  # #925: before anything is built or sent
    except llm.LocalLLMHostRefusedError:
        raise ASRError("host_refused") from None
    data = {"model": model, "response_format": RESPONSE_FORMAT}
    if lang := language():
        data["language"] = lang
    files = {"file": ("audio.wav", wav, "audio/wav")}
    budget = timeout_s()
    t0 = time.monotonic()
    status = "-"
    try:
        # #1162 lanes: the ASR alias is a routed model with its own arbiter
        with (
            llm_lanes.slot(llm_lanes.BACKGROUND, timeout=budget, model=model),
            httpx.Client(timeout=budget) as http,
        ):
            resp = http.post(
                f"{config.LOCAL_LLM_BASE_URL.rstrip('/')}{ENDPOINT}",
                data=data,
                files=files,
                headers=_headers(),
            )
        status = str(resp.status_code)
        if resp.status_code in llm.GATEWAY_REFUSAL_STATUSES:
            llm_config.note_gateway_refusal(CALLER, resp.status_code)  # #1203, counts only
        if resp.status_code != 200:
            raise ASRError(f"http_{resp.status_code}")
        try:
            payload = resp.json()
        except ValueError:
            raise ASRError("bad_payload") from None
        result = parse(payload)
        status = "ok"
        return result
    except llm_lanes.LaneBusyError:
        status = "lane_busy"
        raise ASRError("lane_busy") from None
    except httpx.TimeoutException:
        status = "timeout"
        raise ASRError("timeout") from None
    except httpx.HTTPError as exc:
        status = "unreachable"
        logger.info("local asr: unreachable (%s)", type(exc).__name__)
        raise ASRError("unreachable") from None
    finally:
        logger.info(
            "local asr call: status=%s seconds=%.1f audio_s=%s language=%s model=%s caller=%s",
            status, time.monotonic() - t0,
            f"{audio_s:.1f}" if isinstance(audio_s, int | float) else "-",
            "set" if "language" in data else "auto", llm._log_model(model), CALLER,
        )  # fmt: skip

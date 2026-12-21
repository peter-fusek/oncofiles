"""Read the audio of videos filed before local speech-to-text (#1353 phase 5).

A video filed while ``LOCAL_LLM_MODEL_ASR`` was off has ``audio_transcript:
asr_unavailable`` in its sidecar. The admin operator tool
``curated_video_audio`` (``tools/curated.py``: a background job holding the
patient lock and ``contract_writes()``) reads such a video's audio once,
WITHOUT describing its frames again, and rewrites ONLY the sidecar:

* front matter, keys only: ``audio_transcript`` set, the audio keys of the
  reading (``video.audio_keys``) in place of any earlier ones, and
  ``recorded_at`` / ``recorded_at_source`` when the sidecar has none and the
  recording says it; every other line byte for byte;
* body: the summary's single "- Audio: …" line replaced (``video.audio_line``)
  and the ``## Audio transcript`` section appended; everything else byte for
  byte, checked before the write (``edit_check_failed`` otherwise).

Only ``drive_ops.update_text`` writes (the sidecar is a ``.md`` text state
file, read back, never retried; an original is never touched). The caller
holds ``contract_writes()``; this module never calls it. Pure apart from the
``ops`` calls of ``write``.
"""

from __future__ import annotations

import re

from oncofiles.curated import video
from oncofiles.curated.drive_ops import MAX_SIDECAR_BYTES, DownloadTooLargeError
from oncofiles.curated.runner import _front_value, _set_front, _split_sidecar

STATE_KEY = "audio_transcript"
# the keys a reading writes next to ``audio_transcript`` (``video.audio_keys``)
AUDIO_KEYS = (
    "audio_engine", "audio_segments", "audio_language", "audio_truncated", "audio_transcribed_s",
)  # fmt: skip
RECORDED_KEYS = ("recorded_at", "recorded_at_source")
# states a written reading may have: a failure is never written by this tool
# (the sidecar stays as it was and a later call tries again)
WRITABLE_STATES = frozenset({video.AUDIO_DONE, video.NO_AUDIO, video.NO_SPEECH})


class AudioRefusedError(Exception):
    """The sidecar is not rewritten; ``code`` says why. Nothing was written."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def state_of(sidecar_text: str) -> str | None:
    """The sidecar's ``audio_transcript`` value, or None."""
    parts = _split_sidecar(sidecar_text)
    return _front_value(parts[0], STATE_KEY) if parts else None


def _audio_lines(rest: str) -> list[int]:
    lines = rest.split("\n")
    return [i for i, line in enumerate(lines) if line.startswith(video.AUDIO_LINE_PREFIX)]


def refusal(sidecar_text: str, *, explicit: bool = False) -> str | None:
    """Why this sidecar's audio may not be read now, or None.

    Only a video sidecar (``kind: video``) whose ``audio_transcript`` is
    ``asr_unavailable`` (or, for an explicitly listed document, a
    ``failed:<code>``), with exactly one "- Audio: …" line and no audio
    section yet."""
    parts = _split_sidecar(sidecar_text)
    if parts is None:
        return "no_front_matter"
    front, rest = parts
    if _front_value(front, "kind") != "video":
        return "not_a_video_sidecar"
    state = _front_value(front, STATE_KEY) or ""
    if state != video.ASR_UNAVAILABLE and not (
        explicit and state.startswith(video.AUDIO_FAILED + ":")
    ):
        return "audio_already_read"
    if len(_audio_lines(rest)) != 1 or _has_section(rest):
        return "body_unexpected"
    return None


def _has_section(rest: str) -> bool:
    return bool(re.search(rf"^{re.escape(video.AUDIO_HEADING)}$", rest, re.M))


def _drop_front(front: str, key: str) -> str:
    return re.sub(rf"^{re.escape(key)}:.*(?:\n|\Z)", "", front, flags=re.M).rstrip("\n")


def _normalised(sidecar_text: str) -> str:
    """The sidecar without what this module may change: the audio / recording
    keys, the audio line's text and the audio section."""
    front, rest = _split_sidecar(sidecar_text) or ("", sidecar_text)
    for key in (STATE_KEY, *AUDIO_KEYS, *RECORDED_KEYS):
        front = _drop_front(front, key)
    at = rest.find(f"\n\n{video.AUDIO_HEADING}\n")
    if at >= 0:
        rest = rest[: at + 1]
    lines = rest.split("\n")
    for i in _audio_lines(rest):
        lines[i] = video.AUDIO_LINE_PREFIX
    return f"{front}\n---\n" + "\n".join(lines)


def plan(
    sidecar_text: str,
    reading: video.AudioReading,
    *,
    recorded: tuple[str, str] | None = None,
    explicit: bool = False,
) -> str:
    """The new sidecar text for ``reading``. Raises ``AudioRefusedError``:
    ``refusal``'s codes, ``not_writable`` (a failed reading is never written)
    or ``edit_check_failed`` (anything but the allowed lines would change)."""
    if code := refusal(sidecar_text, explicit=explicit):
        raise AudioRefusedError(code)
    if reading.state not in WRITABLE_STATES:
        raise AudioRefusedError("not_writable")
    front, rest = _split_sidecar(sidecar_text)
    for key in AUDIO_KEYS:  # an earlier failed reading's keys never outlive it
        front = _drop_front(front, key)
    front = _set_front(front, STATE_KEY, reading.state)
    for key, value in video.audio_keys(reading).items():
        front = _set_front(front, key, value)
    if recorded and _front_value(front, "recorded_at") is None:
        for key, value in video.recorded_keys(recorded).items():
            front = _set_front(front, key, value)
    lines = rest.split("\n")
    (at,) = _audio_lines(rest)
    lines[at] = video.audio_line(reading)
    rest = "\n".join(lines)
    if section := video.audio_section(reading):
        rest = rest.rstrip("\n") + "\n\n" + section
    new_text = f"---\n{front}\n---{rest}"
    if _normalised(new_text) != _normalised(sidecar_text) or state_of(new_text) != reading.state:
        raise AudioRefusedError("edit_check_failed")
    return new_text


def write(
    ops,
    sidecar_id: str,
    read_before: str,
    reading: video.AudioReading,
    *,
    recorded: tuple[str, str] | None = None,
    explicit: bool = False,
) -> str:
    """Read the sidecar again, check it did not change since ``read_before``
    (the audio took a while), write the planned text once with ``ops.update_text``
    (read back by ``ops``). Returns the new text; raises ``AudioRefusedError``
    (``sidecar_changed``, ``sidecar_unreadable``, ``plan``'s codes); a Drive
    error propagates. ``ops`` is a ``drive_ops.DriveOps`` inside
    ``contract_writes()``."""
    try:
        current = ops.download_capped(sidecar_id, max_bytes=MAX_SIDECAR_BYTES).decode("utf-8")
    except (UnicodeDecodeError, DownloadTooLargeError):
        raise AudioRefusedError("sidecar_unreadable") from None
    if current != read_before:
        raise AudioRefusedError("sidecar_changed")
    new_text = plan(current, reading, recorded=recorded, explicit=explicit)
    ops.update_text(sidecar_id, new_text)
    return new_text

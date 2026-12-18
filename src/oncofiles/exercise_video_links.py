"""Exercise programs: candidate links from an exercise to the patient's videos (#1353).

A prescribed exercise (``exercise_prescriptions``) can say "watch the video" when
one of the patient's own filed exercise videos (DocumentType ``Video``, #1332)
names it. This module finds such candidates **deterministically, from data
already stored** (no model call, nothing invented):

* ``name_in_audio_transcript``: one of the exercise's names (every folded
  spelling of its ``exercise_codes`` row, or, for an exercise outside the
  vocabulary, the name as spoken when it has at least ``MIN_SPOKEN_WORDS``
  words) is said in a segment of the video's ``## Audio transcript`` section
  (#1356; ``[mm:ss] text`` lines). The link starts at that segment's own
  printed time and ends at the next segment's time (none for the last one).
* ``name_in_file_name``: the name is in the video's file name (CamelCase split,
  folded), no time range.

Matching is on whole folded words. A spelling that belongs to two exercise
codes is never used, and a hit inside a longer hit of ANOTHER exercise (for
example "krok do strany" inside "krok do strany s gumou") does not count, so
one spoken phrase never links two different exercises. The frame descriptions
of a video are a model's description, not words anybody said, and are never
searched.

A candidate is only ever a proposal: stored with ``is_confirmed = 0`` (shown
as ``verification: unverified``) and a ``created_by`` tag
``<LINKER_VERSION>:<reason>``. The operator tool ``exercise_video_links``
(``tools/exercise_videos.py``) runs it, dry run by default. Pure: stdlib and
``oncofiles.exercises`` only.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from oncofiles import exercises

LINKER_VERSION = "exercise-video-links-v1"
REASON_AUDIO = "name_in_audio_transcript"
REASON_FILE_NAME = "name_in_file_name"
REASONS: tuple[str, ...] = (REASON_AUDIO, REASON_FILE_NAME)
AUDIO_HEADING = "## Audio transcript"  # curated.video.AUDIO_HEADING (a test keeps them equal)
MIN_SPOKEN_WORDS = 2  # an uncoded exercise's spoken name needs at least this many words
MAX_VIDEOS_PER_EXERCISE = 5

# "[mm:ss] text" (minutes may exceed 59) or "[h:mm:ss] text"
_SEGMENT = re.compile(r"^\[(\d{1,4}):([0-5]\d)(?::([0-5]\d))?\]\s*(.*)$")
# "MostikALopatky" -> "Mostik A Lopatky": lower->Upper, and Upper->Upper+lower
_CAMEL = re.compile(r"(?<=[a-zß-ÿ])(?=[A-ZÀ-Þ])|(?<=[A-ZÀ-Þ])(?=[A-ZÀ-Þ][a-zß-ÿ])")


@dataclass(frozen=True)
class Segment:
    start_s: float
    end_s: float | None
    text: str


@dataclass(frozen=True)
class Candidate:
    prescription_id: int
    document_id: int
    reason: str
    start_s: float | None = None
    end_s: float | None = None

    def as_dict(self) -> dict:
        return {
            "prescription_id": self.prescription_id,
            "document_id": self.document_id,
            "reason": self.reason,
            "start_s": self.start_s,
            "end_s": self.end_s,
        }


def created_by(reason: str) -> str:
    return f"{LINKER_VERSION}:{reason}"


def reason_of(created_by_tag: Any) -> str | None:
    """The reason code of a link this linker made; None for any other link."""
    if not isinstance(created_by_tag, str) or ":" not in created_by_tag:
        return None
    version, reason = created_by_tag.split(":", 1)
    if not version.startswith("exercise-video-links-") or reason not in REASONS:
        return None
    return reason


def audio_segments(text: Any) -> list[Segment]:
    """The ``[mm:ss]`` lines of the ``## Audio transcript`` section, each ending
    where the next one starts (the last one open). Nothing else of the text."""
    if not isinstance(text, str) or AUDIO_HEADING not in text:
        return []
    section = text.split(AUDIO_HEADING, 1)[1]
    found: list[tuple[float, str]] = []
    for line in section.splitlines():
        line = line.strip()
        if line.startswith("## "):
            break  # another section
        m = _SEGMENT.match(line)
        if not m:
            continue
        if m.group(3) is None:
            seconds = int(m.group(1)) * 60 + int(m.group(2))
        else:
            seconds = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
        found.append((float(seconds), m.group(4)))
    out = []
    for i, (start, words) in enumerate(found):
        nxt = found[i + 1][0] if i + 1 < len(found) else None
        out.append(Segment(start, nxt if nxt is not None and nxt >= start else None, words))
    return out


def file_name_text(name: Any) -> str:
    """A file name as words: extension dropped, CamelCase and separators split."""
    if not isinstance(name, str):
        return ""
    stem = name.rsplit(".", 1)[0] if "." in name else name
    return _CAMEL.sub(" ", stem)


def exercise_keys(codes: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """{folded spelling: code} over the vocabulary; a spelling of two codes is left out."""
    owners: dict[str, set[str]] = {}
    for row in codes:
        for key in exercises.code_keys(row):
            owners.setdefault(key, set()).add(row["code"])
    return {key: next(iter(c)) for key, c in owners.items() if len(c) == 1}


def prescription_keys(row: Mapping[str, Any], keys_by_code: Mapping[str, set[str]]) -> set[str]:
    """The folded names one prescription answers to."""
    code = row.get("exercise_code")
    if code:
        return set(keys_by_code.get(code, ()))
    spoken = exercises.fold(row.get("name_as_spoken"))
    return {spoken} if len(spoken.split()) >= MIN_SPOKEN_WORDS else set()


def _spans(folded: str, key: str) -> list[tuple[int, int]]:
    """Whole-word occurrences of ``key`` in ``folded`` (both folded)."""
    padded = f" {folded} "
    out, start = [], 0
    needle = f" {key} "
    while (i := padded.find(needle, start)) != -1:
        out.append((i, i + len(key)))
        start = i + 1
    return out


def owners_in(text: str, owner_keys: Mapping[Any, set[str]]) -> set[Any]:
    """The owners (prescription ids) named in ``text``: a hit strictly inside a
    longer hit of another owner whose key differs does not count."""
    folded = exercises.fold(text)
    if not folded:
        return set()
    hits: list[tuple[int, int, Any, str]] = []
    for owner, keys in owner_keys.items():
        for key in keys:
            for s, e in _spans(folded, key):
                hits.append((s, e, owner, key))
    named = set()
    for s, e, owner, key in hits:
        covered = any(
            o != owner and k != key and s2 <= s and e <= e2 and (e2 - s2) > (e - s)
            for s2, e2, o, k in hits
        )
        if not covered:
            named.add(owner)
    return named


def propose(
    prescriptions: Iterable[Mapping[str, Any]],
    videos: Iterable[Mapping[str, Any]],
    codes: Iterable[Mapping[str, Any]],
) -> list[Candidate]:
    """Every candidate link, at most one per (prescription, video): the first
    audio segment that names it, else the file name. ``videos`` rows carry
    ``id``, ``filename`` and ``text`` (the stored sidecar text); ``prescriptions``
    rows ``id``, ``exercise_code``, ``name_as_spoken``. At most
    ``MAX_VIDEOS_PER_EXERCISE`` videos per prescription, in the given order."""
    by_key = exercise_keys(codes)
    keys_by_code: dict[str, set[str]] = {}
    for key, code in by_key.items():
        keys_by_code.setdefault(code, set()).add(key)
    owner_keys = {}
    for row in prescriptions:
        keys = prescription_keys(row, keys_by_code)
        if keys:
            owner_keys[row["id"]] = keys
    if not owner_keys:
        return []
    found: dict[tuple[int, int], Candidate] = {}
    per_owner: dict[int, int] = {}
    for video in videos:
        did = video["id"]
        for seg in audio_segments(video.get("text")):
            for owner in sorted(owners_in(seg.text, owner_keys)):
                if (owner, did) in found or per_owner.get(owner, 0) >= MAX_VIDEOS_PER_EXERCISE:
                    continue
                found[(owner, did)] = Candidate(owner, did, REASON_AUDIO, seg.start_s, seg.end_s)
                per_owner[owner] = per_owner.get(owner, 0) + 1
        for owner in sorted(owners_in(file_name_text(video.get("filename")), owner_keys)):
            if (owner, did) in found or per_owner.get(owner, 0) >= MAX_VIDEOS_PER_EXERCISE:
                continue
            found[(owner, did)] = Candidate(owner, did, REASON_FILE_NAME)
            per_owner[owner] = per_owner.get(owner, 0) + 1
    return sorted(found.values(), key=lambda c: (c.prescription_id, c.document_id))

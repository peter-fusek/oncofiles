"""The same text saved twice: a duplicate the byte hash cannot see.

The exact-duplicate quarantine compares sha256 of the file bytes. A text
source (a note, a transcript export) that a person or an app saved again with
other line ends, a byte-order mark, trailing spaces, or a second export of
one recording (speaker lines written the other way round, "00:01:15 Speaker 2"
vs "Speaker 2 00:01:15", times a second apart) has other bytes and the SAME
content. ``fingerprint``
is the sha256 of the text after exactly those differences are removed:

* decoded as UTF-8 (a byte-order mark dropped), NFC;
* every line stripped, runs of spaces and tabs collapsed to one space;
* a transcript speaker / time line reduced to who speaks
  (``transcript.canonical_marker``: both spellings of the line, and without
  its time, which two exports of one recording round differently);
* empty lines dropped.

Nothing else is folded: not case, not punctuation, not word order. Two files
with the same fingerprint say the same thing line for line. A file whose
normalised text is empty, or larger than ``MAX_BYTES``, has no fingerprint.

Pure functions, no I/O.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata

from oncofiles.curated import transcript

MAX_BYTES = 2 * 1024 * 1024  # larger text files are not compared (never a note)
# A twin's size may differ by line ends, a byte-order mark and trailing spaces:
# only filed files within this share (or this many bytes) of the candidate's
# size are downloaded and compared.
SIZE_TOLERANCE = 0.10
SIZE_SLACK_BYTES = 64
_BOM = chr(0xFEFF)
_SPACES = re.compile(r"[ \t ]+")


def normalise(text: str) -> str:
    out: list[str] = []
    for raw in unicodedata.normalize("NFC", (text or "").lstrip(_BOM)).splitlines():
        line = _SPACES.sub(" ", raw).strip()
        if not line:
            continue
        out.append(transcript.canonical_marker(line) or line)
    return "\n".join(out)


def fingerprint(content: bytes | None) -> str | None:
    """sha256 of the normalised text, or None (empty, too large, no bytes)."""
    if not content or len(content) > MAX_BYTES:
        return None
    body = normalise(content.decode("utf-8", errors="replace"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest() if body else None


def size_close(a: int, b: int) -> bool:
    """Could files of these sizes hold the same normalised text?"""
    a, b = int(a or 0), int(b or 0)
    if a <= 0 or b <= 0:
        return True  # unknown size: compare
    return abs(a - b) <= max(SIZE_SLACK_BYTES, SIZE_TOLERANCE * max(a, b))

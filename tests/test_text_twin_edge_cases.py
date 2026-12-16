"""Table-driven edge-case tests for the pure helpers in text_twin.

Tests only: no source changes.  Synthetic invented text, dates 2031+.
"""

from __future__ import annotations

import pytest

from oncofiles.curated import text_twin, transcript

# ── normalise ─────────────────────────────────────────────────────────────

_NFC = "Zdravím vás, dnes je 14.03.2031."
# Build NFD manually: "í" (U+00ED) → "i" + combining acute accent
_NFD = _NFC.replace("\u00ed", "\u0069\u0301")
_BOM = chr(0xFEFF)


def _normalise(text: str) -> str:
    """Helper to call text_twin.normalise."""
    return text_twin.normalise(text)


def _normalise_cases() -> list[tuple[str, str]]:
    """Return (input, expected) pairs for normalise."""
    return [
        # NFC vs NFD → same output
        (_NFC, _normalise(_NFC)),
        (_NFD, _normalise(_NFC)),  # NFD input normalises to NFC result
        # Leading BOM is dropped
        (_BOM + _NFC, _normalise(_NFC)),
        # Trailing spaces on a line are stripped (via strip)
        (_NFC + "   ", _normalise(_NFC)),
        # Trailing blank lines are dropped
        (_NFC + "\n\n", _normalise(_NFC)),
        # Runs of spaces/tabs collapse to one space
        (f"{_NFC.replace(' ', '   ').replace(',', ',  ')}", _normalise(_NFC)),
    ]


@pytest.mark.parametrize("inp, expected", _normalise_cases())
def test_normalise_table(inp: str, expected: str):
    """Table-driven normalise edge cases."""
    assert text_twin.normalise(inp) == expected


@pytest.mark.parametrize(
    "changed",
    [_NFC.upper(), _NFC[:-1] + "!", _NFC.replace("dnes", "zajtra")],
    ids=["case", "punctuation", "word"],
)
def test_normalise_keeps_content_changes(changed: str):
    """Case, punctuation and words are content: they change the normalised text."""
    assert text_twin.normalise(changed) != text_twin.normalise(_NFC)


def test_normalise_both_marker_spellings_are_equal():
    """Both spellings of one speaker line, with differently rounded times, are one text."""
    a = "Speaker 1 0:01:02\nDobrý deň"
    b = "0:01:03 Speaker 1\nDobrý deň"
    assert text_twin.normalise(a) == text_twin.normalise(b)
    assert text_twin.normalise(a) != text_twin.normalise("Speaker 2 0:01:02\nDobrý deň")


def test_normalise_none_input():
    """None input returns empty string."""
    assert text_twin.normalise(None) == ""


def test_normalise_preserves_different_speaker_lines():
    """Different speaker labels produce different normalised text."""
    a = "Speaker 1 00:01:02 Dobrý deň"
    b = "Speaker 2 00:01:02 Dobrý deň"
    assert text_twin.normalise(a) != text_twin.normalise(b)


# ── transcript.canonical_marker ───────────────────────────────────────────

_MARKER_CASES: list[tuple[str, str | None]] = [
    # Both spellings of one speaker line → same canonical marker
    ("Speaker 1 0:01:02", "speaker 1"),
    ("0:01:02 Speaker 1", "speaker 1"),
    # Differently rounded times → same marker (time is stripped)
    ("Speaker 1 0:01:02", "speaker 1"),
    ("0:01:03 Speaker 1", "speaker 1"),
    # Different speaker → different marker
    ("Speaker 2 0:01:02", "speaker 2"),
    # Non-marker lines → None
    ("Speaker 1 0:01:02 niečo povedal", None),
    ("0:01:02", None),
    ("Speaker 1", None),
    ("[00:15] Dobrý deň", None),
    ("", None),
]


@pytest.mark.parametrize("line, expected", _MARKER_CASES)
def test_canonical_marker_table(line: str, expected: str | None):
    """Table-driven canonical_marker edge cases."""
    assert transcript.canonical_marker(line) == expected


# ── fingerprint ───────────────────────────────────────────────────────────

_TEXT = "Zdravím vás, dnes je 14.03.2031."
_TEXT_UTF8 = _TEXT.encode("utf-8")


def test_fingerprint_none_empty_undecodable():
    """None, empty and undecodable bytes behave as documented."""
    assert text_twin.fingerprint(None) is None
    assert text_twin.fingerprint(b"") is None
    assert text_twin.fingerprint(b" \n\t\r\n") is None
    # Undecodable bytes: decode with errors="replace" → "�" text → non-empty normalised
    # → a real fingerprint (not None)
    fp = text_twin.fingerprint(b"\xff\xfe")
    assert fp is not None and len(fp) == 64


def test_fingerprint_equal_normalised_texts():
    """Equal normalised texts give equal fingerprints."""
    base = _TEXT_UTF8
    cases: list[bytes] = [
        base,
        b"  " + base + b"  \n",
        (chr(0xFEFF) + _TEXT).encode("utf-8"),  # BOM prefix
        base + b"\n\n",  # trailing blank lines
        base.replace(b" ", b"   "),  # collapsed spaces (normalise collapses)
        base + b"\n",  # trailing newline
        base.replace(b"\n", b"\r\n"),  # CRLF
    ]
    fps = [text_twin.fingerprint(c) for c in cases]
    assert all(fp == fps[0] for fp in fps), "all equal normalised texts must share a fingerprint"


def test_fingerprint_different_texts():
    """Different normalised texts give different fingerprints."""
    base = _TEXT_UTF8
    base_fp = text_twin.fingerprint(base)
    variants: list[bytes] = [
        base.replace(b"dnes", b"zajtra"),  # word change
        _TEXT.upper().encode("utf-8"),  # case matters
    ]
    for variant in variants:
        fp = text_twin.fingerprint(variant)
        assert fp is not None and fp != base_fp


def test_fingerprint_too_large():
    """Files larger than MAX_BYTES have no fingerprint."""
    assert text_twin.fingerprint(b"a" * (text_twin.MAX_BYTES + 1)) is None


# ── size_close ────────────────────────────────────────────────────────────


def _size_close_cases() -> list[tuple[int, int, bool]]:
    """Return (a, b, expected) triples for size_close."""
    return [
        # Symmetric: order doesn't matter
        (1000, 1080, True),
        (1080, 1000, True),
        (500, 460, True),
        (460, 500, True),
        # Within tolerance (10% or 64 bytes, whichever is larger)
        (1000, 950, True),  # 5% diff
        (1000, 936, True),  # 64-byte diff, inside the 100-byte (10 %) tolerance
        (1000, 900, True),  # exactly at boundary: diff=100 = tolerance
        (1000, 899, False),  # just outside: diff=101 > tolerance
        (1000, 1064, True),  # +6.4%
        (1000, 1110, True),  # within tolerance (diff=110 < max(64, 111))
        (1000, 1112, False),  # just over (diff=112 > max(64, 111.2))
        # Small files: byte slack (64 bytes) dominates
        (10, 60, True),  # 50-byte diff < 64
        (10, 74, True),  # exactly 64-byte diff
        (10, 75, False),  # just over 64-byte slack
        (100, 150, True),  # 50 < 64
        (100, 164, True),  # exactly 64
        (100, 165, False),  # just over
        # Unknown size (zero) → always True
        (0, 5000, True),
        (5000, 0, True),
        (0, 0, True),
        # Large files: percentage dominates
        (1_000_000, 950_000, True),  # 5%
        (1_000_000, 900_000, True),  # exactly 10%
        (1_000_000, 899_999, False),  # just over 10%
        (1_000_000, 1_111_111, True),  # within tolerance (diff=111_111 < max(64, 111_111.1))
        (1_000_000, 1_111_112, False),  # just over (diff=111_112 > max(64, 111_111.2))
    ]


@pytest.mark.parametrize("a, b, expected", _size_close_cases())
def test_size_close_table(a: int, b: int, expected: bool):
    """Table-driven size_close edge cases."""
    assert text_twin.size_close(a, b) == expected


def test_size_close_symmetric():
    """size_close is symmetric: size_close(a, b) == size_close(b, a)."""
    for a in (0, 10, 100, 500, 1000, 10_000, 1_000_000):
        for b in (0, 10, 50, 100, 200, 500, 1000, 2000, 10_000):
            assert text_twin.size_close(a, b) == text_twin.size_close(b, a)

"""Table-driven tests for transcript.parse_marker (issue #1478).

Every recognised marker shape is exercised through a single
``@pytest.mark.parametrize`` table: speaker-first, time-first, bracketed,
impossible times, non-markers, and ``named=True`` cases.

Everything is invented: Slovak dialogue, speaker names, no dates.
"""

from __future__ import annotations

import pytest

from oncofiles.curated import transcript


@pytest.mark.parametrize(
    ("line", "named", "seconds", "speaker", "label", "rest"),
    [
        # ── speaker first (default named=False) ────────────────────────
        ("Speaker 1 0:05", False, 5, 1, None, ""),
        ("Speaker 2 00:01:15", False, 75, 2, None, ""),
        ("Speaker 12 1:02:03", False, 3723, 12, None, ""),
        # ── time first (default named=False) ───────────────────────────
        ("00:01:15 Speaker 2", False, 75, 2, None, ""),
        ("0:05 Speaker 1", False, 5, 1, None, ""),
        # ── bracketed (default named=False) — label is None, not "" ─────
        ("[00:05] some words", False, 5, None, None, "some words"),
        ("[1:02:03] some words", False, 3723, None, None, "some words"),
        # ── impossible times → None (default named=False) ──────────────
        ("Speaker 1 00:61", False, None, None, None, None),
        ("[00:60] x", False, None, None, None, None),
        # ── not a marker (default named=False) ─────────────────────────
        ("Dobrý deň.", False, None, None, None, None),
        ("", False, None, None, None, None),
        ("12.03.2027", False, None, None, None, None),
        ("Speaker", False, None, None, None, None),
        # ── named=True: valid label (full time + 1-4 capitalised words)
        ("00:01:15 Jana", True, 75, None, "Jana", ""),
        ("00:01:15 Jana Nova", True, 75, None, "Jana Nova", ""),
        # ── named=True: invalid → None (default named=False) ───────────
        ("00:01:15 A B C D E", True, None, None, None, None),
        ("00:01:15 jana", True, None, None, None, None),
        ("0:05 Jana", True, None, None, None, None),
    ],
)
def test_parse_marker_table(
    line: str,
    named: bool,
    seconds: int | None,
    speaker: int | None,
    label: str | None,
    rest: str | None,
) -> None:
    result = transcript.parse_marker(line, named=named)
    if seconds is None:
        assert result is None
        return
    assert (result.seconds, result.speaker, result.label, result.rest) == (
        seconds,
        speaker,
        label,
        rest,
    )

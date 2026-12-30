"""Whole-word matching of short search terms (#1674).

A document search matches substrings, which is right for a word and its stems
("krvn" finds "krvná") and noise for an abbreviation: "PN" is also inside
"PND" and "eupnoe". An abbreviation is therefore matched as a word: a term of
one or two characters always, one of three only when it is written in capitals
("CEA", while "lab" still finds "laboratórne").

A word ends at anything but a letter or a digit, between letters and digits
("HER2"), and at a capital that starts or ends a CamelCase part ("KontrolaCT",
"CTAbdomen", as in file names) or a Slovak ending of a capitalised
abbreviation ("PNka").
"""

from __future__ import annotations

import re

SHORT_ALWAYS = 2
SHORT_CAPITALS = 3


def whole_word(term: str | None) -> bool:
    """True when ``term`` is matched as a word, not as a substring."""
    term = term or ""
    if not 0 < len(term) <= SHORT_CAPITALS or not term.isalnum():
        return False
    return len(term) <= SHORT_ALWAYS or (term.isalpha() and term.isupper())


def _starts_word(text: str, start: int) -> bool:
    if start == 0:
        return True
    before, first = text[start - 1], text[start]
    if not before.isalnum() or before.isdigit() != first.isdigit():
        return True
    return before.islower() and first.isupper()


def _ends_word(text: str, start: int, end: int) -> bool:
    if end >= len(text):
        return True
    last, after = text[end - 1], text[end]
    if not after.isalnum() or last.isdigit() != after.isdigit():
        return True
    if not text[start:end].isupper():
        return last.islower() and after.isupper()
    # "PNka", or the next CamelCase part: "CTAbdomen"
    return after.islower() or text[end + 1 : end + 2].islower()


def word_starts(text: str | None, term: str, limit: int | None = None) -> list[int]:
    """Where ``term`` stands as a word in ``text`` (any case), at most ``limit``."""
    out: list[int] = []
    for m in re.finditer(re.escape(term), text or "", re.IGNORECASE):
        if _starts_word(text, m.start()) and _ends_word(text, m.start(), m.end()):
            out.append(m.start())
            if limit is not None and len(out) >= limit:
                break
    return out


def has_word(text: str | None, term: str) -> int:
    """The SQL function ``has_word(text, term)``: 1 or 0, never an error."""
    return 1 if isinstance(text, str) and word_starts(text, term, 1) else 0

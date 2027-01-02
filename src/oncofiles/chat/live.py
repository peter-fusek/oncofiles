"""The answer while it is written (#1747): checked sentences only.

``LiveAnswer.feed`` gets everything the model has written so far and sends
the finished part that passed the check as ``partial`` events (text to
append). A unit is a sentence, a list item or a table row; it is released only
when the whole text up to its end passes the grounding check and that text has
a source to cite. The first unit that fails ends the live part for good: the
turn then finishes as without it, and its final text (``delta``) replaces what
was shown. So nothing unchecked is ever sent, and a change of mind of the
guard (a dropped line, a second attempt) still reaches the screen.

Pure logic, no I/O, no logging.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable

from oncofiles.chat import grounding

_ANSWER_RE = re.compile(
    r'^\s*(?:```(?:json)?\s*)?\{\s*"action"\s*:\s*"answer"\s*,\s*"text"\s*:\s*"'
)
_TAIL_ESCAPE_RE = re.compile(r"(?<!\\)(?:\\\\)*(\\(?:u[0-9a-fA-F]{0,3})?)$")
_TABLE_LINE_RE = re.compile(r"^\s*\|")


def json_answer_text(raw: str) -> str:
    """The text written so far of ``{"action": "answer", "text": "…``; empty
    for a tool action or any other shape."""
    m = _ANSWER_RE.match(raw or "")
    if not m:
        return ""
    body = raw[m.end() :]
    end = re.search(r'(?<!\\)(?:\\\\)*"', body)
    if end:
        body = body[: end.end() - 1]
    elif cut := _TAIL_ESCAPE_RE.search(body):  # an escape still being written
        body = body[: cut.start(1)]
    try:
        text = json.loads(f'"{body}"', strict=False)
    except ValueError:
        return ""
    return text[:-1] if text and "\ud800" <= text[-1] <= "\udbff" else text


def boundaries(text: str) -> list[int]:
    """End positions of the finished units of ``text`` (still growing). A table
    counts from its first data row, never a lone header."""
    out: list[int] = []
    start = 0
    table: list[str] = []  # the lines of the table being read
    for line in text.splitlines(keepends=True):
        end = start + len(line)
        whole = line.endswith("\n")
        if _TABLE_LINE_RE.match(line):
            if whole:
                table.append(line)
                if len(table) > 2:
                    out.append(end)
        else:
            table = []
            if not grounding.is_list_row(line):
                out += [start + m.end() for m in grounding.sentence_breaks(line)]
            if whole:
                out.append(end)
        start = end
    return out


class LiveAnswer:
    """One model call whose text may be shown while it is written."""

    def __init__(
        self,
        send: Callable[[str], None],
        sources: list[str],
        cited: Callable[[str], bool],
        *,
        as_json: bool = False,
    ) -> None:
        self._send = send
        self._pool = grounding.pool(sources)
        self._cited = cited
        self._json = as_json
        self._passed = 0  # end of the text that passed the check
        self._has_source = False
        self.shown = ""
        self.closed = False

    def feed(self, raw: str) -> None:
        if self.closed:
            return
        try:
            self._feed(raw)
        except Exception:  # noqa: BLE001 - the turn goes on without the live part
            self.closed = True

    def _feed(self, raw: str) -> None:
        text = (json_answer_text(raw) if self._json else raw).lstrip()
        if not text.startswith(self.shown):
            self.closed = True
            return
        for end in boundaries(text):
            if end <= self._passed:
                continue
            if not grounding.check_in(text[:end], self._pool).ok:
                self.closed = True
                break
            self._passed = end
        ready = text[: self._passed]
        if len(ready) <= len(self.shown) or not ready.strip():
            return
        self._has_source = self._has_source or self._cited(ready)
        if self._has_source:
            new, self.shown = ready[len(self.shown) :], ready
            self._send(new)

    def close(self) -> None:
        self.closed = True

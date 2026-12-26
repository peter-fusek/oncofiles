"""Functions cut out of dashboard.js, for tests that run them in node."""

from __future__ import annotations

from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "oncofiles"
JS = (SRC / "dashboard.js").read_text(encoding="utf-8")


def js_fn(name: str) -> str:
    """One top-level function of the page, by its four-space indentation."""
    start = JS.index(f"\n    function {name}(") + 1
    return JS[start : JS.index("\n    }\n", start) + 7]


def js_dates() -> str:
    """The one date formatter of the dashboard with everything it needs."""
    names = ("parseTs", "fmtDate", "fmtDateTime")
    pairs = [
        line
        for line in JS.splitlines()
        if line.startswith(("    function dayBoth(", "    function timeBoth("))
    ]
    assert len(pairs) == 2
    return "".join(js_fn(n) for n in names) + "\n".join(pairs) + "\n"

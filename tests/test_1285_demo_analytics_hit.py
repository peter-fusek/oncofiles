"""/demo lets the Google Analytics hit through its request chokepoint, only
after consent and only to the collect path of GA's hosts (#1285)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

JS = (Path(__file__).parent.parent / "src" / "oncofiles" / "dashboard.js").read_text(
    encoding="utf-8"
)
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def _snippet() -> str:
    start = JS.index("var DEMO_GA_HOST")
    end = JS.index("    if (DEMO) {", start)
    return JS[start:end]


def _run(urls: list[str], consent: str | None) -> list[bool]:
    store = {} if consent is None else {"oncofiles_analytics_consent": consent}
    script = (
        f"var store = {json.dumps(store)};"
        "var localStorage = {getItem: function (k) { return k in store ? store[k] : null; }};"
        + _snippet()
        + f"console.log(JSON.stringify({json.dumps(urls)}.map(function (u) {{"
        "return demoAnalyticsHit(new URL(u)); })));"
    )
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


HITS = [
    "https://region1.google-analytics.com/g/collect?v=2&tid=G-X",
    "https://www.google-analytics.com/g/collect",
    "https://analytics.google.com/g/collect",
]
NEVER = [
    "https://www.google-analytics.com/collect",  # another path
    "http://www.google-analytics.com/g/collect",  # not https
    "https://google-analytics.com.example.test/g/collect",  # look-alike host
    "https://evilgoogle-analytics.com/g/collect",
    "https://example.test/g/collect",
    "https://oncofiles.com/api/patients",
]


def test_hits_pass_only_after_consent():
    assert _run(HITS, "granted") == [True] * len(HITS)
    assert _run(HITS, "denied") == [False] * len(HITS)
    assert _run(HITS, None) == [False] * len(HITS)


def test_nothing_else_ever_passes():
    assert _run(NEVER, "granted") == [False] * len(NEVER)


def test_both_chokepoints_ask_it_first_and_the_demo_data_rule_is_unchanged():
    assert "var DEMO_ALLOWED_PATHS = ['/api/demo-data'];" in JS
    fetch_wrap = JS[JS.index("window.fetch = function") :]
    assert re.search(r"if \(demoAnalyticsHit\(target\)\) return _nativeFetch", fetch_wrap)
    xhr_wrap = JS[JS.index("XMLHttpRequest.prototype.open = function") :]
    assert "if (demoAnalyticsHit(target)) return _nativeXhrOpen.apply(this, arguments);" in xhr_wrap

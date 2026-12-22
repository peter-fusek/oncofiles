"""#1591: the dashboard's first language is the one the server rendered.

A first-time English browser that opened ``/dashboard`` directly saw the
Slovak page: the script fell back to ``'sk'`` whenever nothing was stored.
Now a stored choice wins, else ``<html lang>`` (the server renders ``en`` on
oncofiles.com and ``sk`` for ``?lang=sk`` / the Slovak site), else English.

``initialDashLang`` runs in node against a tiny fake DOM and storage.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "oncofiles"
JS = (SRC / "dashboard.js").read_text(encoding="utf-8")
DEMO_JS = (SRC / "demo.js").read_text(encoding="utf-8")

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def _js_fn(name: str) -> str:
    m = re.search(rf"\n    (?:async )?function {name}\(", JS)
    assert m, name
    end = re.compile(r"\n    (?:async )?function \w+\(|\n    var |\n    // ── ").search(JS, m.end())
    return JS[m.start() : end.start()]


def _initial(stored, rendered) -> str:
    script = f"""
var store = {json.dumps(stored)};
var localStorage = {{ getItem: function () {{
  if (store === 'throw') throw new Error('off');
  return store;
}} }};
var rendered = {json.dumps(rendered)};
var document = {{ documentElement: {{ getAttribute: function () {{ return rendered; }} }} }};
{_js_fn("initialDashLang")}
console.log(initialDashLang());
"""
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


@needs_node
@pytest.mark.parametrize(
    "stored,rendered,expected",
    [
        (None, "en", "en"),  # first visit on oncofiles.com: English, not Slovak
        (None, "sk", "sk"),  # ?lang=sk / the Slovak site entry
        (None, None, "en"),  # no rendered language: English
        (None, "de", "en"),
        ("sk", "en", "sk"),  # a stored choice wins
        ("en", "sk", "en"),
        ("xx", "en", "en"),  # a broken stored value is ignored
        ("throw", "sk", "sk"),  # storage off (private mode)
    ],
)
def test_first_language_follows_the_rendered_page(stored, rendered, expected):
    assert _initial(stored, rendered) == expected


def test_no_script_falls_back_to_slovak_when_nothing_is_stored():
    assert "var dashLang = initialDashLang();" in JS
    assert "getItem('oncofiles_lang') || 'sk'" not in JS
    assert "=== 'en' ? 'en' : 'sk'; } catch" not in DEMO_JS
    assert "document.documentElement.getAttribute('lang')" in DEMO_JS


def test_entry_language_from_the_url_is_remembered():
    init = JS[JS.index("var wantLang = params.get('lang');") :][:500]
    assert "dashLang = wantLang; entryLang = wantLang;" in init
    assert "localStorage.setItem('oncofiles_lang', wantLang)" in init


async def test_the_server_renders_the_dashboard_language(monkeypatch):
    """The other half: with the Slovak site on, the English host renders
    ``<html lang="en">`` for /dashboard and ``sk`` only for ``?lang=sk``."""
    from oncofiles import config, site_lang

    monkeypatch.setattr(config, "SK_SITE_URL", "https://zdravomat.sk")
    html = (SRC / "dashboard.html").read_text(encoding="utf-8")
    for query, lang in (("", "en"), ("lang=sk", "sk"), ("lang=en", "en")):
        action = site_lang.resolve("GET", "oncofiles.com", "/dashboard", query)
        assert action.kind == "serve" and action.lang == lang, (query, action)
        assert f'<html lang="{lang}"' in site_lang.render_page(html, action)

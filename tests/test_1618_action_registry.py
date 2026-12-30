"""The dashboard dispatcher calls only registered actions (#1618).

``ACTIONS`` in ``dashboard.js`` lists every function a ``data-action`` /
``data-change`` / ``data-input`` may name. The list must equal what the markup
and the script really use: a missing name breaks a button, an unused one
widens what injected markup could call.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

import oncofiles

SRC = Path(oncofiles.__file__).parent
ATTR = r"data-(?:action|change|input)"
# functions local to another function whose names are also ordinary strings
NOT_ACTIONS = {"button", "failed", "named", "ok", "open"}


def _js() -> str:
    return (SRC / "dashboard.js").read_text(encoding="utf-8")


def _names(spec: str) -> set[str]:
    return {one.strip().split("|")[0] for one in spec.split(";") if one.strip()}


def used_actions() -> set[str]:
    """Names in the markup, in ``setAttribute`` calls, and every string literal
    that names a function of the script (buttons built by a helper)."""
    js, html = _js(), (SRC / "dashboard.html").read_text(encoding="utf-8")
    used: set[str] = set()
    for spec in re.findall(ATTR + r'="([^"]+)"', html):
        used |= _names(spec)
    for name in re.findall(rf"(?:{ATTR}', *'|{ATTR}=\\?\")([A-Za-z]\w*)", js):
        used.add(name)
    functions = set(re.findall(r"^\s*(?:async )?function (\w+)", js, re.M))
    functions |= set(re.findall(r"window\.(\w+) *= *(?:async )?function", js))
    for spec in re.findall(r"'([A-Za-z]\w*(?:\|[^'\n]*)?(?:;[^'\n]*)?)'", js):
        used |= _names(spec) & functions
    return used - NOT_ACTIONS


def _registry() -> set[str]:
    block = re.search(
        r"var ACTIONS = Object\.assign\(Object\.create\(null\), \{(.*?)\}\);", _js(), re.S
    )
    assert block
    return set(re.findall(r"(\w+): 1", block.group(1)))


def test_the_registry_is_exactly_what_the_page_uses():
    assert _registry() == used_actions()


def test_every_action_the_demo_blocks_is_registered():
    block = re.search(r"DEMO_BLOCKED_ACTIONS = \{(.*?)\n    \};", _js(), re.S)
    assert set(re.findall(r"(\w+): 1", block.group(1))) <= _registry()


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_the_dispatcher_refuses_everything_else():
    js = _js()
    start = js.index("var ACTIONS = Object.assign")
    end = js.index("document.addEventListener('click'", start)
    code = f"""
      var calls = [];
      var window = {{ alert: () => calls.push('alert'), setLang: () => calls.push('setLang'),
                     constructor: () => calls.push('constructor') }};
      var DEMO = false;
      console.warn = () => {{}};
      {js[start:end]}
      window._dispatch('alert|1;constructor;__proto__;toString;hasOwnProperty', null);
      ACTIONS.setLang = 1;
      window._dispatch('setLang', null);
      process.stdout.write(calls.join(','));
    """
    out = subprocess.run(["node", "-e", code], capture_output=True, text=True, check=True)
    assert out.stdout == "setLang"

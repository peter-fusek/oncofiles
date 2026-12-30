"""#1618: a link an assistant stored has a readable host, and the dashboard asks
before it opens one."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from oncofiles import artifacts, care_workspace, link_check, outreach

SRC = Path(link_check.__file__).parent
JS = (SRC / "dashboard.js").read_text(encoding="utf-8")
HTML = (SRC / "dashboard.html").read_text(encoding="utf-8")

MISLEADING = [
    "https://bank.example@other.example/x",
    "https://user:pw@other.example/",
    "https://other.example\\@bank.example/",
    "https:///no-host",
    "https://localhost/x",
    "javascript:alert(1)",
    "ftp://files.example/x",
]


@pytest.mark.parametrize("value", MISLEADING)
def test_a_misleading_link_is_never_stored(value):
    assert link_check.problem(value) and link_check.problem(value, schemes=link_check.WEB)
    with pytest.raises(artifacts.ArtifactError):
        artifacts.url(value)
    with pytest.raises(care_workspace.CareError):
        care_workspace.url("source_url", value)
    with pytest.raises(outreach.OutreachError):
        outreach._url("contact_source_url", value)


def test_a_source_may_be_plain_http_an_artifact_may_not():
    source = "http://hospital.example/news?id=x"
    assert care_workspace.url("source_url", source) == source
    assert outreach._url("contact_source_url", source) == source
    with pytest.raises(artifacts.ArtifactError):
        artifacts.url(source)


def test_the_reason_never_repeats_the_link():
    assert all("example" not in link_check.problem(v) for v in MISLEADING)


# ── dashboard ─────────────────────────────────────────────────────────────


def test_the_question_names_both_brands_in_the_approved_words():
    dialog = HTML[HTML.index('id="assistant-link-overlay"') :]
    dialog = dialog[: dialog.index("Onboarding Wizard Modal")]
    for text in (
        'data-sk="Otvoriť odkaz mimo Zdravomatu?" data-en="Open a link outside Oncofiles?"',
        'data-sk="Tento odkaz uložil asistent. Vedie na stránku"',
        'data-en="This link was saved by an assistant. It leads to"',
        'data-sk="Otvoriť" data-en="Open"',
        'data-sk="Zrušiť" data-en="Cancel"',
        'rel="noopener noreferrer"',
    ):
        assert text in dialog


def test_the_artifacts_card_has_no_plain_link():
    block = JS[JS.index("function renderArtifacts") : JS.index("async function loadArtifacts")]
    assert "assistantLink(a.url)" in block
    assert ".href" not in block and "createElement('a')" not in block


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_only_a_plain_https_link_can_be_opened_and_the_host_is_the_real_one():
    source = re.search(r"    function safeAssistantUrl\(value\) \{.*?\n    \}\n", JS, re.S).group(0)
    values = [
        *MISLEADING,
        "http://plain.example/",
        "",
        None,
        "https://Good.example:8443/a?b=c",
        "https://b\u0430nk.example/",  # a Cyrillic letter
    ]
    script = f"{source}\nconsole.log(JSON.stringify({json.dumps(values)}.map(function (v) {{"
    script += " var u = safeAssistantUrl(v); return u && u.host; })));"
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    hosts = dict(zip(map(str, values), json.loads(out.stdout), strict=True))
    assert hosts.pop("https://Good.example:8443/a?b=c") == "good.example:8443"
    assert hosts.pop("https://b\u0430nk.example/").startswith("xn--")
    # a browser reads a backslash as a slash: the shown host is where it leads
    assert hosts.pop("https://other.example\\@bank.example/") == "other.example"
    assert hosts.pop("https://localhost/x") == "localhost"
    assert hosts.pop("https:///no-host") == "no-host"
    assert not any(hosts.values())

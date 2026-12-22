"""#1392: the generated MCP tool reference and the tool counts in public copy.

``docs/mcp-reference.md`` and the Markdown copies of the builder docs page are
rendered from the code by ``scripts/render_mcp_reference.py``; this test fails
when a committed file differs (run the script to update them).
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from oncofiles import builders_docs, mcp_reference
from oncofiles.human_only import live_actions
from oncofiles.sharing import VIEWER_TOOLS
from oncofiles.tool_surface import USER_TOOL_TITLES, USER_TOOLS

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "render_mcp_reference.py"


async def test_committed_reference_matches_the_live_surface():
    expected = await mcp_reference.render_live()
    committed = mcp_reference.REFERENCE_PATH.read_text(encoding="utf-8")
    assert committed == expected, "docs/mcp-reference.md is stale: run " + str(SCRIPT.name)


def test_committed_builders_markdown_matches_the_page_source():
    for lang, path in builders_docs.MD_PATHS.items():
        assert path.read_text(encoding="utf-8") == builders_docs.markdown(lang), path.name


def test_script_check_passes_on_the_committed_files():
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--check"], capture_output=True, text=True, cwd=ROOT
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "up to date" in result.stdout


def test_script_check_fails_on_drift(monkeypatch, tmp_path):
    """--check exits 1 and writes nothing when a file differs."""
    sys.path.insert(0, str(SCRIPT.parent))
    try:
        import render_mcp_reference as script
    finally:
        sys.path.pop(0)
    stale = tmp_path / "mcp-reference.md"
    stale.write_text("stale\n", encoding="utf-8")
    monkeypatch.setattr(mcp_reference, "REFERENCE_PATH", stale)
    monkeypatch.setattr(mcp_reference, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(builders_docs, "MD_PATHS", {})
    assert script.main(["--check"]) == 1
    assert stale.read_text(encoding="utf-8") == "stale\n"


def test_every_user_tool_appears_once_and_no_operator_tool():
    text = mcp_reference.REFERENCE_PATH.read_text(encoding="utf-8")
    sections = re.findall(r"^## ([a-z_]+)$", text, flags=re.M)
    assert sorted(sections) == sorted(USER_TOOLS)
    assert len(sections) == len(set(sections))
    for name in USER_TOOLS:
        assert f"**{USER_TOOL_TITLES[name]}**" in text, name
    for name in ("query_db", "erase_patient", "gdrive_set_folder", "revoke_patient_tokens"):
        assert f"## {name}\n" not in text


def test_callers_follow_the_viewer_set():
    text = mcp_reference.REFERENCE_PATH.read_text(encoding="utf-8")
    for name in USER_TOOLS:
        block = text.partition(f"\n## {name}\n")[2].partition("\n## ")[0]
        who = re.search(r"^- Who may call: (.+)$", block, flags=re.M).group(1)
        assert who == ("caregiver, viewer" if name in VIEWER_TOOLS else "caregiver"), name


def test_reference_lists_human_only_and_the_count():
    text = mcp_reference.REFERENCE_PATH.read_text(encoding="utf-8")
    # #1591: the count a caller sees before sign-in, and how many more the
    # reference describes (the signed-in-only tools), both generated
    assert f"lists **{mcp_reference.user_tool_count()} tools** before sign-in" in text
    extra = mcp_reference.signed_in_only_tools()
    assert extra and f"describes {len(USER_TOOLS)}: {len(extra)} more" in text
    for name in extra:
        assert f"`{name}`" in text
    for action in live_actions():
        assert f"| {action.en} |" in text


def test_hand_written_tool_counts_in_public_copy_match_the_user_surface():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    counts = re.findall(r"(\d+) MCP tools", readme)
    assert counts and all(int(c) == mcp_reference.user_tool_count() for c in counts), counts


def test_the_public_count_is_the_catalogue_before_sign_in():
    """#1591: public copy said 110 tools while an anonymous ``tools/list``
    listed 106. The count is the user surface without the tools that are
    listed only after sign-in (the same set the anonymous-catalogue test
    uses, ``tests/test_1004_anon_tools_list.py``)."""
    from oncofiles import health_facts
    from oncofiles.tool_surface import FEATURE_GATED_TOOLS, SIGNED_IN_ONLY_TOOLS

    assert set(health_facts.TOOLS) == SIGNED_IN_ONLY_TOOLS <= USER_TOOLS
    assert set(FEATURE_GATED_TOOLS) >= SIGNED_IN_ONLY_TOOLS
    assert mcp_reference.user_tool_count() == len(USER_TOOLS) - len(SIGNED_IN_ONLY_TOOLS)
    assert mcp_reference.signed_in_only_tools() == sorted(SIGNED_IN_ONLY_TOOLS)

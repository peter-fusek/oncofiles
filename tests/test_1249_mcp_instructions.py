"""The MCP server instructions describe printed data, not clinical analysis (#1249)."""

from __future__ import annotations

from oncofiles import server


def test_instructions_say_we_do_not_interpret():
    text = server._MCP_INSTRUCTIONS
    assert "does not \\\ninterpret" not in text  # one sentence, wrapped by the backslash
    assert "Oncofiles does not interpret values" in " ".join(text.split())
    assert 'flag_source: "generic"' in text


def test_no_wording_that_invites_clinical_analysis():
    text = " ".join(server._MCP_INSTRUCTIONS.split()).lower()
    for phrase in ("clinical observation", "trend analysis", "lab ranges", "chemo protocols"):
        assert phrase not in text, phrase

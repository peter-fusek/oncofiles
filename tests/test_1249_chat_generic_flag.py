"""The chat never passes a generic-range flag off as the lab's own (#1249).

Synthetic data only.
"""

from __future__ import annotations

from oncofiles.chat import tools


def _point(flag, source):
    return {"at": "2031-04-02", "value": 7.5, "flag": flag, "flag_source": source}


def test_series_rows_spell_out_a_generic_flag():
    data = {"series": {"XQ": {"unit": "U/L", "values": [_point("H", "generic")]}}}
    assert "H, generic range" in tools.render_series(data)
    printed = {"series": {"XQ": {"unit": "U/L", "values": [_point("H", "printed")]}}}
    out = tools.render_series(printed)
    assert "| H |" in out and "generic range" not in out


def test_timeline_rows_spell_out_a_generic_flag():
    row = {"at": "2031-04-02", "kind": "lab", "title": "XQ", "value": 7.5, **_point("L", "generic")}
    assert "L, generic range" in tools.render_timeline({"rows": [row]})

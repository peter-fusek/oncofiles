"""``chat.tools.fit`` never changes the object it renders (#1052): citations
and grounding read the whole ``ToolResult.data`` after the model's text was
fitted into its byte budget. Synthetic data only."""

from __future__ import annotations

import copy
import json

from oncofiles.chat import tools as chat_tools


def _big() -> dict:
    rows = [{"id": i, "filename": f"doc{i:03d}.pdf", "document_date": f"2031-01-{i % 28 + 1:02d}"}
            for i in range(200)]  # fmt: skip
    return {"documents": rows, "nested": {"items": list(range(500))}}


def test_fit_trims_its_copy_and_leaves_the_input_untouched():
    data = _big()
    before = copy.deepcopy(data)
    text = chat_tools.fit(data, 2_000)
    assert len(text.encode()) <= 2_000
    assert "items omitted" in text or text.endswith("…(truncated)")
    assert data == before


def test_fit_under_budget_returns_the_same_json():
    data = {"documents": [{"id": 1, "filename": "a.pdf"}]}
    assert json.loads(chat_tools.fit(data, 10_000)) == data

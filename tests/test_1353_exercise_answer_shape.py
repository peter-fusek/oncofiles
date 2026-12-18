"""Exercise extraction (#1353): the answer parser is the lab extractor's
shared one, and every model call of a page carries the masked answer shape.

Locks: the accepted shapes (plain object, ```json fence, text around the
JSON, a reasoning block, a second JSON value, a bare list of items) and the
refused ones (blank, prose, a JSON value without the list, an unterminated
answer, also one holding a complete inner list); a refused answer leaves the
page not assessed and its part shows a masked shape; the shapes never hold a
word of the transcript or a digit; nothing of it reaches a persisted dry
report or a log line.

Everything is invented: an imaginary therapist's words, dates 2027 and later.
The model is mocked.
"""

from __future__ import annotations

import json
import logging

import pytest

from oncofiles.cloud_guard import local_only
from oncofiles.curated import dry_report
from oncofiles.curated import llm_extract as lab
from oncofiles.curated import llm_extract_exercise as lx
from oncofiles.curated import verifier_exercise as vx
from oncofiles.curated.llm_extract_call import AnswerError

ITEM = {
    "name_as_spoken": "Mostík",
    "evidence": "Mostík, desať opakovaní, panvu hore.",
    "offset": "00:03:12",
}
OBJ = json.dumps({"exercises": [ITEM]}, ensure_ascii=False)
SECRET_WORDS = ("Mostík", "desať", "opakovaní", "panvu", "Zuzka")


@pytest.mark.parametrize(
    "answer",
    [
        OBJ,
        f"```json\n{OBJ}\n```",
        f"Tu je výsledok:\n{OBJ}\nHotovo.",
        f"<think>krátko</think>{OBJ}",
        f'{OBJ}\n{{"note": "druhý objekt"}}',
        f'{{"note": "prvý"}}\n{OBJ}',
        json.dumps([ITEM], ensure_ascii=False),
    ],
    ids=["plain", "fence", "prose_around", "think", "second_value", "first_value_other", "list"],
)
def test_accepted_shapes(answer):
    assert lx.parse_answer(answer) == {"exercises": [ITEM]}


@pytest.mark.parametrize(
    ("answer", "kind"),
    [
        ("", "empty"),
        ("<think>x</think>   ", "empty"),
        ("Žiadne cvičenia som nenašiel.", "json_decode"),
        ('{"cviky": []}', "schema_shape"),
        ('{"result": {"exercises": []}}', "schema_shape"),
        (OBJ[:-3], "json_decode"),
        (
            '{"exercises": [{"name_as_spoken": "Mostík", "instructions": ["Ľahni si."], '
            '"evidence": "Mostík, des',
            "json_decode",
        ),
        ('{"exercises": [{"name_as_spoken": "Mostík"}, {"evidence": "x"', "json_decode"),
    ],
    ids=["blank", "think_only", "prose", "other_key", "nested", "cut", "cut_inner_list", "cut_2"],
)
def test_refused_shapes(answer, kind):
    with pytest.raises(AnswerError) as err:
        lx.parse_answer(answer)
    assert err.value.kind == kind


def test_the_lab_parser_keeps_its_verdicts():
    """The shared parser's default (lab) path is unchanged: a complete list
    inside an unterminated answer still decodes there."""
    cut = '{"facts": [{"label_as_printed": "X", "tags": ["a"]'
    assert lab.parse_answer(cut) == ["a"]
    with pytest.raises(AnswerError):
        lab.parse_answer(cut, whole_only=True)


def _no_secret(blob) -> None:
    dumped = json.dumps(blob, ensure_ascii=False)
    for word in SECRET_WORDS:
        assert word not in dumped, word
    for shape in _shapes(blob):
        for key in ("masked", "masked_tail"):
            assert not any(c.isdigit() and c != "9" for c in shape.get(key, "")), shape


def _shapes(blob):
    if isinstance(blob, dict):
        if "masked" in blob:
            yield blob
        for v in blob.values():
            yield from _shapes(v)
    elif isinstance(blob, list):
        for v in blob:
            yield from _shapes(v)


def test_answer_shape_is_masked():
    long = "Pre Zuzku 2027: " + OBJ + " " + ("panvu hore 12345 " * 80) + "koniec 678"
    shape = lx.answer_shape(long, "content")
    assert shape["field"] == "content" and shape["chars"] == len(long)
    assert shape["top_level"] == "object" and shape["json_values"] == 1
    assert shape["has_fence"] is False and shape["has_think"] is False
    assert "masked_tail" in shape and shape["masked_tail"].endswith("aaaaaa 999")
    assert '"exercises"' in shape["masked"] and '"name_as_spoken"' in shape["masked"]
    _no_secret(shape)


PAGE = "\n".join(
    [
        "[00:03:00] Speaker 1: Dobre, ideme na to.",
        "[00:03:12] Speaker 1: Mostík, desať opakovaní, panvu hore.",
    ]
)


def _chat(answer: str):
    def chat(system, user, info=None, **kw):
        if info is not None:
            info.update(finish_reason="stop", completion_tokens=3568, raw_content=answer)
        return answer

    return chat


def test_rejected_answer_shows_its_masked_shape_per_part(caplog):
    broken = '{"exercises": [{"name_as_spoken": "Mostík", "evidence": "Mostík, desať 10'
    caplog.set_level(logging.DEBUG)
    with local_only("test"):
        out = lx.extract_document([(1, PAGE)], chat=_chat(broken))
    assert out["pages_not_assessed"] == [1]
    assert out["error_kinds"] == {"json_decode": 1}
    diag = out["page_diagnostics"]["1"]
    assert "answer" not in diag  # per part only
    (part,) = diag["parts"]
    assert part["items_returned"] is None and part["error_kind"] == "json_decode"
    assert part["finish"] == "stop" and part["completion_tokens"] == 3568
    assert part["answer"]["top_level"] == "none" and part["answer"]["json_values"] == 0
    _no_secret(out)
    for record in caplog.records:
        msg = record.getMessage()
        assert "aaaa" not in msg and "Mostík" not in msg


def test_each_split_part_carries_its_own_shape():
    filler = [f"[{vx.hms(m * 20)}] Speaker 2: Dobre." for m in range(60)]
    page = "\n".join([*filler, "[00:30:00] Speaker 1: Mostík, desať opakovaní, panvu hore."])
    seen = {"n": 0}

    def chat(system, user, info=None, **kw):
        seen["n"] += 1
        answer = '{"exercises": []}' if "Mostík" not in user else "Mostík: desať 10"
        if info is not None:
            info.update(finish_reason="stop", raw_content=answer)
        return answer

    with local_only("test"):
        out = lx.extract_document([(1, page)], chat=chat)
    diag = out["page_diagnostics"]["1"]
    assert diag["split"] is True and out["pages_not_assessed"] == [1]
    parts = diag["parts"]
    assert len(parts) == seen["n"] > 1
    *ok, last = parts
    assert all(p["answer"]["top_level"] == "object" and "error_kind" not in p for p in ok)
    assert last["error_kind"] == "json_decode" and last["answer"]["top_level"] == "none"
    _no_secret(out)


def test_shapes_never_reach_a_persisted_report():
    assert not {"exercise_preview", "exercise_extract"} & dry_report.KINDS
    for key in ("page_diagnostics", "parts", "answer", "masked", "masked_tail"):
        assert key not in dry_report.DOC_KEYS

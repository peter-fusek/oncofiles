"""Administrative events printed in documents (#1674 step 4): the dry run.

Every document, name and date here is invented (2027 and later); the model is
mocked."""

from __future__ import annotations

import json

import pytest

from oncofiles import config, tool_surface
from oncofiles.cloud_guard import CloudForbiddenError, local_only
from oncofiles.curated import llm
from oncofiles.curated import llm_extract_admin as lx
from oncofiles.persistent_oauth import _verified_caller_is_admin
from oncofiles.tools import admin_extract as tool
from oncofiles.tools import curated as cur
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_1353_exercise_extract import _Ctx, _doc

OTHER_UUID = "00000000-0000-4000-8000-000000016744"
DOB = "2027-01-02"
LEAVE, EXTENDED, BENEFIT, DECISION, FIT, NOTHING = (p for p, _ in lx.EXAMPLES)
ANSWERS = dict(lx.EXAMPLES)


def model_chat(system, user, info=None, **kw):
    assert (
        system.removesuffix(lx.JSON_NOTE) == lx.SYSTEM_PROMPT
        and kw.get("caller", lx.CALLER) == lx.CALLER
    )
    if info is not None:
        info["finish_reason"] = "stop"
    items = [it for page, a in lx.EXAMPLES if page in user for it in a[lx.KIND]]
    return json.dumps({lx.KIND: items}, ensure_ascii=False)


def _verify(raw: dict, page: str):
    cand, why = lx.normalize_item(raw)
    assert cand is not None, why
    return lx.verify_item(cand, page, {DOB})


def test_every_worked_example_verifies_without_a_single_drop():
    assert len(lx.SYSTEM_PROMPT) < lx.MAX_SYSTEM_PROMPT_CHARS
    for page, answer in lx.EXAMPLES:
        for raw in answer[lx.KIND]:
            item, dropped = _verify(raw, page)
            assert item is not None and not dropped, dropped
            assert [bool(item[f]) for f in lx.DATE_FIELDS] == [bool(raw[f]) for f in lx.DATE_FIELDS]
    item, _ = _verify(ANSWERS[LEAVE][lx.KIND][0], LEAVE)
    assert (item["valid_from"], item["valid_until"]) == ("2031-04-05", "2031-04-19")


def test_a_date_counts_only_when_it_is_printed_with_the_event():
    raw = ANSWERS[LEAVE][lx.KIND][0]
    # printed on the page, but not in the quoted lines
    item, dropped = _verify({**raw, "date_lines": []}, LEAVE)
    assert item["valid_until"] is None and dropped == {"valid_until:not_in_evidence": 1}
    # an invented date line does not help
    item, _ = _verify({**raw, "date_lines": ["Koniec: 19.04.2031"]}, LEAVE)
    assert item["valid_until"] is None
    # a computed date, a birth date, an unreadable one
    _, dropped = _verify({**raw, "valid_until": "30.04.2031"}, LEAVE)
    assert dropped == {"valid_until:not_in_evidence": 1}
    _, dropped = _verify(
        {**raw, "event_date": "02.01.2027", "date_lines": ["Dátum narodenia: 02.01.2027"]}, LEAVE
    )
    assert dropped["event_date:birth_date"] == 1
    _, dropped = _verify({**raw, "valid_until": "o dva týždne"}, LEAVE)
    assert dropped == {"valid_until:unparsed": 1}
    # an issuer nobody printed is left out, the event stays
    item, dropped = _verify({**raw, "issued_by": "MUDr. Iná"}, LEAVE)
    assert item["issued_by"] is None and dropped == {"issued_by:not_on_page": 1}


def test_an_event_without_printed_words_or_any_date_is_dropped():
    raw = ANSWERS[EXTENDED][lx.KIND][0]
    item, dropped = _verify({**raw, "evidence": "PN trvá do 14.5.2031"}, EXTENDED)
    assert item is None and dropped == {"item:evidence_not_on_page": 1}
    item, dropped = _verify({**raw, "valid_until": None}, EXTENDED)
    assert item is None and dropped == {"item:no_date": 1}
    for bad, why in (
        ("text", "not_an_object"), ({**raw, "kind": "holiday"}, "bad_code"),
        ({**raw, "action": "paused"}, "bad_code"), ({**raw, "evidence": " "}, "no_evidence"),
    ):  # fmt: skip
        assert lx.normalize_item(bad) == (None, why)


def test_a_period_ending_before_it_starts_loses_both_dates():
    page = "PN od 19.4.2031 do 5.4.2031, vystavené 6.4.2031"
    raw = lx._item(kind="sick_leave", action="started", event_date="6.4.2031",
                   valid_from="19.4.2031", valid_until="5.4.2031", evidence=page)  # fmt: skip
    item, dropped = _verify(raw, page)
    assert (item["event_date"], item["valid_from"], item["valid_until"]) == (
        "2031-04-06", None, None,
    )  # fmt: skip
    assert dropped == {"valid_until:before_start": 1}


def test_compare_with_the_record():
    def row(**dates):
        return {"kind": "sick_leave", "action": "extended",
                **dict.fromkeys(lx.DATE_FIELDS), **dates}  # fmt: skip

    printed = row(event_date="2031-04-20", valid_until="2031-05-14")
    assert lx.compare(printed, []) == "new"
    assert lx.compare(printed, [row(valid_until="2031-05-14")]) == "adds_date"
    assert lx.compare(printed, [printed]) == "matches"
    other_end = row(event_date="2031-04-20", valid_until="2031-05-20")
    assert lx.compare(printed, [other_end]) == "differs"
    assert lx.compare(printed, [{**printed, "action": "ended"}]) == "new"
    assert lx.compare(printed, [row(valid_until="2031-03-01")]) == "new"


def test_the_model_is_called_only_inside_a_local_only_job():
    with pytest.raises(CloudForbiddenError):
        lx.extract_page(LEAVE, page_number=1, chat=model_chat)
    with local_only("test"):
        pages = list(enumerate((LEAVE, LEAVE, NOTHING), 1))
        out = lx.extract_document(pages, birth_dates={DOB}, chat=model_chat)
    assert (out["candidates"], out["kept"]) == (2, 1)
    assert out["dropped"] == {"item:duplicate": 1} and out["pages_not_assessed"] == []


def test_a_bad_answer_leaves_the_page_not_assessed():
    def broken(system, user, info=None, **kw):
        return "sorry"

    with local_only("test"):
        out = lx.extract_document([(1, LEAVE)], chat=broken)
    assert out["pages_not_assessed"] == [1] and out["items"] == []


def test_dates_in_words_with_slashes_and_bold_text_are_read_as_printed():
    page = ("## Rozhodnutie\nPri dočasnej pracovnej\nneschopnosti vzniknutej **3. mája 2031** "
            "má nárok. Platí do 7/8/2031.")  # fmt: skip
    raw = lx._item(kind="sick_leave", action="started", valid_from="3. mája 2031",
                   valid_until="7/8/2031", date_lines=["Platí do 7/8/2031."],
                   evidence="pracovnej neschopnosti vzniknutej 3. mája 2031")  # fmt: skip
    item, dropped = _verify(raw, page)
    assert (item["valid_from"], item["valid_until"]) == ("2031-05-03", "2031-08-07")
    assert not dropped
    # another day, an unknown word or a year of two digits is never read
    for wrong in ("4. mája 2031", "3. hocičo 2031", "7/8/31"):
        item, dropped = _verify({**raw, "valid_from": wrong}, page)
        assert item["valid_from"] is None and sum(dropped.values()) == 1


def test_a_decision_may_also_say_when_the_leave_began():
    with local_only("test"):
        out = lx.extract_document([(1, DECISION), (2, FIT)], birth_dates={DOB}, chat=model_chat)
    expected = [*ANSWERS[DECISION][lx.KIND], *ANSWERS[FIT][lx.KIND]]
    assert out["dropped"] == {} and len(out["items"]) == len(expected)
    for item, raw in zip(out["items"], expected, strict=True):
        assert (item["kind"], item["action"]) == (raw["kind"], raw["action"])
        assert {f for f in lx.DATE_FIELDS if item[f]} == {f for f in lx.DATE_FIELDS if raw[f]}


@pytest.mark.parametrize("recovers", [True, False])
def test_an_answer_that_is_no_json_is_asked_for_once_more(recovers):
    seen = []

    def chat(system, user, info=None, **kw):
        seen.append(system)
        good = model_chat(system, user, info, **kw)
        return '{"events": [{"kind": ' if len(seen) == 1 or not recovers else good

    with local_only("test"):
        out = lx.extract_document([(1, FIT)], chat=chat)
    assert seen == [lx.SYSTEM_PROMPT, lx.SYSTEM_PROMPT + lx.JSON_NOTE]
    assert [a["masked"] for a in out["bad_answers_masked"]] == ['{"events": [{"kind": ']
    assert out["pages_not_assessed"] == ([] if recovers else [1])
    assert out["error_kinds"] == ({} if recovers else {"json_decode": 1})
    assert len(out["items"]) == int(recovers)


def test_a_dropped_quote_is_reported_without_a_word_of_the_page():
    raw = {**ANSWERS[EXTENDED][lx.KIND][0], "evidence": "PN trvá do 14.5.2031"}

    def chat(system, user, info=None, **kw):
        info["finish_reason"] = "stop"
        return json.dumps({lx.KIND: [raw]}, ensure_ascii=False)

    with local_only("test"):
        out = lx.extract_document([(1, EXTENDED)], chat=chat)
    assert out["items"] == [] and out["bad_answers_masked"] == []
    (quote,) = out["dropped_quotes_masked"]
    assert not set(quote) - set("a9. ")


# ── the tool ─────────────────────────────────────────────────────────────


@pytest.fixture
async def env(db, monkeypatch):
    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", "http://local.invalid/v1")
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL", "mock-model")
    monkeypatch.setattr(llm, "chat", model_chat)
    monkeypatch.setattr(cur, "_reocr_jobs", {})
    monkeypatch.setattr(cur, "_readme_births", {PRIMARY_TEST_UUID: {DOB}, OTHER_UUID: {DOB}})
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name) VALUES (?, ?, ?)",
        (OTHER_UUID, "other-admin-extract", "Other Invented"),
    )
    await _doc(db, 9101, PRIMARY_TEST_UUID, LEAVE, category="admin")
    await _doc(db, 9102, PRIMARY_TEST_UUID, EXTENDED, category="report")
    await _doc(db, 9103, OTHER_UUID, BENEFIT, category="admin")
    async with db.db.execute(
        "SELECT slug FROM patients WHERE patient_id = ?", (PRIMARY_TEST_UUID,)
    ) as c:
        slug = (await c.fetchone())[0]
    token = _verified_caller_is_admin.set(True)
    yield {"db": db, "ctx": _Ctx(db), "slug": slug}
    _verified_caller_is_admin.reset(token)


async def _run(env, ids):
    out = json.loads(await tool.curated_admin_extract_preview(env["ctx"], ids, env["slug"]))
    if task := cur._reocr_jobs.get(PRIMARY_TEST_UUID, {}).get("task"):
        await task
    return out, cur._reocr_jobs.get(PRIMARY_TEST_UUID)


async def test_the_preview_reports_counts_and_writes_nothing(env):
    before = env["db"].db.total_changes
    out, job = await _run(env, [9101, 9102, 9103, 9199])
    assert out["kind"] == "admin_preview" and job["state"] == "done"
    assert env["db"].db.total_changes == before
    totals = job["report"]["totals"]
    assert totals["events"] == {"sick_leave:extended": 1, "sick_leave:started": 1}
    assert totals["dates"] == {"valid_from": 1, "valid_until": 2}
    assert totals["against_record"] == {"new": 2}
    # another patient's document looks like an unknown one
    skipped = [d["document_id"] for d in job["report"]["documents"] if d["result"] == "skipped"]
    assert skipped == [9103, 9199]
    text = json.dumps(job["report"], ensure_ascii=False, default=str)
    for leak in ("2031", "Vzorová", "PN predĺžená", "neschopnosť"):
        assert leak not in text


async def test_the_tool_is_for_the_operator_only(env):
    assert "curated_admin_extract_preview" in tool_surface.OPERATOR_TOOLS
    assert tool.KIND_PREVIEW in cur._NO_WRITE_KINDS and tool.KIND_PREVIEW in cur.STATUS_KINDS
    out = json.loads(await tool.curated_admin_extract_preview(env["ctx"], [9101], None))
    assert out == {"error": "patient_slug_required"}
    out = json.loads(
        await tool.curated_admin_extract_preview(env["ctx"], list(range(1, 12)), env["slug"])
    )
    assert out == {"error": "too_many"}
    token = _verified_caller_is_admin.set(False)
    try:
        out = json.loads(await tool.curated_admin_extract_preview(env["ctx"], [9101], env["slug"]))
    finally:
        _verified_caller_is_admin.reset(token)
    assert out == {"error": "forbidden"} and not cur._reocr_jobs

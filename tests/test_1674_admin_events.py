"""#1674: sick leave and other administrative events with a validity period.

What happened is stored, what holds is derived, and a date the record does not
know is named instead of guessed. Everything here is invented (2027).
"""

from __future__ import annotations

import json
from datetime import date

import pytest

from oncofiles import admin_events as ae
from oncofiles import data_rights
from tests import test_health_facts_tools as h
from tests.test_health_facts_tools import _env, hdb  # noqa: F401 - fixtures

A, B = h.A, h.B
ISSUER = "MUDr. Testovská"


def leave(ext: str, action: str, **kw) -> dict:
    words = {"started": "PN začala", "extended": "PN predĺžená", "ended": "PN ukončená"}
    base = {"external_id": ext, "kind": "sick_leave", "name_as_said": "PN", "action": action,
            "said_span": words.get(action, "rozhodnutie")}  # fmt: skip
    return base | kw


def row(n: int, action: str, day=None, start=None, until=None, kind="sick_leave") -> dict:
    return {"id": n, "kind": kind, "action": action, "event_date": day, "valid_from": start,
            "valid_until": until, "created_at": "2027-06-29"}  # fmt: skip


def period(rows, today=h.TODAY) -> list[tuple]:
    return [(p["state"], p["valid_from"], p["valid_until"], p["missing"])
            for p in ae.periods(rows, today)]  # fmt: skip


# ── the derived state ─────────────────────────────────────────────────────


def test_an_extension_alone_says_that_the_start_is_missing():
    got = period([row(1, "extended", "2027-06-20", until="2027-07-20")])
    assert got == [("active", None, "2027-07-20", ["valid_from"])]


def test_a_start_told_later_falls_into_its_place():
    rows = [
        row(1, "extended", "2027-06-20", until="2027-07-20"),
        row(2, "started", start="2027-05-10"),
    ]
    assert period(rows) == [("active", "2027-05-10", "2027-07-20", [])]
    assert period(rows[::-1]) == period(rows)  # the order of saving never matters


def test_the_newest_extension_moves_the_end_and_an_end_closes():
    rows = [
        row(1, "started", start="2027-05-10", until="2027-05-30"),
        row(2, "extended", "2027-05-30", until="2027-06-15"),
        row(3, "extended", "2027-06-15", until="2027-07-20"),
    ]
    assert period(rows) == [("active", "2027-05-10", "2027-07-20", [])]
    rows.append(row(4, "ended", "2027-06-28", until="2027-06-28"))
    assert period(rows) == [("ended", "2027-05-10", "2027-06-28", [])]
    rows.append(row(5, "started", start="2027-08-01"))  # a new leave, not the old one
    assert [p[:2] for p in period(rows)] == [("upcoming", "2027-08-01"), ("ended", "2027-05-10")]


def test_a_paper_that_ran_out_is_not_an_ended_leave():
    rows = [row(1, "started", start="2027-05-10", until="2027-06-10")]
    assert period(rows)[0][0] == "end_passed"
    assert period([row(1, "started", start="2027-05-10")])[0] == (
        "end_unknown", "2027-05-10", None, ["valid_until"],
    )  # fmt: skip


def test_two_decisions_are_two_periods_and_name_no_missing_date():
    rows = [
        row(1, "decided", "2027-02-01", start="2027-02-01", kind="benefit_decision"),
        row(2, "decided", "2027-05-01", start="2027-05-01", kind="benefit_decision"),
    ]
    assert [(p[1], p[3]) for p in period(rows)] == [("2027-05-01", []), ("2027-02-01", [])]


# ── saving through health_facts_save ──────────────────────────────────────


async def test_save_asks_for_the_missing_start_and_the_answer_completes_it(hdb):  # noqa: F811
    with h.oauth(h.OWNER):
        out = await h.save(hdb, [
            h.hgb_item(),
            leave("e-1", "extended", when_iso="2027-06-20", valid_until="2027-07-20",
                  issued_by=ISSUER, document_form="electronic"),
        ])  # fmt: skip
        items = out["data"]["items"] if "data" in out else out["items"]
        assert [r["index"] for r in items] == [0, 1]
        assert [r["outcome"] for r in items] == ["stored", "stored"]
        got = items[1]
        assert got["missing"] == ["valid_from"] and got["hint"] == ae.MISSING_HINT
        assert got["valid_from"] is None and got["now"]["state"] == "active"
        second = await h.save(hdb, [leave("e-2", "started", when_iso="2027-05-10")])
        items = second["data"]["items"] if "data" in second else second["items"]
        assert "missing" not in items[0]
        assert items[0]["valid_from"] == "2027-05-10"
        assert items[0]["date_sources"]["valid_from"] == "derived"
    (now,) = await ae.current(hdb, A, h.TODAY)
    assert (now["valid_from"], now["valid_until"], now["missing"]) == (
        "2027-05-10", "2027-07-20", [],
    )  # fmt: skip
    assert now["label"]["sk"].startswith("Práceneschopnosť") and now["source"] == "said"
    assert now["verification"] == "unverified"
    rows = [r for r in await hdb.admin_event_rows(patient_id=A) if r["action"] == "extended"]
    assert ISSUER.encode() not in bytes(rows[0]["text_enc"])
    assert ISSUER not in json.dumps({k: str(v) for k, v in rows[0].items() if k != "text_enc"})
    assert ae.view(ae.periods(rows, h.TODAY)[0], A)["issued_by"] == ISSUER
    assert await h._all(hdb, "SELECT 1 FROM chat_statements WHERE kind = 'sick_leave'") == []


async def _one(db, item: dict, call=None) -> dict:
    out = await (call or h.save)(db, [item])
    return (out.get("data") or out)["items"][0]


async def test_replay_duplicate_and_reused_id(hdb):  # noqa: F811
    item = leave("e-1", "extended", when_iso="2027-06-20", valid_until="2027-07-20")
    with h.oauth(h.OWNER):
        assert (await _one(hdb, item, h.preview))["would_save"] is True
        assert await h._all(hdb, "SELECT 1 FROM admin_events") == []
        first = await _one(hdb, item)
        assert (await _one(hdb, item))["outcome"] == "replayed"
        again = await _one(hdb, item | {"external_id": "e-9"})
        assert (again["outcome"], again["statement_id"]) == ("duplicate", first["statement_id"])
        reused = await _one(hdb, item | {"valid_until": "2027-07-21"})
        assert reused["reason"] == "external_id_reused"
    assert len(await h._all(hdb, "SELECT 1 FROM admin_events")) == 1


@pytest.mark.parametrize(
    ("change", "reason", "field"),
    [
        ({"action": None}, "missing_field", "action"),
        ({"valid_until": "o týždeň"}, "date_ambiguous", "valid_until"),
        ({"valid_until": "20.7.2027"}, "date_ambiguous", "valid_until"),
        ({"valid_from": "2027-07-21", "valid_until": "2027-07-20"}, "date_ambiguous", None),
        ({"valid_until": "2057-07-20"}, "date_ambiguous", "valid_until"),
        ({"value_as_said": "5"}, "unknown_field", "value_as_said"),
        ({"when_iso": "2027-06"}, "date_ambiguous", "when_as_said"),
        ({"said_span": "PN, r. č. 275203/0004"}, "birth_number", "said_span"),
    ],
)
async def test_a_bad_item_is_not_saved_and_stops_no_other(hdb, change, reason, field):  # noqa: F811
    bad = {k: v for k, v in (leave("e-1", "extended") | change).items() if v is not None}
    with h.oauth(h.OWNER):
        out = await h.save(hdb, [bad, leave("e-2", "started", when_iso="2027-05-10")])
    items = (out.get("data") or out)["items"]
    assert items[0]["reason"] == reason and items[1]["outcome"] == "stored"
    if field:
        assert items[0]["field"] == field
    assert len(await h._all(hdb, "SELECT 1 FROM admin_events")) == 1


async def test_retract_and_isolation(hdb):  # noqa: F811
    with h.oauth(h.OWNER):
        eid = (await _one(hdb, leave("e-1", "started", when_iso="2027-05-10")))["statement_id"]
    with h.oauth(h.OTHER, grant="grant-uuid-1674-b"):
        out = await h.retract(hdb, reason="wrong", statement_ids=[eid])
        assert (out.get("data") or out)["results"][0]["result"] == "not_found"
    assert await ae.current(hdb, B, h.TODAY) == []
    with h.oauth(h.OWNER):
        out = await h.retract(hdb, reason="wrong", external_ids=["e-1"])
        assert (out.get("data") or out)["results"][0]["result"] == "retracted"
    assert await ae.current(hdb, A, h.TODAY) == []
    assert len(await h._all(hdb, "SELECT 1 FROM admin_events")) == 1  # kept, withdrawn


# ── reading ───────────────────────────────────────────────────────────────


async def test_the_read_tools_show_it_to_the_caregiver_only(hdb, monkeypatch):  # noqa: F811
    from oncofiles.tools import clinical_facts, visit_brief

    with h.oauth(h.OWNER):
        await _one(hdb, leave("e-1", "extended", when_iso="2027-06-20", valid_until="2027-07-05"))
        out = await h.summary(hdb, focus="admin")
        section = (out.get("data") or out)["sections"]["administrative"]
        got = dict(zip(section["columns"], section["rows"][0], strict=True))
        assert got["missing"] == ["valid_from"] and got["valid_until"] == "2027-07-05"
    ctx = h._Ctx(hdb)
    for tool in (clinical_facts.patient_overview, clinical_facts.timeline):
        assert json.loads(await tool(ctx))["administrative"][0]["kind"] == "sick_leave"
    assert "administrative" not in json.loads(await clinical_facts.timeline(ctx, kinds=["lab"]))
    brief = await visit_brief.build_brief(hdb, A, today=h.TODAY, include_questions=True)
    assert brief["administrative"][0]["valid_until"] == "2027-07-05"
    assert (await visit_brief.build_brief(hdb, A, today=h.TODAY))["administrative"] == []
    monkeypatch.setattr(ae, "may_see", lambda _pid: False)
    for tool in (clinical_facts.patient_overview, clinical_facts.timeline):
        assert "administrative" not in json.loads(await tool(ctx))


def test_what_the_visit_brief_shows():
    today = date(2027, 7, 1)
    for state, until, shown in (
        ("active", "2027-09-10", True), ("end_unknown", None, True), ("ended", "2027-06-30", False),
        ("end_passed", "2027-06-20", True), ("end_passed", "2027-05-20", False),
    ):  # fmt: skip
        assert ae.worth_showing({"state": state, "valid_until": until}, today) is shown


async def test_export_opens_the_text_and_hides_the_hashes(hdb):  # noqa: F811
    with h.oauth(h.OWNER):
        await _one(hdb, leave("e-1", "started", when_iso="2027-05-10", issued_by=ISSUER))
    (stored,) = await h._all(hdb, "SELECT * FROM admin_events")
    out = ae.export_row(stored, A)
    assert out["text"]["issued_by"] == ISSUER and "text_enc" not in out and "row_uuid" not in out
    assert ae.open_text(stored, B) is None  # sealed for its own record
    rule = next(r for r in data_rights.REGISTRY if r.table == "admin_events")
    exported = data_rights.exported_columns(rule, list(stored))
    assert not {"text_enc", "created_by", "reviewed_by"} & set(exported)
    assert not [c for c in exported if c.endswith("_hash")]


# ── the person decides on the dashboard card ──────────────────────────────


async def _decide(db, sid: str, action: str, corrections=None, version=None, pid=A):
    from oncofiles import confirmation_card as card

    prepared = await card.prepare(
        db, pid, statement_id=sid, action=action, corrections=corrections, expected_version=version
    )
    return await card.apply(db, pid, prepared, agent="dashboard:synthetic")


async def test_the_card_confirms_corrects_and_dismisses(hdb):  # noqa: F811
    from oncofiles import confirmation_card as card

    with h.oauth(h.OWNER):
        for item in (
            leave("e-1", "started", when_iso="2027-05-10"),
            leave("e-2", "extended", when_iso="2027-06-20", valid_until="2027-07-20",
                  issued_by=ISSUER),
            leave("e-3", "ended", when_iso="2027-06-30"),
        ):  # fmt: skip
            await _one(hdb, item)
    items = {i["admin"]["action"]: i for i in (await card.pending(hdb, A))["items"]}
    assert set(items) == {"started", "extended", "ended"}
    assert items["extended"]["admin"]["issued_by"] == ISSUER
    assert "said_span" not in json.dumps(items)

    sid = items["extended"]["statement_id"]
    for bad, code in (
        ({"valid_until": "20.7."}, "invalid_period"),
        ({"valid_from": "2027-08-01"}, "invalid_period"),
        ({"value": "5"}, "bad_request"),
        ({"valid_until": "2027-07-20"}, "bad_request"),
    ):
        with pytest.raises(card.CardError) as err:
            await card.prepare(hdb, A, statement_id=sid, action="correct", corrections=bad,
                               expected_version=1)  # fmt: skip
        assert err.value.code == code
    with pytest.raises(card.CardError) as err:
        await _decide(hdb, sid, "confirm", pid=B)
    assert err.value.code == "not_found"

    assert (await _decide(hdb, items["started"]["statement_id"], "confirm"))[
        "result"
    ] == "confirmed"
    out = await _decide(hdb, sid, "correct", {"valid_until": "2027-07-25"}, version=1)
    assert out["result"] == "corrected"
    # a confirmed start does not make the assistant's end look confirmed
    assert items["extended"]["flags"] == ["date_resolved_by_assistant"]
    assert (await _decide(hdb, items["ended"]["statement_id"], "dismiss"))["result"] == "dismissed"
    (now,) = await ae.current(hdb, A, h.TODAY)
    assert (now["state"], now["valid_from"], now["valid_until"]) == (
        "active", "2027-05-10", "2027-07-25",
    )  # fmt: skip
    assert now["verification"] == "corrected" and "person" in now["verification_label"]["en"]
    assert (await card.pending(hdb, A))["items"] == []
    with pytest.raises(card.CardError) as err:
        await _decide(hdb, sid, "dismiss")
    assert err.value.code == "already_decided"
    assert await ae.retract(hdb, patient_id=A, event_uuid=sid, reason="wrong") == "not_retractable"
    row = await hdb.admin_event_by_uuid(patient_id=A, event_uuid=sid)
    assert json.loads(row["corrected_from_json"])["valid_until"] == "2027-07-20"


async def test_a_decision_on_an_older_version_changes_nothing(hdb):  # noqa: F811
    from oncofiles import confirmation_card as card

    with h.oauth(h.OWNER):
        sid = (await _one(hdb, leave("e-1", "started", when_iso="2027-05-10")))["statement_id"]
    first = await card.prepare(hdb, A, statement_id=sid, action="dismiss", corrections=None,
                               expected_version=1)  # fmt: skip
    await _decide(hdb, sid, "confirm")
    with pytest.raises(card.CardError) as err:
        await card.apply(hdb, A, first, agent="dashboard:synthetic")
    assert err.value.code == "conflict"
    assert (await ae.current(hdb, A, h.TODAY))[0]["verification"] == "verified"


def test_the_dashboard_names_every_kind_and_action():
    from pathlib import Path

    from oncofiles import vocab

    js = Path(ae.__file__).with_name("dashboard.js").read_text(encoding="utf-8")
    for kind in ae.KINDS:
        sk, en = (vocab.label("admin_event_kind", kind, lang) for lang in ("sk", "en"))
        assert f"{kind}: ['{sk}', '{en}']" in js
    for action in ae.ACTIONS:
        assert f"{action}: ['" in js


async def test_the_demo_item_has_the_shape_of_a_real_one(hdb):  # noqa: F811
    from oncofiles import confirmation_card as card
    from oncofiles import demo_dashboard

    with h.oauth(h.OWNER):
        await _one(hdb, leave("e-1", "started", when_iso="2027-05-10"))
    (real,) = (await card.pending(hdb, A))["items"]
    twin = demo_dashboard._health_facts_pending_demo()["items"][0]
    assert set(twin) == set(real) and set(twin["admin"]) == set(real["admin"])


async def test_a_period_is_confirmed_only_when_every_date_is(hdb):  # noqa: F811
    with h.oauth(h.OWNER):
        start = await _one(hdb, leave("e-1", "started", when_iso="2027-05-10"))
        more = await _one(hdb, leave("e-2", "extended", when_iso="2027-06-20",
                                     valid_until="2027-07-20"))  # fmt: skip
    await _decide(hdb, more["statement_id"], "confirm")
    (now,) = await ae.current(hdb, A, h.TODAY)
    assert now["verification"] == "unverified"  # the start is still only said
    assert "person" not in now["verification_label"]["en"]
    await _decide(hdb, start["statement_id"], "confirm")
    (now,) = await ae.current(hdb, A, h.TODAY)
    assert now["verification"] == "verified"


async def test_an_unconfirmed_last_event_keeps_the_period_unverified(hdb):  # noqa: F811
    with h.oauth(h.OWNER):
        for item in (
            leave("e-1", "started", when_iso="2027-05-10"),
            leave("e-2", "extended", when_iso="2027-06-01", valid_until="2027-07-20"),
        ):
            await _decide(hdb, (await _one(hdb, item))["statement_id"], "confirm")
        assert (await ae.current(hdb, A, h.TODAY))[0]["verification"] == "verified"
        await _one(hdb, leave("e-3", "extended", when_iso="2027-06-20", issued_by=ISSUER))
    (now,) = await ae.current(hdb, A, h.TODAY)
    assert now["issued_by"] == ISSUER and now["verification"] == "unverified"

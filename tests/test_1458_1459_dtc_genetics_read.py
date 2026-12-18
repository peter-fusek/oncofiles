# ruff: noqa: F811  (the #1455 fixtures are imported by name and used as parameters)
"""Consumer DNA test results: the MCP tool and the dashboard card (#1458, #1459).

Synthetic captures only (invented TST_* codes and titles, dates in 2027),
built with the #1455 test helpers. The tool and the route sit behind the same
switch and allowlist as the import and never return the sealed capture.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from oncofiles import demo_dashboard, dtc_genetics, server, sharing, sk_connector, tool_surface
from oncofiles.persistent_oauth import (
    _verified_caller_email,
    _verified_caller_is_admin,
    _verified_patient_id,
)
from oncofiles.tools import genetics as gt
from tests.test_1455_dtc_genetics import (  # noqa: F401  (fixtures)
    LIST_TEXT,
    OWNER,
    STRANGER,
    A,
    B,
    _as,
    _capture,
    _env,
    _request,
    _result,
    gdb,
)
from tests.test_clinical_facts import _Ctx

MARKER = "SEALEDPAYLOADMARKERQZ"
SRC = Path(__file__).resolve().parents[1] / "src" / "oncofiles"


def _first_capture():
    results = {
        "TST_ALPHA": _result(
            "Zdravie/Invented group",
            "Zdravie\nInvented alpha marker\nrs0",
            tabs={"tab:Detail": MARKER + " rs0 Genotype AG"},
        ),
        "TST_BETA": _result("Zdravie", "Invented beta marker\nGenotype AG"),
        "TST_GAMMA": _result("Vlastnosti/Sub", "Invented gamma marker"),
    }
    return _capture(results)


def _second_capture():
    results = {
        "TST_ALPHA": _result("Zdravie/Invented group", "Zdravie\nInvented alpha marker"),
        "TST_BETA": _result("Zdravie", "Invented beta marker"),
        "TST_NEW": _result("Vlastnosti", "Invented twin marker"),
    }
    changed = LIST_TEXT.replace(
        "Invented beta marker\nVariant found", "Invented beta marker\nVariant not found"
    )
    return _capture(results, captured_at="2027-05-01T10:00:00Z", list_text=changed)


async def _call(db, **kwargs) -> dict:
    return json.loads(await gt.genetic_predispositions(_Ctx(db), **kwargs))


def _items(answer: dict) -> dict:
    return {i["provider_code"]: i for g in answer["groups"] for i in g["items"]}


# ── registration ─────────────────────────────────────────────────────────


def test_registered_as_a_read_only_user_tool_not_for_viewers():
    assert "genetic_predispositions" in tool_surface.USER_TOOLS
    assert tool_surface.USER_TOOL_TITLES["genetic_predispositions"]
    assert sk_connector.USER_TOOL_TITLES_SK["genetic_predispositions"]
    assert "genetic_predispositions" not in sharing.VIEWER_TOOLS
    assert gt.READ["readOnlyHint"] is True and gt.READ["destructiveHint"] is False


def test_feature_disabled_is_a_reasons_code():
    from oncofiles.mcp_errors import REASONS

    assert "feature_disabled" in REASONS and "invalid_value" in REASONS


# ── the tool ─────────────────────────────────────────────────────────────


async def test_first_import_groups_items_with_the_note(gdb):
    await dtc_genetics.import_capture(gdb, A, _first_capture())
    out = await _call(gdb)
    assert out["note"] == dtc_genetics.NOTE and out["note_sk"] == dtc_genetics.NOTE_SK
    assert "not a diagnosis" in out["note"] and "nie diagnóza" in out["note_sk"]
    assert out["count"] == 3 and out["last_import"]["captured_at"] == "2027-03-01T10:00:00Z"
    assert [g["category"] for g in out["groups"]] == ["health_risk", "traits"]
    assert out["groups"][0]["label"] == {
        "sk": "Zdravotné predispozície",
        "en": "Health predispositions",
    }
    items = _items(out)
    alpha = items["TST_ALPHA"]
    assert set(alpha) == set(dtc_genetics.ITEM_KEYS)
    assert alpha["title_printed"] == "Invented alpha marker"
    assert alpha["status"] == "variant_not_found" and alpha["status_printed"] == "Variant not found"
    assert alpha["first_seen"] == alpha["last_seen"] == "2027-03-01"
    # a first import marks nothing as new or changed
    assert not any(
        i["new_since_last_import"] or i["changed_since_last_import"] for i in items.values()
    )
    assert out["new_count"] == out["changed_count"] == 0


async def test_second_import_marks_new_changed_and_missing(gdb):
    await dtc_genetics.import_capture(gdb, A, _first_capture())
    await dtc_genetics.import_capture(gdb, A, _second_capture())
    items = _items(await _call(gdb))
    assert items["TST_NEW"]["new_since_last_import"] is True
    assert items["TST_BETA"]["changed_since_last_import"] is True
    assert items["TST_BETA"]["status"] == "variant_not_found"
    assert items["TST_BETA"]["first_seen"] == "2027-03-01"
    assert items["TST_BETA"]["last_seen"] == "2027-05-01"
    alpha = items["TST_ALPHA"]
    assert not alpha["new_since_last_import"] and not alpha["changed_since_last_import"]
    assert items["TST_GAMMA"]["missing_in_last_import"] is True
    assert items["TST_GAMMA"]["last_seen"] == "2027-03-01"


async def test_filters(gdb):
    await dtc_genetics.import_capture(gdb, A, _first_capture())
    assert set(_items(await _call(gdb, category="traits"))) == {"TST_GAMMA"}
    assert set(_items(await _call(gdb, status="variant_found"))) == {"TST_BETA"}
    assert set(_items(await _call(gdb, query="BETA"))) == {"TST_BETA"}
    assert (await _call(gdb, query="nothing like it"))["count"] == 0
    bad = await _call(gdb, category="horoscope")
    assert bad["error"] == "invalid_value" and bad["param"] == "category"
    assert (await _call(gdb, status="maybe"))["param"] == "status"
    assert (await _call(gdb, query="x" * 200))["error"] == "too_long"


async def test_off_or_not_allowed_is_feature_disabled(gdb, monkeypatch):
    await dtc_genetics.import_capture(gdb, A, _first_capture())
    monkeypatch.setenv("DTC_GENETICS_ALLOWED_PATIENTS", "dtc-b")
    assert await _call(gdb) == {"error": "feature_disabled"}
    monkeypatch.setenv("DTC_GENETICS_ALLOWED_PATIENTS", "dtc-a")
    monkeypatch.setenv("DTC_GENETICS_ENABLED", "false")
    assert await _call(gdb) == {"error": "feature_disabled"}


async def test_non_admin_cannot_read_a_foreign_patient(gdb, monkeypatch):
    await dtc_genetics.import_capture(gdb, A, _first_capture())
    monkeypatch.setattr("oncofiles.patient_middleware.get_current_patient_id", lambda: B)
    tokens = (
        _verified_caller_is_admin.set(False),
        _verified_caller_email.set(STRANGER),
        _verified_patient_id.set(B),
    )
    try:
        with pytest.raises(ValueError, match="access denied"):
            await _call(gdb, patient_slug="dtc-a")
    finally:
        _verified_caller_is_admin.reset(tokens[0])
        _verified_caller_email.reset(tokens[1])
        _verified_patient_id.reset(tokens[2])


async def test_admin_must_name_the_patient(gdb, admin_scope):
    await dtc_genetics.import_capture(gdb, A, _first_capture())
    with pytest.raises(ValueError, match="patient_slug"):
        await _call(gdb)
    assert (await _call(gdb, patient_slug="dtc-a"))["count"] == 3
    # an admin naming a patient that is not on the allowlist
    assert await _call(gdb, patient_slug="dtc-b") == {"error": "feature_disabled"}


# ── no payload leak ──────────────────────────────────────────────────────


async def test_sealed_capture_never_leaves_the_store(gdb):
    await dtc_genetics.import_capture(gdb, A, _first_capture())
    await dtc_genetics.import_capture(gdb, A, _second_capture())
    tool = json.dumps(await _call(gdb))
    route = await _as(
        OWNER, server.api_genetics, _request(gdb, "/api/genetics", query=b"patient_id=dtc-a")
    )
    text = route.body.decode()
    for answer in (tool, text):
        assert MARKER not in answer
        assert "Genotype" not in answer and not re.search(r"\brs\d", answer)
        assert "payload" not in answer


# ── the route ────────────────────────────────────────────────────────────


async def test_route_items_for_the_caregiver_only(gdb):
    await dtc_genetics.import_capture(gdb, A, _first_capture())
    resp = await _as(
        OWNER, server.api_genetics, _request(gdb, "/api/genetics", query=b"patient_id=dtc-a")
    )
    body = json.loads(resp.body)
    assert resp.status_code == 200 and resp.headers["cache-control"] == "no-store"
    assert {i["provider_code"] for i in body["items"]} == {"TST_ALPHA", "TST_BETA", "TST_GAMMA"}
    assert body["note"] == dtc_genetics.NOTE and body["note_sk"] == dtc_genetics.NOTE_SK
    foreign = await _as(
        STRANGER, server.api_genetics, _request(gdb, "/api/genetics", query=b"patient_id=dtc-a")
    )
    assert foreign.status_code == 404 and "items" not in foreign.body.decode()
    admin = await _as(
        "admin-dtc@example.test",
        server.api_genetics,
        _request(gdb, "/api/genetics", query=b"patient_id=dtc-a"),
        admin=True,
    )
    assert admin.status_code == 403 and "items" not in admin.body.decode()


def test_allowed_patient_ids_follow_the_switch(monkeypatch):
    class _P:
        def __init__(self, pid, slug, active=True):
            self.patient_id, self.slug, self.is_active = pid, slug, active

    pats = [_P("pa", "dtc-a"), _P("pb", "dtc-b"), _P("pc", "dtc-a", active=False)]
    assert dtc_genetics.allowed_patient_ids(pats) == ["pa"]
    monkeypatch.setenv("DTC_GENETICS_ENABLED", "false")
    assert dtc_genetics.allowed_patient_ids(pats) == []


# ── the demo twin ────────────────────────────────────────────────────────


async def test_demo_twin_has_the_real_route_shape(gdb):
    await dtc_genetics.import_capture(gdb, A, _first_capture())
    await dtc_genetics.import_capture(gdb, A, _second_capture())
    real = json.loads(
        (
            await _as(
                OWNER,
                server.api_genetics,
                _request(gdb, "/api/genetics", query=b"patient_id=dtc-a"),
            )
        ).body
    )
    demo = demo_dashboard._genetics_demo()
    assert set(demo) == set(real)
    assert set(demo["last_snapshot"]) == set(real["last_snapshot"])
    for item in demo["items"]:
        assert set(item) == set(dtc_genetics.ITEM_KEYS)
        assert item["provider_code"].startswith("TST_")
        assert item["category"] in dtc_genetics.CATEGORIES
        assert item["status"] in dtc_genetics.STATUSES
        assert item["first_seen"] >= "2027" and item["last_seen"] >= "2027"
    assert demo["note"] == dtc_genetics.NOTE and demo["note_sk"] == dtc_genetics.NOTE_SK


# ── the dashboard ────────────────────────────────────────────────────────


def test_dashboard_card_is_wired():
    html = (SRC / "dashboard.html").read_text()
    js = (SRC / "dashboard.js").read_text()
    assert 'id="genetics-card"' in html and 'id="genetics-card" hidden' in html
    assert "if (path === '/api/genetics') return d.genetics;" in js
    assert "geneticsPatientIds = new Set(data.genetics_patients || [])" in js
    block = js[
        js.index("// ── Consumer DNA test results (#1459") : js.index(
            "// ── Apps and artifacts (#1408)"
        )
    ]
    assert "innerHTML" not in block and "onclick" not in block
    assert "data-action', 'toggleGeneticsGroup|" in block
    assert "isAdminMode || isSharedMode" in block
    # status by shape: filled disc, hollow ring, dash
    css = (SRC / "dashboard.css").read_text()
    for cls in (".genetics-mark.found", ".genetics-mark.not-found", ".genetics-mark.other"):
        assert cls in css

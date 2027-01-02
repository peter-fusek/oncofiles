"""#1159: the dashboard never polls patient-scoped routes without a patient.

An admin session with no active patient, or a fresh sign-in before the wizard
created one, used to call `/status`, `/api/documents`, `/api/activity` and
`/api/patient-budget` every refresh; each call was an #868 `acl_refused` row.
`refresh()` (also what the 60 s timer runs) now stops before any of them
unless a patient is selected AND is in the list `/api/patients` returned.

The functions run in node against a tiny fake DOM; the server-side ACL and
the #868 audit are untouched (no Python change).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "oncofiles"
JS = (SRC / "dashboard.js").read_text(encoding="utf-8")

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def _js_fn(name: str) -> str:
    m = re.search(rf"\n    (?:async )?function {name}\(", JS)
    assert m, name
    nxt = re.compile(r"\n    (?:async )?function \w+\(|\n    // ── ")
    end = nxt.search(JS, m.end())
    return JS[m.start() : end.start() if end else len(JS)]


# Everything refresh() calls besides apiFetch is stubbed and recorded by name.
_STUBS = [
    "hideError",
    "_hydrateFromSwrCache",
    "revealPage",
    "hideNoPatientState",
    "showRefreshFailed",
    "syncAccountNote",
    "syncConnectButtons",
    "syncDrivePrompt",
    "syncDriveDisconnect",
    "syncPageTabs",
    "syncRecordCard",
    "openPendingSettings",
    "renderStatus",
    "renderDocs",
    "renderActivity",
    "_swrSet",
    "openPendingDeepLink",
    "loadInboundAddress",
    "loadOnboarding",
    "loadQuarantine",
    "loadMembers",
    "loadBuilderKeys",
    "loadConnectedAssistants",
    "loadHealthFactsCard",
    "loadRulesCard",
    "loadAppleHealth",
    "loadWithings",
    "loadSources",
    "syncVisitBrief",
    "loadExerciseProgram",
    "loadGenetics",
    "loadArtifacts",
    "loadChat",
    "updateBudgetPill",
    "updateAccountAdmin",
    "showBreakerBanner",
    "showError",
]

_PREAMBLE = """
var calls = [];
var fetched = [];
var DEMO = false, ADMIN_PAGE = false, dashLang = 'en';
var currentPatientId = '', patientsCache = [], patientsListOk = false, isAdminMode = false;
var ids = { 'no-patient': { hidden: true }, 'patient-content': { hidden: false } };
var document = { getElementById: function (id) { return ids[id] || null; },
  querySelectorAll: function () { return []; } };
async function apiFetch(url) { fetched.push(url); return {}; }
var loadPatientsAnswer = null;
async function loadPatients() {
  calls.push('loadPatients');
  if (loadPatientsAnswer) { patientsListOk = true; patientsCache = loadPatientsAnswer;
    currentPatientId = patientsCache.length ? patientsCache[0].patient_id : ''; }
}
"""


def _run(setup: str) -> dict:
    stubs = "".join(
        f"function {n}() {{ calls.push({json.dumps(n)}); return false; }}\n" for n in _STUBS
    )
    script = (
        _PREAMBLE
        + stubs
        + _js_fn("hasActivePatient")
        + _js_fn("showNoPatientState")
        + _js_fn("refresh")
        + setup
        + "\nrefresh().then(function () {"
        " process.stdout.write(JSON.stringify({calls: calls, fetched: fetched,"
        " empty: !ids['no-patient'].hidden, list: !ids['patient-content'].hidden}));"
        " });\n"
    )
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_no_patient_selected_calls_no_patient_route():
    # Admin session: the list answered, but no patient is active.
    res = _run("patientsListOk = true; patientsCache = []; currentPatientId = '';")
    assert res["fetched"] == []
    for fn in ("loadInboundAddress", "loadOnboarding", "loadQuarantine", "loadMembers",
               "loadBuilderKeys", "loadConnectedAssistants", "loadAppleHealth", "loadWithings",
               "loadSources", "loadHealthFactsCard", "loadRulesCard",
               "loadExerciseProgram", "loadGenetics", "loadArtifacts", "loadChat",
               "updateBudgetPill", "loadPatients"):  # fmt: skip
        assert fn not in res["calls"]
    # the empty state is shown instead of the list, and the skeleton ends
    assert res["empty"] is True and res["list"] is False and "revealPage" in res["calls"]


def test_remembered_id_of_another_session_is_not_polled():
    # Fresh sign-in: localStorage still holds an id the server does not list.
    res = _run("patientsListOk = true; patientsCache = []; currentPatientId = 'stale-id';")
    assert res["fetched"] == []
    res = _run(
        "patientsListOk = true; patientsCache = [{patient_id: 'p-1'}];"
        " currentPatientId = 'stale-id';"
    )
    assert res["fetched"] == []


def test_patients_list_never_answered_is_retried_once_per_tick():
    res = _run("patientsListOk = false;")
    assert res["calls"].count("loadPatients") == 1
    assert res["fetched"] == []
    # an error, never "no patient yet"
    assert res["empty"] is False and "showRefreshFailed" in res["calls"]
    # The retry finds a patient: the same tick goes on and polls it.
    res = _run("patientsListOk = false; loadPatientsAnswer = [{patient_id: 'p-1'}];")
    assert "/status" in res["fetched"]


def test_active_patient_polls_as_before():
    res = _run("patientsListOk = true; patientsCache = [{patient_id: 'p-1'}];"
               " currentPatientId = 'p-1';")  # fmt: skip
    assert res["fetched"][:3] == [
        "/status",
        "/api/documents?filter=all&limit=2000",
        "/api/activity?limit=30",
    ]
    assert "updateBudgetPill" in res["calls"] and "loadPatients" not in res["calls"]


def test_demo_always_has_a_patient():
    res = _run("DEMO = true;")
    assert "/status" in res["fetched"]


def test_timer_runs_the_guarded_refresh_and_empty_list_clears_the_id():
    show = _js_fn("showDashboard")
    assert "setInterval(refresh, 60000)" in show
    load = _js_fn("loadPatients")
    empty = load[load.index("patientsCache.length === 0") :]
    empty = empty[: empty.index("return;")]
    assert "currentPatientId = ''" in empty
    assert load.index("patientsListOk = true") < load.index("patientsCache = ")

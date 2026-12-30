"""#1657: an account without a patient names itself and offers another sign-in."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from tests.dash_js import SRC, js_fn


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize(
    ("demo", "email", "list_ok", "patients", "shown"),
    [
        (False, "test@example.test", True, 0, True),
        (False, "test@example.test", True, 1, False),
        (False, "test@example.test", False, 0, False),
        (False, "", True, 0, False),
        (True, "test@example.test", True, 0, False),
    ],
)
def test_note_only_for_a_signed_in_account_without_a_patient(demo, email, list_ok, patients, shown):
    code = f"""
      var DEMO = {json.dumps(demo)}, patientsListOk = {json.dumps(list_ok)};
      var patientsCache = new Array({patients}).fill({{}});
      var sessionStorage = {{ getItem: function () {{ return {json.dumps(email)}; }} }};
      var p = {{}}, box = {{ hidden: true, querySelector: function () {{ return p; }} }};
      var document = {{ querySelectorAll: function () {{ return [box]; }} }};
      function setI18n(el, sk, en) {{ el.sk = sk; el.en = en; }}
      {js_fn("syncAccountNote")}
      syncAccountNote();
      console.log(JSON.stringify({{ hidden: box.hidden, sk: p.sk, en: p.en }}));
    """
    run = subprocess.run(["node", "-e", code], capture_output=True, text=True, check=True)
    out = json.loads(run.stdout)
    assert out["hidden"] is not shown
    if shown:
        assert out["sk"] == f"Prihlásenie účtom {email}. Čakali ste tu svoje záznamy?"
        assert out["en"] == f"You are signed in as {email}. Expected your records?"


def test_note_stands_in_the_empty_state_and_in_the_first_wizard_step():
    html = (SRC / "dashboard.html").read_text(encoding="utf-8")
    empty = html[html.index('id="no-patient"') : html.index('id="patient-content"')]
    step = html[html.index('id="wiz-step-1"') : html.index('id="wiz-first-visit"')]
    for part in (empty, step):
        assert 'class="account-note" hidden' in part
        assert 'data-action="useAnotherAccount"' in part


def test_other_account_closes_the_wizard_and_signs_out():
    body = js_fn("useAnotherAccount")
    assert body.index("hideOnboarding();") < body.index("logout();")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize("open_id", ["wizard-overlay", None])
def test_sign_out_leaves_no_dialog_over_the_sign_in_page(open_id):
    code = f"""
      var els = {{}}, locked = null, signIn = 0;
      function el(id) {{
        return els[id] || (els[id] = {{ hidden: false, focus: function () {{}} }});
      }}
      var document = {{ getElementById: el }}, dialogOpener = null, authMode = 'google';
      var openDialogId = {json.dumps(open_id)}, autoRefreshTimer = null;
      var sessionStorage = {{ removeItem: function () {{}} }};
      function fetch() {{ return Promise.resolve(); }}
      function _swrCacheClearAll() {{}} function closeQuickLook() {{}} function resetThumbs() {{}}
      function lockPageScroll(on) {{ locked = on; }}
      function initGoogleSignIn() {{ signIn += 1; }}
      {js_fn("closeDialog")}
      {js_fn("logout")}
      logout();
      console.log(JSON.stringify([el('wizard-overlay').hidden, openDialogId, locked,
                                  el('dashboard').hidden, signIn]));
    """
    run = subprocess.run(["node", "-e", code], capture_output=True, text=True, check=True)
    expected = [True, None, False, True, 1] if open_id else [False, None, None, True, 1]
    assert json.loads(run.stdout) == expected

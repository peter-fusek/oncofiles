"""Issue 1645, dashboard wave one (work packages one, three and eight): locks.

No machine output on the page, ChatGPT only "coming soon", no money meter
while cloud AI is off, no switched-off source shown, the hidden attribute
always wins, one per-document label table, plain Slovak terms, errors in the
page language, the visit brief's values first with only the exceptions
marked, and a print header. Synthetic data only.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from oncofiles import demo_dashboard, document_stage, fact_labels, server, source_refs, vocab
from oncofiles.chat import prompts
from oncofiles.tools import visit_brief as vb

SRC = Path(server.__file__).parent
JS = (SRC / "dashboard.js").read_text(encoding="utf-8")
HTML = (SRC / "dashboard.html").read_text(encoding="utf-8")
CSS = (SRC / "dashboard.css").read_text(encoding="utf-8")


def _fn(name: str) -> str:
    start = JS.index(f"function {name}(")
    nxt = re.search(r"\n    (?:async )?function \w+\(", JS[start + 10 :])
    return JS[start : start + 10 + nxt.start()] if nxt else JS[start:]


# ── U-027 / U-016: the visit brief shows printed strings and a fixed note ──


def test_examination_is_the_printed_string_never_the_identity_dict():
    meta = {
        "examination": {"modality": "ct", "region": "brucho", "key": "ct|2027-02-20|brucho"},
        "printed": {"exam_as_printed": "CT brucha a malej panvy"},
    }
    assert vb._exam_name(meta) == "CT brucha a malej panvy"
    assert vb._exam_name({"examination": {"key": "x"}}) is None
    assert vb._exam_name({"examination": "MR mozgu"}) == "MR mozgu"
    assert vb._exam_name({}) is None
    # the client appends only a string
    assert "typeof it.examination === 'string'" in _fn("briefImaging")


def test_brief_note_is_fixed_bilingual_text_without_field_names():
    block = JS[JS.index("var BRIEF_NOTE = [") :][:800]
    assert "unverified=true" not in block and "Moje otázky" not in block
    assert "Hodnoty označené ako neoverené porovnajte so zdrojom." in block
    assert "Values marked unverified should be checked against their source." in block
    assert "data.note_sk" not in _fn("renderVisitBrief")


def test_brief_keeps_the_safety_marks_and_a_print_header():
    value = _fn("briefValue")
    assert "generic range" in value and "všeobecný rozsah" in value
    assert "if (p.unverified) span.appendChild(briefMark());" in value
    mark = _fn("briefMark")
    assert "state-mark progress" in mark and "'neoverené', 'unverified'" in mark
    head = _fn("briefPrintHead")
    assert "v Zdravomate z dokumentov pacienta" in head and "in Oncofiles from the patient" in head
    assert "#brief-print .brief-print-head { display: block;" in CSS
    assert "#brief-print .section-lead" in CSS
    # the document of a brief has a text twin for the print (no empty rows)
    assert "brief-source-text" in _fn("briefLink")
    # values come before the documents
    order = _fn("renderVisitBrief")
    assert order.index("briefLabs") < order.index("briefDocuments")


def test_brief_units_as_on_the_landing_page():
    assert "function briefUnit(" in JS and "'×10'" in _fn("briefUnit")


def test_brief_documents_carry_their_institution():
    assert vb._institution("NemPrikladov") == "NemPrikladov"
    assert vb._institution("Unknown") is None and vb._institution("") is None
    demo = demo_dashboard._visit_brief_demo()
    doc = demo["new_documents"]["by_category"][0]["documents"][0]
    assert doc["institution"] and doc["institution_en"]


# ── U-002: ChatGPT is "coming soon" (also checked in test_signin_note_assistant) ──


def test_chat_clause_of_the_chatgpt_tab_follows_the_chat_switch():
    modal = _fn("showShareModal")
    assert "var withChat = chatEnabled || DEMO;" in modal
    assert 'id="share-chatgpt-soon-chat" hidden' in HTML


# ── U-005: no money meter while cloud AI is refused ──


async def test_budget_pill_is_hidden_while_cloud_ai_is_refused():
    from oncofiles.budget import BudgetStatus

    status = MagicMock(spec=BudgetStatus)
    status.tier = "free"
    status.as_dict.return_value = {"tier": "free", "used_eur": 0.0, "cap_eur": 10.0}
    db = MagicMock()
    db.get_patient = AsyncMock(return_value=None)
    request = MagicMock()
    request.app.state.fastmcp_server._lifespan_result = {"db": db}
    with (
        patch.object(server, "_check_dashboard_auth", return_value=None),
        patch.object(server, "_dashboard_patient_or_refusal", AsyncMock(return_value=("p", None))),
        patch("oncofiles.budget.check_patient_budget", AsyncMock(return_value=status)),
        patch("oncofiles.files_api.files_api_refusal_reason", return_value="cloud AI is off"),
    ):
        off = json.loads((await server.api_patient_budget(request)).body)
    with (
        patch.object(server, "_check_dashboard_auth", return_value=None),
        patch.object(server, "_dashboard_patient_or_refusal", AsyncMock(return_value=("p", None))),
        patch("oncofiles.budget.check_patient_budget", AsyncMock(return_value=status)),
        patch("oncofiles.files_api.files_api_refusal_reason", return_value=None),
    ):
        on = json.loads((await server.api_patient_budget(request)).body)
    assert off["show_pill"] is False and on["show_pill"] is True
    pill = _fn("updateBudgetPill")
    assert "€ z " in pill and "'€' + used" not in pill.replace(
        "'AI budget this month: €' + used", ""
    )


# ── U-042: Gmail and Calendar exist only while their switch is on ──


def test_gmail_and_calendar_are_hidden_while_switched_off():
    for chip in ('id="ip-gmail-row"', 'id="ip-cal-row"'):
        tag = HTML[HTML.rindex("<", 0, HTML.index(chip)) : HTML.index(">", HTML.index(chip))]
        assert " hidden" in tag, chip
    assert "svc-badge" not in HTML  # WP7: the state of the connections is in the settings
    assert "Cal</" not in HTML
    status = _fn("renderStatus")
    assert "var gcOn = !!gs.gmail_calendar_enabled;" in status
    assert "comingSoonRow" not in JS
    assert (
        demo_dashboard.build([], "0")["status"]["google_services"]["gmail_calendar_enabled"]
        is False
    )


# ── U-043 / U-017 / U-111 / U-116: CSS ──


def test_hidden_always_wins_and_no_per_class_patches():
    plain = re.sub(r"/\*.*?\*/", "", CSS, flags=re.S)
    assert "[hidden] { display: none !important; }" in plain
    patches = [m for m in re.findall(r"([^{}]+)\{([^{}]*)\}", plain) if "[hidden]" in m[0]]
    # a section may hide with its last visible row: `:has(… :not([hidden]))` reads the
    # attribute, it does not fight it
    patches = [m for m in patches if ":not([hidden])" not in m[0]]
    assert [sel.strip() for sel, _ in patches] == ["[hidden]"]


def test_long_rows_wrap_and_touch_fields_are_16px():
    assert ".exercise-source { max-width: 100%; white-space: normal;" in CSS
    assert "integration-popover" not in CSS + HTML + JS  # WP7: gone
    assert "width: min(19rem, calc(100vw - 2rem))" in CSS  # the "More" menu
    touch = CSS[CSS.index("@media (hover: none), (pointer: coarse)") :][:300]
    assert "font-size: 1rem !important" in touch and "select, textarea" in touch
    assert "--field: #64748b;" in CSS
    # one rule draws every field, so every field has the same visible border
    field = CSS[CSS.index('input:not([type="checkbox"])') :][:400]
    assert "select, textarea {" in field and "border: 1px solid var(--field)" in field


# ── U-008 / U-073: the sign-in gate speaks the page language ──


def test_google_button_follows_the_page_language():
    btn = _fn("renderGoogleButton")
    assert "locale: dashLang === 'sk' ? 'sk' : 'en'" in btn and "width:" in btn
    assert "renderGoogleButton();" in _fn("setDashLang")


def test_auth_and_patient_errors_are_codes_mapped_to_both_languages():
    assert "showAuthError(e.message)" not in JS
    for bad in (
        "Access denied —",
        "Google OAuth not configured",
        "Server error (",
        "Failed to load config",
    ):
        assert bad not in JS, bad
    assert "Databáza je krátko nedostupná" not in JS and "Pripájam databázu" not in JS
    for code in ("google_failed", "no_access", "failed"):
        assert f"{code}: [" in JS[JS.index("var AUTH_ERROR_TEXT") :][:900], code
    for code, (sk, en) in server._NEW_PATIENT_ERRORS.items():
        assert sk and en and code


def test_date_of_birth_refusal_carries_both_texts():
    resp = server._new_patient_refusal("date_of_birth_invalid", "date_of_birth must be valid")
    body = json.loads(resp.body)
    assert resp.status_code == 400 and body["code"] == "date_of_birth_invalid"
    assert body["error_sk"] == "Zadajte skutočný dátum narodenia, ktorý nie je v budúcnosti."
    assert body["error_en"] == "Enter a real date of birth that is not in the future."


def test_sign_in_gate_has_no_jargon_tiles():
    gate = HTML[HTML.index('id="auth-gate"') : HTML.index('id="dashboard"')]
    assert "gate-points" not in gate and "Nothing is deleted" not in gate
    assert "&mdash;" not in gate and 'data-en="See the demo, no sign-in"' in gate
    assert "Vymyslená pacientka" in gate
    assert "logo-sub" not in HTML and ".gate-points" not in CSS


# ── U-058: no wrong plurals ──


def test_no_message_counter_and_counts_after_a_colon():
    assert "' správ'" not in JS and "' messages'" not in JS
    assert "nových alebo zmenených hodnôt" not in JS
    assert "nové alebo zmenené hodnoty: " in JS and "new or changed values: " in JS


# ── U-021 / U-036 / U-038: one term per concept ──


def test_slovak_review_labels_never_say_kontrola_and_never_alias():
    labels = json.dumps(fact_labels._LABELS, ensure_ascii=False)
    assert "pri kontrole" not in labels and "človekom" not in labels
    assert fact_labels.verification_label("verified", None)["sk"] == "potvrdené podľa zdroja"
    assert fact_labels.verification_label("corrected", None)["sk"] == "opravené podľa zdroja"
    for code in source_refs.DOCUMENT_LABELS:
        for lang in ("sk", "en"):
            label = vocab.label("document_category", code, lang) or ""
            assert "alias" not in label.lower(), (code, lang, label)
    for source in (JS, HTML, (SRC / "demo.js").read_text(encoding="utf-8")):
        assert "pri kontrole" not in source and "starý alias" not in source


def test_one_per_document_label_table_on_server_and_page():
    block = JS[JS.index("var CATEGORY_TEXT = {") :]
    block = block[: block.index("};")]
    pairs = re.findall(r"(\w+): \['([^']*)', '([^']*)'\]", block)
    page = {k: (sk, en) for k, sk, en in pairs}
    assert page == source_refs.DOCUMENT_LABELS
    row = {"category": "discharge_summary"}
    assert source_refs.doc_label(row) == ("Prepúšťacia správa", "Discharge summary")
    assert source_refs.doc_label({"category": "surgical_report"}) == (
        "Operačný protokol",
        "Surgical report",
    )
    assert vocab.label("document_category", "imaging", "sk") == "Zobrazovacie vyšetrenia"


def test_app_glossary():
    assert "Connect GDrive" not in HTML and "'Odpojiť všetkých'" not in JS
    assert "'Revoke'" not in JS and "Sign out all assistants" not in JS + HTML
    assert "ready: ['Pripravené', 'Ready']" in JS
    assert "Pripravený na použitie" not in JS
    assert "v karanténe' +" not in JS and "in the quarantine' +" not in JS


# ── U-051 / U-108: chat chips and fixed phrases ──


def test_demo_chat_chips_name_tests_not_codes():
    qs = [item["q"] for item in demo_dashboard.CHAT_SCRIPT] + [
        item["q_en"] for item in demo_dashboard.CHAT_SCRIPT
    ]
    assert "Hemoglobín: aká je posledná hodnota?" in qs
    assert "Platelets: how has the value changed over time?" in qs
    assert not any(re.search(r"\b(HGB|PLT|WBC)\b", q) for q in qs)
    assert not any("should I do" in q or "mám robiť" in q for q in qs)


def test_more_rows_names_zdravomat_and_still_strips_the_earlier_line():
    assert prompts.MORE_ROWS["sk"] == "Ďalšie dokumenty: {n}. Všetky sú v Zdravomate: {url}"
    earlier = "Odpoveď.\n\nĎalšie dokumenty: 3. Všetky sú v prehľade Oncofiles: https://x.test/d"
    assert prompts.strip_more_rows(earlier).strip() == "Odpoveď."
    assert prompts.DOCUMENTS_SEEN["de"] == "Dokumente"


# ── U-045 / U-068 / U-069 / U-125: document views and the exercise card ──


def test_rows_use_tile_words_and_steps_only_when_not_ready():
    assert "IN_PROGRESS_TEXT = ['Spracúva sa', 'In progress']" in JS
    assert "Vyťažený" not in JS + HTML and "vyťaženie" not in JS
    assert "if (d.stage !== 'ready') stageBox.appendChild(buildStepTrack(d));" in _fn("buildDocRow")
    assert '<details class="steps-legend" hidden>' in HTML
    assert 'data-en="What the steps mean"' in HTML


def test_ready_document_opens_on_values_without_id_or_char_count():
    detail = _fn("renderDocDetail")
    assert "buildReadyLine()" in detail and "buildDocValues(data)" in detail
    assert "'Prepis textu', 'Text transcript'" in detail
    assert "chLabel" not in detail and "'#' + data.id" not in detail
    assert "'Hodnoty z tejto správy', 'Values in this report'" in _fn("buildDocValues")
    demo = demo_dashboard.build(
        [{"id": 1, "date": "2027-03-17", "category": "labs", "filename": "a.pdf",
          "filename_en": "a.pdf", "title_sk": "", "title_en": "", "pages": []}],
        "0",
    )  # fmt: skip
    assert "values" in next(iter(demo["details"].values()))


def test_grid_title_is_the_category_and_the_description_helper():
    card = _fn("buildDocCard")
    assert "categoryBadge(d.category) : noCategoryMark()" not in card
    assert document_stage.title_description(
        "20270317_JanaTestova_NemPrikladov_Labs_Unknown_Unknown_BloodCountPanel.pdf"
    ) in (None, "Blood Count Panel")
    assert document_stage.title_description("scan.pdf") is None


def test_exercise_card_names_its_actions_and_says_vy():
    item = _fn("renderExerciseItem")
    assert "'Prečítať nahlas', 'Read aloud'" in item
    assert "'Potvrdiť cvik', 'Confirm exercise'" in item
    assert "Over ho s terapeutom" not in JS and "Overte ho s terapeutom" in item
    assert "chip.className = 'text-link exercise-source';" in _fn("exerciseSourceChip")


# ── decision 4: the admin view is not called read-only ──


def test_admin_view_is_not_called_read_only():
    banner = HTML[HTML.index('id="admin-readonly-banner"') :]
    banner = banner[: banner.index("</div>")]
    assert "read-only" not in banner and "len na čítanie" not in banner
    assert "Admin (read-only)" not in JS and "Admin (len na čítanie)" not in JS

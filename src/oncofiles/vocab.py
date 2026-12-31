"""Closed vocabularies: ONE registry of the TEXT codes stored in enum-like columns (#789).

Rule 4 of ``docs/architecture/data_model_conventions.md``: a closed vocabulary
(category, kind, status, verification …) is a TEXT code — stable, never renamed —
registered here with a Slovak and an English label. An entity with attributes
(organisation, department, doctor) is an FK id instead, never a copied text code.

Three lists classify every enum-like column (``tests/test_schema_conventions.py``
finds them by name and fails on an unclassified one):

* ``COLUMN_DOMAINS`` — (table, column) → domain of this registry;
* ``REFERENCE_CODE_COLUMNS`` — a code used as a key into a reference table or an
  external code system that is not enumerated here (fact codes, ICD/LOINC codes
  in ``codings``, IANA media types);
* ``FREE_TEXT_BY_DESIGN`` — free text on purpose (printed values, caller-chosen
  provenance tags, sunset tables), each with its reason.

Codes are not copied: where an allowlist, enum or ``Literal`` already exists, the
domain loads it from there (``source`` names it). Only vocabularies that had no
constant anywhere are defined in this module. Loading is lazy (``registry()``),
so importing this module stays cheap and cannot create an import cycle.

Phase 1 is documentation and lint only: nothing validates writes against the
registry yet, and there is no ``ref_codes`` view yet (``rows()`` is its future
content). ``deprecated`` codes are valid in stored rows but no longer written.
"""

from __future__ import annotations

import functools
import importlib
import typing
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from typing import Any


@dataclass(frozen=True)
class Code:
    code: str
    label_sk: str
    label_en: str


@dataclass(frozen=True)
class Domain:
    name: str
    codes: tuple[Code, ...]
    source: str  # where the codes are defined ("oncofiles.vocab" = here)
    standard: str | None = None  # external standard whose spelling the codes keep
    deprecated: frozenset[str] = frozenset()

    @property
    def code_set(self) -> frozenset[str]:
        return frozenset(c.code for c in self.codes)

    def __contains__(self, value: object) -> bool:
        return value in self.code_set

    def label(self, code: str, lang: str = "sk") -> str | None:
        for c in self.codes:
            if c.code == code:
                return c.label_sk if lang == "sk" else c.label_en
        return None


Loader = Callable[[], Any]


@dataclass(frozen=True)
class _Spec:
    source: str
    load: Loader
    standard: str | None = None
    labels: Callable[[], dict[str, tuple[str, str]]] | None = None
    deprecated: Callable[[], Iterable[str]] | tuple[str, ...] = ()


# ── loaders (imports happen on first use of the registry) ─────────────────


def _obj(module: str, attr: str) -> Any:
    return getattr(importlib.import_module(module), attr)


def _from(module: str, attr: str, pick: Callable[[Any], Any] | None = None) -> _Spec:
    """A domain whose codes live in ``module.attr`` (optionally picked from it)."""

    def load():
        obj = _obj(module, attr)
        return pick(obj) if pick else obj

    return _Spec(source=f"{module}.{attr}", load=load)


def _literal_args(annotation: Any) -> list[str]:
    """Flatten ``Literal[...]`` (also inside ``X | None``) into its string values."""
    if typing.get_origin(annotation) is typing.Literal:
        return [a for a in typing.get_args(annotation) if isinstance(a, str)]
    return [v for arg in typing.get_args(annotation) for v in _literal_args(arg)]


def _model_literal(model: str, field: str) -> _Spec:
    def load():
        return _literal_args(_obj("oncofiles.models", model).model_fields[field].annotation)

    return _Spec(source=f"oncofiles.models.{model}.{field}", load=load)


def _here(codes: tuple[str, ...], written_by: str) -> _Spec:
    """A vocabulary that had no constant anywhere: defined here, ``written_by`` says where."""
    return _Spec(source=f"oncofiles.vocab (written by {written_by})", load=lambda: codes)


def _with(spec: _Spec, **changes: Any) -> _Spec:
    return replace(spec, **changes)


def _values(obj: Any) -> list[str]:
    return [m.value for m in obj]


def _category_labels() -> dict[str, tuple[str, str]]:
    folder_sk = _obj("oncofiles.gdrive_folders", "FOLDER_SK")
    merges = _obj("oncofiles.gdrive_folders", "CATEGORY_MERGES")
    out = {}
    for code, en in _CATEGORY_EN.items():
        sk = _CATEGORY_SK.get(code) or folder_sk.get(merges.get(code, code), "")
        sk = sk[:1].upper() + sk[1:]
        # #1645 U-036: a merged (legacy) code shows a plain label, never a database note
        out[code] = (sk, en)
    return out


def _verification_labels() -> dict[str, tuple[str, str]]:
    label = _obj("oncofiles.fact_labels", "verification_label")
    return {
        code: (label(code, None)["sk"], label(code, None)["en"])
        for code in ("machine", "unverified", "verified", "corrected", "device")
    }


def _interpretation_labels() -> dict[str, tuple[str, str]]:
    display = _obj("oncofiles.fhir.terminology", "INTERPRETATION_DISPLAY")
    return {code: (_INTERPRETATION_SK.get(code, ""), en) for code, en in display.items()}


def _identifier_system_labels() -> dict[str, tuple[str, str]]:
    m = importlib.import_module("oncofiles.database._hard_facts")
    return {
        m.ID_SYSTEM_UDZS_PROVIDER: ("Kód poskytovateľa ÚDZS", "ÚDZS provider code"),
        m.ID_SYSTEM_UDZS_DOCTOR: ("Kód lekára ÚDZS", "ÚDZS doctor code"),
        m.ID_SYSTEM_ICO: ("IČO", "Organisation registry number (IČO)"),
        m.ID_SYSTEM_ACCESSION: ("Číslo vzorky alebo dokumentu", "Accession number"),
    }


def _entity_labels() -> dict[str, tuple[str, str]]:
    return _ENTITY_LABELS


_FHIR = "HL7 FHIR R4"

# domain name → where its codes come from. Order inside a domain follows the
# source (sets are sorted). Keep domain names stable: they are the future
# ``ref_codes.domain`` values.
_SPECS: dict[str, _Spec] = {
    # documents
    "document_category": _with(
        _from("oncofiles.models", "DocumentCategory", _values),
        labels=_category_labels,
        deprecated=lambda: _obj("oncofiles.gdrive_folders", "CATEGORY_MERGES"),
    ),
    "sync_state": _here(
        ("synced", "pending", "conflict", "deleted_remote"),
        "models.Document.sync_state, sync.py",
    ),
    "cross_reference_relationship": _here(
        ("same_visit", "follow_up", "supersedes", "related", "contradicts"),
        "doc_analysis.RELATIONSHIPS_SYSTEM_PROMPT",
    ),
    "document_reference_kind": _here(("vaccination",), "tools/enhance_tools.py"),
    # facts (clinical_records + hard-data tables)
    "verification": _with(
        _Spec(
            source="oncofiles.models.Verification",
            load=lambda: typing.get_args(_obj("oncofiles.models", "Verification")),
        ),
        labels=_verification_labels,
    ),
    "clinical_record_type": _Spec(
        source="oncofiles.audit_redaction.ENUM_VALUES['record_type'] "
        "| oncofiles.fhir.terminology.OBSERVATION_RECORD_TYPES "
        "| oncofiles.curated.facts_rules.DEVICE_CODE_CATEGORY",
        load=lambda: (
            frozenset(_obj("oncofiles.audit_redaction", "ENUM_VALUES")["record_type"])
            | frozenset(_obj("oncofiles.fhir.terminology", "OBSERVATION_RECORD_TYPES"))
            | {_obj("oncofiles.curated.facts_rules", "DEVICE_CODE_CATEGORY")}
        ),
    ),
    "clinical_record_status": _here(
        ("active", "resolved", "suspected", "confirmed", "normal", "abnormal", "high", "low"),
        "tools/clinical_records.add_clinical_record (documented, never validated)",
    ),
    "observation_interpretation": _with(
        _from("oncofiles.fhir.terminology", "INTERPRETATION_DISPLAY", list),
        standard="HL7 v3 ObservationInterpretation (= v2 abnormal flags)",
        labels=_interpretation_labels,
    ),
    "observation_status": _with(
        _from("oncofiles.fhir.terminology", "OBSERVATION_STATUSES"), standard=_FHIR
    ),
    "value_comparator": _with(
        _here(("<", "<=", ">", ">="), "nothing yet (#711 phase 1 column)"),
        standard=f"{_FHIR} QuantityComparator",
    ),
    "date_precision": _here(
        ("year", "month", "day", "datetime"), "curated.verifier_clinical.parse_any_date"
    ),
    "extraction_method": _here(
        ("rule", "llm", "calendar"),
        "tools/curated.index_patient, _hard_extract, calendar_import (#1317)",
    ),
    # polymorphic references (rule 3: a <x>_type + <x>_id pair with an allowlist)
    "coding_owner_type": _with(
        _from("oncofiles.database._hard_facts", "CODING_OWNER_TYPES"), labels=_entity_labels
    ),
    "identifier_owner_type": _with(
        _from("oncofiles.database._hard_facts", "IDENTIFIER_OWNER_TYPES"), labels=_entity_labels
    ),
    "provenance_target_type": _with(
        _from("oncofiles.database._hard_facts", "PROVENANCE_TARGET_TYPES"), labels=_entity_labels
    ),
    "link_entity_type": _with(
        _from("oncofiles.database._facts", "_LINK_TABLES", list), labels=_entity_labels
    ),
    "provenance_activity": _from("oncofiles.database._hard_facts", "PROVENANCE_ACTIVITIES"),
    "provenance_agent_role": _from("oncofiles.database._hard_facts", "PROVENANCE_AGENT_ROLES"),
    "identifier_system": _with(
        _from(
            "oncofiles.database._hard_facts",
            "IDENTIFIER_SYSTEMS_BY_OWNER",
            lambda by_owner: frozenset().union(*by_owner.values()),
        ),
        standard="urn:oncofiles:id (our URNs)",
        labels=_identifier_system_labels,
    ),
    "concept_map_equivalence": _with(
        _here(
            (
                "relatedto",
                "equivalent",
                "equal",
                "wider",
                "subsumes",
                "narrower",
                "specializes",
                "inexact",
                "unmatched",
                "disjoint",
            ),
            "nothing yet (#711 phase 1 column)",
        ),
        standard=f"{_FHIR} ConceptMapEquivalence",
    ),  # fmt: skip
    # conditions / stages
    "condition_category": _with(_model_literal("Condition", "category"), standard=_FHIR),
    "condition_clinical_status": _with(
        _from("oncofiles.fhir.terminology", "CONDITION_CLINICAL_CODES"), standard=_FHIR
    ),
    "condition_verification_status": _with(
        _from("oncofiles.fhir.terminology", "CONDITION_VER_CODES"), standard=_FHIR
    ),
    "cancer_stage_system": _with(
        _here(("UICC", "AJCC"), "curated.verifier_clinical.parse_stage"), standard="TNM"
    ),
    "tnm_prefix": _with(
        _here(("c", "p", "yc", "yp", "r"), "curated.verifier_clinical.parse_stage"),
        standard="TNM",
    ),
    # treatment
    "treatment_intent": _from(
        "oncofiles.curated.verifier_clinical",
        "_INTENTS",
        lambda pairs: list(dict.fromkeys(intent for _, intent in pairs)),
    ),
    "careplan_status": _with(
        _from("oncofiles.fhir.terminology", "CAREPLAN_STATUSES"), standard=_FHIR
    ),
    "treatment_cycle_status": _from("oncofiles.curated.clinical_store", "CYCLE_STATUSES"),
    "medication_event_kind": _model_literal("MedicationEvent", "kind"),
    "medication_status": _with(
        _Spec(
            source="oncofiles.fhir.terminology.MEDREQ_STATUSES | MEDADMIN_STATUSES "
            "| MEDSTATEMENT_STATUSES",
            load=lambda: frozenset().union(
                *(
                    _obj("oncofiles.fhir.terminology", name)
                    for name in ("MEDREQ_STATUSES", "MEDADMIN_STATUSES", "MEDSTATEMENT_STATUSES")
                )
            ),
        ),
        standard=_FHIR,
    ),
    "dose_normalization_basis": _here(
        ("per_m2", "per_kg", "flat"), "curated.verifier_clinical.dose_unit"
    ),
    "procedure_kind": _from(
        "oncofiles.curated.llm_extract_clinical",
        "ENUMS",
        lambda enums: enums[("procedures", "type")],
    ),
    "report_status": _with(_model_literal("Report", "status"), standard=_FHIR),
    # encounters
    "encounter_kind": _Spec(
        source="'visit' (column default) | oncofiles.tools.curated._ENCOUNTER_KIND "
        "| oncofiles.database._hard_extract.PLANNED_ENCOUNTER_KINDS",
        load=lambda: list(
            dict.fromkeys(
                (
                    "visit",
                    *_obj("oncofiles.tools.curated", "_ENCOUNTER_KIND").values(),
                    *_obj("oncofiles.database._hard_extract", "PLANNED_ENCOUNTER_KINDS"),
                )
            )
        ),
    ),
    "encounter_status": _Spec(
        source="database._hard_extract.insert_planned_encounter ('planned') "
        "| oncofiles.database._calendar_sources.CALENDAR_ENCOUNTER_STATUSES",
        load=lambda: list(
            dict.fromkeys(
                (
                    "planned",
                    *_obj("oncofiles.database._calendar_sources", "CALENDAR_ENCOUNTER_STATUSES"),
                )
            )
        ),
    ),
    # curated pipeline and sync
    "curated_run_trigger": _here(
        (
            "manual",
            "mcp",
            "dashboard",
            "auto",
            "auto-preview",
            "nightly",
            "nightly-preview",
            "reocr",
            "reread",
            "clinical",
            "scorecard",
            "dry_report",
        ),
        "tools/curated.py (insert_curated_run call sites)",
    ),  # fmt: skip
    "curated_run_status": _here(
        ("running", "ok", "partial", "aborted", "failed", "interrupted", "deferred"),
        "database._curated, tools/curated.py, curated.runner.RunReport",
    ),
    "sync_trigger": _here(
        ("scheduled", "manual", "nightly", "startup", "curated"),
        "database._operational.insert_sync_history call sites",
    ),
    "sync_status": _here(("running", "completed", "failed", "timeout"), "database._operational"),
    # session diary
    "diary_entry_type": _from("oncofiles.models", "EntryType", _values),
    "diary_participant": _with(
        _Spec(
            source="oncofiles.tools.conversations.DIARY_PARTICIPANTS (+ deprecated 'oncoteam')",
            load=lambda: (*_obj("oncofiles.tools.conversations", "DIARY_PARTICIPANTS"), "oncoteam"),
        ),
        deprecated=("oncoteam",),
    ),
    "diary_source": _here(("live", "import"), "tools/conversations.py, import_transcripts.py"),
    "diary_session_type": _here(("patient", "technical"), "tools/conversations.py"),
    # operations and accounts
    "auth_method": _here(
        (
            "oauth",
            "patient_bearer",
            "static_bearer",
            "stdio",
            "none",
            "dashboard_session",
            "signal",
            "scorecard",
            "builder_key",
        ),
        "persistent_oauth.caller_auth_method; chat.core.turn_identity (chat_turn rows, #709)",
    ),
    "mcp_client_kind": _from("oncofiles.usage", "CLIENT_KINDS"),
    "chat_turn_result": _from("oncofiles.usage", "CHAT_TURN_RESULTS"),
    "chat_turn_channel": _from("oncofiles.usage", "CHAT_TURN_CHANNELS"),
    "usage_signal": _from("oncofiles.usage", "SIGNALS"),
    "llm_caller": _from("oncofiles.curated.llm", "CALLERS"),
    "llm_lane": _from("oncofiles.curated.llm_lanes", "LANES"),
    "discovery_signal": _from("oncofiles.ai_channels", "SIGNALS"),
    "discovery_class": _from("oncofiles.ai_channels", "CLASSES"),
    "tool_call_status": _here(("ok", "error"), "audit_middleware.py"),
    "prompt_call_type": _from("oncofiles.models", "PromptCallType", _values),
    "prompt_status": _here(
        ("ok", "error", "dedup_hit"), "prompt_logger; dedup_hit only on rows from before #930"
    ),
    "audit_action": _here(
        ("create", "update", "delete", "restore"), "database._clinical_records, _facts"
    ),
    "patient_tier": _from("oncofiles.budget", "TIER_CAPS_EUR", list),
    "patient_type": _here(("oncology", "general"), "patient_context (patient_type)"),
    "subject_kind": _from("oncofiles.record_target", "SUBJECT_KINDS"),  # #1557
    "language": _from("oncofiles.i18n", "STRINGS", list),
    "newsletter_status": _here(
        ("pending", "verified", "unsubscribed"), "migration 055 (column default + timestamps)"
    ),
    "oauth_provider": _here(("google",), "models.OAuthToken.provider"),
    "mcp_token_type": _here(("access", "refresh"), "persistent_oauth.py"),
    "onboarding_event_type": _here(
        (
            "created",
            "oauth_ok",
            "folder_set",
            "first_sync",
            "first_ai",
            "stuck_24h",
            "oauth_failure",
            "doc_limit_hit",
        ),
        "migration 070 / server.py",
    ),  # fmt: skip
    "calendar_event_status": _with(
        _here(
            ("confirmed", "tentative", "cancelled"),
            "calendar_entries (legacy calendar sync, retired in #1317; Google's value)",
        ),
        standard="Google Calendar API Event.status",
    ),
    "device_kind": _here(("llm-extractor",), "curated.clinical_store.device_id_for"),
    "dashboard_access_event": _from("oncofiles.database._access_log", "DASHBOARD_ACCESS_EVENTS"),
    "inbound_job_state": _from("oncofiles.database._inbound_jobs", "INBOUND_JOB_STATES"),
    "inbound_claimed_job_state": _from("oncofiles.database._inbound_claimed", "CLAIMED_JOB_STATES"),
    "consent_kind": _from("oncofiles.patient_consent", "CONSENT_KINDS"),
    "trial_source": _from("oncofiles.database._trials", "TRIAL_SOURCES"),
    "inbound_quarantine_state": _from(
        "oncofiles.database._inbound_quarantine", "QUARANTINE_STATES"
    ),
    "inbound_quarantine_action": _from(
        "oncofiles.database._inbound_quarantine", "QUARANTINE_ACTIONS"
    ),
    "chat_channel": _from("oncofiles.database._chat", "CHAT_CHANNELS"),
    "chat_role": _from("oncofiles.database._chat", "CHAT_ROLES"),
    "fact_review_outbox_state": _from(
        "oncofiles.database._fact_review", "FACT_REVIEW_OUTBOX_STATES"
    ),
    "auto_extract_stage": _from("oncofiles.database._auto_extract", "AUTO_EXTRACT_STAGES"),
    "auto_extract_state": _from("oncofiles.database._auto_extract", "AUTO_EXTRACT_STATES"),
    "lesion_link_decision": _from("oncofiles.lesion_links", "DECISIONS"),
    "lesion_link_rule": _from("oncofiles.lesion_links", "RULES"),
    "lesion_link_match_reason": _from("oncofiles.lesion_links", "MATCH_REASONS"),
    "lifecycle_mail_kind": _from("oncofiles.database._lifecycle_mail", "LIFECYCLE_MAIL_KINDS"),
    "lang_source": _from("oncofiles.database._account_prefs", "LANG_SOURCES"),
    "device_source": _from("oncofiles.database._device_sources", "DEVICE_SOURCES"),
    "device_import_state": _from("oncofiles.database._device_sources", "IMPORT_STATES"),
    "device_import_code": _from("oncofiles.database._device_sources", "IMPORT_CODES"),
    "calendar_sync_result": _from("oncofiles.database._calendar_sources", "SYNC_RESULTS"),
    "withings_status": _from("oncofiles.database._withings", "WITHINGS_STATUSES"),
    "builder_key_kind": _from("oncofiles.builder_keys", "KINDS"),
    "builder_key_scope": _from("oncofiles.builder_keys", "SCOPES"),
    "withings_pull_result": _from("oncofiles.database._withings", "WITHINGS_PULL_RESULTS"),
    "patient_member_role": _from("oncofiles.database._members", "MEMBER_ROLES"),
    "patient_member_status": _from("oncofiles.database._members", "MEMBER_STATUSES"),
    "patient_member_mail_kind": _from("oncofiles.database._members", "MEMBER_MAIL_KINDS"),
    # care workspace (#1496)
    "care_item_status": _from("oncofiles.care_workspace", "STATUSES"),
    "care_actor": _from("oncofiles.care_workspace", "ACTORS"),
    "care_area": _from("oncofiles.care_workspace", "AREAS"),
    "care_event_action": _from("oncofiles.care_workspace", "EVENT_ACTIONS"),
    "care_question_status": _from("oncofiles.care_workspace", "QUESTION_STATUSES"),
    "care_option_kind": _from("oncofiles.care_workspace", "OPTION_KINDS"),
    "care_phase_class": _from("oncofiles.care_workspace", "PHASE_CLASSES"),
    "care_verdict": _from("oncofiles.care_workspace", "VERDICTS"),
    "care_signal_verdict": _from("oncofiles.care_workspace", "SIGNAL_VERDICTS"),
    # outreach CRM (#1175)
    "outreach_stage": _from("oncofiles.outreach", "STAGES"),
    "outreach_waiting_on": _from("oncofiles.outreach", "WAITING_ON"),
    "outreach_lead_type": _from("oncofiles.outreach", "LEAD_TYPES"),
    "outreach_channel": _from("oncofiles.outreach", "CHANNELS"),
    "outreach_contact_status": _from("oncofiles.outreach", "CONTACT_STATUSES"),
    "outreach_trigger_type": _from("oncofiles.outreach", "TRIGGER_TYPES"),
    "outreach_direction": _from("oncofiles.outreach", "DIRECTIONS"),
    "outreach_actor": _from("oncofiles.outreach", "ACTORS"),
    "outreach_event_action": _from("oncofiles.outreach", "EVENT_ACTIONS"),
    "outreach_lang": _from("oncofiles.outreach", "LANGS"),
    # exercise programs (#1353)
    "body_region": _from("oncofiles.exercises", "BODY_REGIONS"),
    "exercise_side": _from("oncofiles.exercises", "SIDES"),
    "exercise_source_role": _from("oncofiles.exercises", "SOURCE_ROLES"),
    # learned composite readings (#1582)
    "composite_source": _from("oncofiles.chat_split", "SOURCES"),
    "chat_unit_source": _from("oncofiles.chat_store", "UNIT_SOURCES"),
    # artifact registry (#1408)
    "artifact_status": _from("oncofiles.artifacts", "STATUSES"),
    # chat statements (#1558)
    "chat_statement_kind": _from("oncofiles.chat_store", "KINDS"),
    "chat_statement_date_source": _from("oncofiles.chat_store", "DATE_SOURCES"),
    "chat_statement_status": _from("oncofiles.chat_store", "STATUSES"),
    "chat_statement_retract_reason": _from("oncofiles.chat_store", "RETRACT_REASONS"),
    "chat_confirmation_state": _from("oncofiles.chat_store", "CONFIRMATION_STATES"),
    "chat_confirmed_channel": _from("oncofiles.chat_store", "CONFIRMED_CHANNELS"),
    "chat_document_relation": _from("oncofiles.chat_store", "DOCUMENT_RELATIONS"),
    # administrative events (#1674)
    "admin_event_kind": _from("oncofiles.admin_events", "KINDS"),
    "admin_event_action": _from("oncofiles.admin_events", "ACTIONS"),
    "admin_event_form": _from("oncofiles.admin_events", "FORMS"),
    "admin_event_status": _from("oncofiles.admin_events", "STATUSES"),
    "admin_suggestion_state": _from("oncofiles.admin_suggestions", "STATES"),
    # direct-to-consumer genetics (#1455, personal use)
    "dtc_provider": _from("oncofiles.dtc_genetics", "PROVIDERS"),
    "dtc_status": _from("oncofiles.dtc_genetics", "STATUSES"),
    "dtc_category": _from("oncofiles.dtc_genetics", "CATEGORIES"),
    "dtc_history_change": _from("oncofiles.database._dtc_genetics", "HISTORY_CHANGES"),
}

# (table, column) → domain. Every enum-like column is here, in
# REFERENCE_CODE_COLUMNS or in FREE_TEXT_BY_DESIGN (lint: test_schema_conventions).
_FACT_TABLES = (
    "clinical_records", "conditions", "cancer_stages", "encounters", "medication_events",
    "procedures", "reports", "specimens", "treatment_courses", "treatment_cycles",
)  # fmt: skip
COLUMN_DOMAINS: dict[tuple[str, str], str] = {
    **{(t, "verification"): "verification" for t in _FACT_TABLES},
    ("documents", "category"): "document_category",
    ("documents", "sync_state"): "sync_state",
    ("document_cross_references", "relationship"): "cross_reference_relationship",
    ("document_references", "kind"): "document_reference_kind",
    ("clinical_records", "record_type"): "clinical_record_type",
    ("fact_codes", "category"): "clinical_record_type",
    ("clinical_records", "status"): "clinical_record_status",
    ("clinical_records", "flag"): "observation_interpretation",
    ("clinical_records", "interpretation_code"): "observation_interpretation",
    ("lab_values", "flag"): "observation_interpretation",
    ("clinical_records", "result_status"): "observation_status",
    ("clinical_records", "value_comparator"): "value_comparator",
    ("clinical_records", "effective_precision"): "date_precision",
    ("encounters", "source"): "extraction_method",
    ("links", "source"): "extraction_method",
    ("codings", "owner_type"): "coding_owner_type",
    ("identifiers", "owner_type"): "identifier_owner_type",
    ("provenance", "target_type"): "provenance_target_type",
    ("links", "from_type"): "link_entity_type",
    ("links", "to_type"): "link_entity_type",
    ("provenance", "activity"): "provenance_activity",
    ("provenance", "agent_role"): "provenance_agent_role",
    ("identifiers", "system"): "identifier_system",
    ("codings", "equivalence"): "concept_map_equivalence",
    ("conditions", "category"): "condition_category",
    ("conditions", "clinical_status"): "condition_clinical_status",
    ("conditions", "clinical_certainty"): "condition_verification_status",
    ("cancer_stages", "system"): "cancer_stage_system",
    ("cancer_stages", "prefix"): "tnm_prefix",
    ("treatment_courses", "intent"): "treatment_intent",
    ("treatment_courses", "status"): "careplan_status",
    ("treatment_cycles", "status"): "treatment_cycle_status",
    ("medication_events", "kind"): "medication_event_kind",
    ("medication_events", "status"): "medication_status",
    ("medication_events", "normalization_basis"): "dose_normalization_basis",
    ("procedures", "kind"): "procedure_kind",
    ("reports", "status"): "report_status",
    ("encounters", "kind"): "encounter_kind",
    ("encounters", "status"): "encounter_status",
    ("curated_runs", "trigger"): "curated_run_trigger",
    ("curated_runs", "status"): "curated_run_status",
    ("sync_history", "sync_trigger"): "sync_trigger",
    ("sync_history", "status"): "sync_status",
    ("conversation_entries", "entry_type"): "diary_entry_type",
    ("conversation_entries", "participant"): "diary_participant",
    ("conversation_entries", "source"): "diary_source",
    ("conversation_entries", "session_type"): "diary_session_type",
    ("activity_log", "auth_method"): "auth_method",
    ("activity_log", "client_kind"): "mcp_client_kind",
    ("activity_log", "result"): "chat_turn_result",
    ("activity_log", "channel"): "chat_turn_channel",
    ("usage_daily", "signal"): "usage_signal",
    ("llm_usage_daily", "caller_code"): "llm_caller",
    ("llm_usage_daily", "lane"): "llm_lane",
    ("llm_usage_system_daily", "caller_code"): "llm_caller",
    ("llm_usage_system_daily", "lane"): "llm_lane",
    ("discovery_daily", "signal"): "discovery_signal",
    ("discovery_daily", "class_code"): "discovery_class",
    ("activity_log", "status"): "tool_call_status",
    ("prompt_log", "call_type"): "prompt_call_type",
    ("prompt_log", "status"): "prompt_status",
    ("clinical_record_audit", "action"): "audit_action",
    ("patients", "tier"): "patient_tier",
    # Legacy, unused column (#824): the type lives in patient_context.patient_type.
    ("patients", "profile"): "patient_type",
    ("patients", "preferred_lang"): "language",
    ("patients", "subject_kind"): "subject_kind",
    ("account_preferences", "lang"): "language",
    ("account_preferences", "lang_source"): "lang_source",
    ("device_ingest_tokens", "source"): "device_source",
    ("device_source_settings", "source"): "device_source",
    ("device_source_settings", "import_state"): "device_import_state",
    ("device_source_settings", "import_code"): "device_import_code",
    ("calendar_sources", "last_result"): "calendar_sync_result",
    ("withings_connections", "status"): "withings_status",
    ("patient_tokens", "key_kind"): "builder_key_kind",
    ("patient_tokens", "scope"): "builder_key_scope",
    ("withings_connections", "last_pull_result"): "withings_pull_result",
    ("newsletter_subscribers", "status"): "newsletter_status",
    ("oauth_tokens", "provider"): "oauth_provider",
    ("mcp_oauth_tokens", "token_type"): "mcp_token_type",
    ("onboarding_events", "event_type"): "onboarding_event_type",
    ("calendar_entries", "status"): "calendar_event_status",
    ("devices", "kind"): "device_kind",
    ("dashboard_access_log", "event"): "dashboard_access_event",
    ("inbound_jobs", "state"): "inbound_job_state",
    ("inbound_claimed_jobs", "state"): "inbound_claimed_job_state",
    ("patient_consents", "kind"): "consent_kind",
    ("trial_accounts", "source"): "trial_source",
    ("inbound_quarantine", "state"): "inbound_quarantine_state",
    ("inbound_quarantine_tokens", "action"): "inbound_quarantine_action",
    ("chat_messages", "channel"): "chat_channel",
    ("chat_messages", "role"): "chat_role",
    ("fact_review_outbox", "state"): "fact_review_outbox_state",
    ("auto_extract_state", "stage"): "auto_extract_stage",
    ("auto_extract_state", "state"): "auto_extract_state",
    ("lesion_link_reviews", "decision"): "lesion_link_decision",
    ("lesion_link_reviews", "proposed_as"): "lesion_link_rule",
    ("lesion_link_reviews", "match_reason"): "lesion_link_match_reason",
    ("lifecycle_mail_log", "kind"): "lifecycle_mail_kind",
    ("patient_members", "role"): "patient_member_role",
    ("patient_members", "status"): "patient_member_status",
    ("patient_member_mails", "kind"): "patient_member_mail_kind",
    ("patient_members", "mail_lang"): "language",
    ("agent_rules", "status"): "care_item_status",
    ("agent_rules", "updated_via"): "care_actor",
    ("doctor_questions", "status"): "care_question_status",
    ("care_options", "kind"): "care_option_kind",
    ("care_options", "phase_class"): "care_phase_class",
    ("care_options", "verdict"): "care_verdict",
    ("care_options", "updated_via"): "care_actor",
    ("care_runs", "status"): "care_item_status",
    ("care_sources", "status"): "care_item_status",
    ("care_sources", "updated_via"): "care_actor",
    ("care_signals", "verdict"): "care_signal_verdict",
    ("care_signals", "updated_via"): "care_actor",
    ("care_runs", "updated_via"): "care_actor",
    ("doctor_questions", "updated_via"): "care_actor",
    ("care_events", "area"): "care_area",
    ("care_events", "action"): "care_event_action",
    ("care_events", "actor"): "care_actor",
    ("outreach_leads", "stage"): "outreach_stage",
    ("outreach_leads", "waiting_on"): "outreach_waiting_on",
    ("outreach_leads", "lead_type"): "outreach_lead_type",
    ("outreach_leads", "channel"): "outreach_channel",
    ("outreach_leads", "contact_status"): "outreach_contact_status",
    ("outreach_leads", "trigger_type"): "outreach_trigger_type",
    ("outreach_leads", "draft_lang"): "outreach_lang",
    ("outreach_leads", "updated_via"): "outreach_actor",
    ("outreach_messages", "direction"): "outreach_direction",
    ("outreach_messages", "channel"): "outreach_channel",
    ("outreach_messages", "created_via"): "outreach_actor",
    ("outreach_events", "action"): "outreach_event_action",
    ("outreach_events", "actor"): "outreach_actor",
    ("exercise_prescriptions", "verification"): "verification",
    ("exercise_prescriptions", "body_region"): "body_region",
    ("exercise_prescriptions", "side"): "exercise_side",
    ("fact_code_composites", "source"): "composite_source",
    ("chat_statements", "unit_source"): "chat_unit_source",
    ("exercise_sources", "role"): "exercise_source_role",
    ("artifacts", "status"): "artifact_status",
    ("artifacts", "client_kind"): "mcp_client_kind",
    ("chat_statements", "kind"): "chat_statement_kind",
    ("chat_statements", "value_comparator"): "value_comparator",
    ("chat_statements", "date_precision"): "date_precision",
    ("chat_statements", "date_source"): "chat_statement_date_source",
    ("chat_statements", "client_kind"): "mcp_client_kind",
    ("chat_statements", "status"): "chat_statement_status",
    ("chat_statements", "retract_reason"): "chat_statement_retract_reason",
    ("chat_statements", "confirmation_state"): "chat_confirmation_state",
    ("chat_statements", "confirmed_channel"): "chat_confirmed_channel",
    ("chat_statements", "document_relation"): "chat_document_relation",
    ("admin_event_suggestions", "kind"): "admin_event_kind",
    ("admin_event_suggestions", "action"): "admin_event_action",
    ("admin_event_suggestions", "state"): "admin_suggestion_state",
    ("admin_events", "kind"): "admin_event_kind",
    ("admin_events", "action"): "admin_event_action",
    ("admin_events", "document_form"): "admin_event_form",
    ("admin_events", "status"): "admin_event_status",
    ("admin_events", "client_kind"): "mcp_client_kind",
    ("admin_events", "retract_reason"): "chat_statement_retract_reason",
    ("admin_events", "verification"): "verification",
    ("genetic_test_snapshots", "provider"): "dtc_provider",
    ("genetic_predispositions", "provider"): "dtc_provider",
    ("genetic_predispositions", "status"): "dtc_status",
    ("genetic_predispositions", "category"): "dtc_category",
    ("genetic_predisposition_history", "change"): "dtc_history_change",
}

# Codes used as keys into a reference table or an external code system that this
# registry does not enumerate (rule 4: fine when stable and controlled).
REFERENCE_CODE_COLUMNS: dict[tuple[str, str], str] = {
    ("genetic_predispositions", "provider_code"): "the DTC provider's own result code "
    "(#1455; upper-case letters, digits, underscores), an open set per provider",
    ("fact_codes", "code"): "primary key of the fact-code reference table (seeded by migrations)",
    ("clinical_records", "code"): "fact_codes.code (no FK yet; legacy, see conventions doc)",
    ("chat_statements", "code"): "fact_codes.code of a tidied chat statement (#1558); "
    "checked against fact_codes on write",
    ("codings", "code"): "a code in the system named by codings.system (ICD-10, LOINC, HGVS …)",
    ("codings", "system"): "code-system URI / OID (FHIR Coding.system); open set, "
    "export filtered by fhir.terminology.allowed_system",
    ("organizations", "code"): "natural key of a shared organisation (UNIQUE)",
    ("departments", "code"): "natural key of a department within its organisation (UNIQUE)",
    ("documents", "mime_type"): "IANA media type",
    ("exercise_codes", "code"): "natural key of the shared exercise vocabulary "
    "(UNIQUE, seeded by migrations, #1353)",
}

# Enum-like by name, free text on purpose. A column holding a printed value
# keeps it verbatim; a coded value goes to codings or a *_code column.
FREE_TEXT_BY_DESIGN: dict[tuple[str, str], str] = {
    ("clinical_records", "source"): "caller's provenance tag; open family "
    "(manual, ai-extract, curated-extract, mcp-*, import-*)",
    ("clinical_record_notes", "source"): "caller's provenance tag (dashboard, mcp-*, …)",
    ("clinical_record_audit", "source"): "provenance tag of the writer (copied from the fact "
    "or the review tool)",
    ("documents", "source"): "added in migration 026 for the import channel, never written",
    ("newsletter_subscribers", "source"): "landing-page placement sent by the browser (≤ 50 chars)",
    ("research_entries", "source"): "external source name; Oncoteam sunset table (#721), read only",
    ("treatment_events", "event_type"): "caller-chosen label in the deprecated table "
    "(replaced by treatment_courses / cycles, #711)",
    ("clinical_analyses", "analysis_type"): "caller-chosen label, Oncoteam sunset table (#721)",
    ("clinical_analyses", "produced_by"): "caller-chosen producer, Oncoteam sunset table (#721)",
    ("fact_rereads", "engine"): "OCR engine / model identifier string (open set, like "
    "prompt_log.model)",
    ("codings", "mapped_by"): "name of the device or person that mapped the code",
    ("medication_events", "route"): "route AS PRINTED ('i.v.', 'p.o.'); the coded EDQM route "
    "belongs in codings (legacy name, rule 6 would say route_printed)",
    ("conditions", "laterality"): "printed laterality, shown next to body_site",
    ("procedures", "laterality"): "printed laterality, shown next to body_site",
    ("procedures", "outcome"): "printed outcome (FHIR Procedure.outcome is a CodeableConcept)",
    ("treatment_courses", "setting"): "no writer yet; register a domain before coding it",
    ("reports", "category"): "no writer yet; FHIR DiagnosticReport.category is a "
    "CodeableConcept, register a domain before coding it",
    ("practitioners", "role"): "no writer yet; printed role of the doctor",
    ("organizations", "kind"): "no writer yet",
    ("links", "relation"): "no production writer yet (#603); register a domain with the first one",
    ("dashboard_access_log", "route"): "name of the dashboard endpoint that made the ACL "
    "decision (open set, grows with the routes)",
    ("auto_extract_state", "result_code"): "outcome code of the last attempt (#1137): a job "
    "result or skip code, or an exception class name (open set)",
    ("outreach_leads", "person_role"): "the contact person's job title as the caller "
    "writes it (#1175)",
    ("outreach_leads", "contact_source"): "where the work contact was found, as the caller "
    "describes it (#1175); the URL is contact_source_url",
}


# ── labels ───────────────────────────────────────────────────────────────

_CATEGORY_EN = {
    "labs": "Lab results",
    "report": "Medical reports",
    "imaging": "Imaging",
    "pathology": "Pathology",
    "genetics": "Genetic tests",
    "hereditary_genetics": "Hereditary genetics",
    "surgery": "Surgery",
    "consultation": "Consultations",
    "prescription": "Prescriptions",
    "referral": "Referrals",
    "discharge": "Discharge reports",
    "chemo_sheet": "Chemotherapy protocols",
    "reference": "Reference material",
    "advocate": "Patient advocate notes",
    "admin": "Administrative documents",
    "other": "Other",
    "vaccination": "Vaccination",
    "dental": "Dental records",
    "preventive": "Preventive check-ups",
    "transcript": "Visit transcript",
    "video": "Video (exercises, rehabilitation)",
    "surgical_report": "Surgical reports",
    "discharge_summary": "Discharge summaries",
}
# SK labels that differ from the Drive folder name (``gdrive_folders.FOLDER_SK``):
# a visit transcript is labelled per document ("Prepis návštevy"), its folder
# in the plural ("prepisy návštev").
_CATEGORY_SK = {
    "transcript": "Prepis návštevy",
    "video": "Video (cvičenia, rehabilitácia)",
    "admin": "Administratívne doklady",
    # #1645 U-036: group labels in the reader's words
    "imaging": "Zobrazovacie vyšetrenia",
    "surgical_report": "Operačné protokoly",
    "discharge_summary": "Prepúšťacie správy",
}
_INTERPRETATION_SK = {
    "H": "Vysoká hodnota",
    "L": "Nízka hodnota",
    "HH": "Kriticky vysoká hodnota",
    "LL": "Kriticky nízka hodnota",
    "A": "Abnormálna hodnota",
    "AA": "Kriticky abnormálna hodnota",
    "N": "V norme",
}
_ENTITY_LABELS: dict[str, tuple[str, str]] = {
    "condition": ("Diagnóza", "Condition"),
    "cancer_stage": ("Štádium nádoru", "Cancer stage"),
    "treatment_course": ("Liečebný režim", "Treatment course"),
    "treatment_cycle": ("Cyklus liečby", "Treatment cycle"),
    "medication_event": ("Predpis alebo podanie lieku", "Medication event"),
    "procedure": ("Výkon", "Procedure"),
    "specimen": ("Vzorka", "Specimen"),
    "report": ("Správa z vyšetrenia", "Diagnostic report"),
    "fact": ("Klinický údaj", "Clinical fact"),
    "document": ("Dokument", "Document"),
    "encounter": ("Návšteva alebo pobyt", "Encounter"),
    "practitioner": ("Lekár", "Practitioner"),
    "organization": ("Zdravotnícke zariadenie", "Organisation"),
    "department": ("Oddelenie", "Department"),
    "device": ("Nástroj (extraktor)", "Device (extractor)"),
    "fact_code": ("Kód údaja", "Fact code"),
    "treatment_event": ("Liečebná udalosť", "Treatment event"),
    "conversation": ("Záznam v denníku", "Diary entry"),
    "exercise_prescription": ("Cvičenie z programu", "Exercise prescription"),
}

# domain → code → (label_sk, label_en), for domains without a label source elsewhere
_LABELS: dict[str, dict[str, tuple[str, str]]] = {
    "sync_state": {
        "synced": ("Synchronizovaný", "Synced"),
        "pending": ("Čaká na synchronizáciu", "Pending"),
        "conflict": ("Konflikt", "Conflict"),
        "deleted_remote": ("Zmazaný na Drive", "Deleted on Drive"),
    },
    "cross_reference_relationship": {
        "same_visit": ("Tá istá návšteva", "Same visit"),
        "follow_up": ("Nadväzuje", "Follow-up"),
        "supersedes": ("Nahrádza", "Supersedes"),
        "related": ("Súvisí", "Related"),
        "contradicts": ("V rozpore", "Contradicts"),
    },
    "document_reference_kind": {"vaccination": ("Očkovanie", "Vaccination")},
    "clinical_record_type": {
        "lab": ("Laboratórna hodnota", "Lab value"),
        "finding": ("Nález", "Finding"),
        "medication": ("Liek", "Medication"),
        "treatment_event": ("Liečebná udalosť", "Treatment event"),
        "biomarker": ("Biomarker", "Biomarker"),
        "condition": ("Diagnóza", "Condition"),
        "procedure": ("Výkon", "Procedure"),
        "imaging": ("Zobrazovacie vyšetrenie", "Imaging"),
        "pathology": ("Patológia", "Pathology"),
        "genetic_variant": ("Genetický variant", "Genetic variant"),
        "allergy": ("Alergia", "Allergy"),
        "vital": ("Vitálna funkcia", "Vital sign"),
        "tumor_marker": ("Nádorový marker", "Tumour marker"),
        "device_metric": ("Údaj zo zariadenia", "Device metric"),
    },
    "clinical_record_status": {
        "active": ("Aktívne", "Active"),
        "resolved": ("Vyriešené", "Resolved"),
        "suspected": ("Podozrenie", "Suspected"),
        "confirmed": ("Potvrdené", "Confirmed"),
        "normal": ("V norme", "Normal"),
        "abnormal": ("Abnormálne", "Abnormal"),
        "high": ("Zvýšené", "High"),
        "low": ("Znížené", "Low"),
    },
    "observation_status": {
        "registered": ("Zaregistrovaný", "Registered"),
        "preliminary": ("Predbežný", "Preliminary"),
        "final": ("Konečný", "Final"),
        "amended": ("Pozmenený", "Amended"),
        "corrected": ("Opravený", "Corrected"),
        "cancelled": ("Zrušený", "Cancelled"),
        "entered-in-error": ("Zadaný omylom", "Entered in error"),
        "unknown": ("Neznámy", "Unknown"),
    },
    "value_comparator": {
        "<": ("Menej ako", "Less than"),
        "<=": ("Menej alebo rovné", "Less than or equal to"),
        ">": ("Viac ako", "Greater than"),
        ">=": ("Viac alebo rovné", "Greater than or equal to"),
    },
    "date_precision": {
        "year": ("Rok", "Year"),
        "month": ("Mesiac", "Month"),
        "day": ("Deň", "Day"),
        "datetime": ("Dátum a čas", "Date and time"),
    },
    "extraction_method": {
        "rule": ("Pravidlový parser", "Rule parser"),
        "llm": ("Lokálny jazykový model", "Local language model"),
        "calendar": ("Kalendár Google", "Google Calendar"),
    },
    "provenance_activity": {
        "extract": ("Extrakcia", "Extraction"),
        "reread": ("Opätovné prečítanie", "Re-read"),
        "verify": ("Overenie", "Verification"),
        "correct": ("Oprava", "Correction"),
        "import": ("Import", "Import"),
        "manual": ("Ručné zadanie", "Manual entry"),
        "derive": ("Odvodené z inej položky", "Derived from another item"),
    },
    "provenance_agent_role": {
        "assembler": ("Zostavovateľ", "Assembler"),
        "verifier": ("Overovateľ", "Verifier"),
        "author": ("Autor", "Author"),
        "enterer": ("Zapisovateľ", "Enterer"),
        "informant": ("Informátor (kto to povedal)", "Informant (who said it)"),
    },
    "concept_map_equivalence": {
        "relatedto": ("Súvisí", "Related to"),
        "equivalent": ("Ekvivalentný", "Equivalent"),
        "equal": ("Rovnaký", "Equal"),
        "wider": ("Širší", "Wider"),
        "subsumes": ("Zahŕňa", "Subsumes"),
        "narrower": ("Užší", "Narrower"),
        "specializes": ("Špecializuje", "Specializes"),
        "inexact": ("Nepresný", "Inexact"),
        "unmatched": ("Bez zhody", "Unmatched"),
        "disjoint": ("Disjunktný", "Disjoint"),
    },
    "condition_category": {
        "problem-list-item": ("Položka zoznamu problémov", "Problem list item"),
        "encounter-diagnosis": ("Diagnóza pri návšteve", "Encounter diagnosis"),
    },
    "condition_clinical_status": {
        "active": ("Aktívna", "Active"),
        "recurrence": ("Recidíva", "Recurrence"),
        "relapse": ("Relaps", "Relapse"),
        "inactive": ("Neaktívna", "Inactive"),
        "remission": ("Remisia", "Remission"),
        "resolved": ("Vyliečená", "Resolved"),
    },
    "condition_verification_status": {
        "unconfirmed": ("Nepotvrdená", "Unconfirmed"),
        "provisional": ("Predbežná", "Provisional"),
        "differential": ("Diferenciálna", "Differential"),
        "confirmed": ("Potvrdená", "Confirmed"),
        "refuted": ("Vyvrátená", "Refuted"),
        "entered-in-error": ("Zadaná omylom", "Entered in error"),
    },
    "cancer_stage_system": {"UICC": ("UICC", "UICC"), "AJCC": ("AJCC", "AJCC")},
    "tnm_prefix": {
        "c": ("Klinické (c)", "Clinical (c)"),
        "p": ("Patologické (p)", "Pathological (p)"),
        "yc": ("Klinické po liečbe (yc)", "Clinical after therapy (yc)"),
        "yp": ("Patologické po liečbe (yp)", "Pathological after therapy (yp)"),
        "r": ("Recidíva (r)", "Recurrence (r)"),
    },
    "treatment_intent": {
        "neoadjuvant": ("Neoadjuvantná", "Neoadjuvant"),
        "adjuvant": ("Adjuvantná", "Adjuvant"),
        "palliative": ("Paliatívna", "Palliative"),
        "curative": ("Kuratívna", "Curative"),
    },
    "careplan_status": {
        "draft": ("Návrh", "Draft"),
        "active": ("Prebieha", "Active"),
        "on-hold": ("Pozastavená", "On hold"),
        "revoked": ("Zrušená", "Revoked"),
        "completed": ("Ukončená", "Completed"),
        "entered-in-error": ("Zadaná omylom", "Entered in error"),
        "unknown": ("Neznámy stav", "Unknown"),
    },
    "treatment_cycle_status": {
        "planned": ("Plánovaný", "Planned"),
        "administered": ("Podaný", "Administered"),
        "postponed": ("Odložený", "Postponed"),
        "cancelled": ("Zrušený", "Cancelled"),
    },
    "medication_event_kind": {
        "request": ("Predpis", "Request"),
        "administration": ("Podanie", "Administration"),
        "statement": ("Záznam o užívaní", "Statement"),
        "dispense": ("Výdaj", "Dispense"),
    },
    "medication_status": {
        "active": ("Aktívny", "Active"),
        "on-hold": ("Pozastavený", "On hold"),
        "cancelled": ("Zrušený", "Cancelled"),
        "completed": ("Ukončený", "Completed"),
        "entered-in-error": ("Zadaný omylom", "Entered in error"),
        "stopped": ("Vysadený", "Stopped"),
        "draft": ("Návrh", "Draft"),
        "unknown": ("Neznámy", "Unknown"),
        "in-progress": ("Prebieha", "In progress"),
        "not-done": ("Nepodaný", "Not done"),
        "intended": ("Zamýšľaný", "Intended"),
        "not-taken": ("Neužitý", "Not taken"),
    },
    "dose_normalization_basis": {
        "per_m2": ("Na m² povrchu tela", "Per m² body surface area"),
        "per_kg": ("Na kg hmotnosti", "Per kg body weight"),
        "flat": ("Fixná dávka", "Flat dose"),
    },
    "procedure_kind": {
        "surgery": ("Operácia", "Surgery"),
        "biopsy": ("Biopsia", "Biopsy"),
        "imaging": ("Zobrazovacie vyšetrenie", "Imaging"),
        "radiotherapy": ("Rádioterapia", "Radiotherapy"),
        "endoscopy": ("Endoskopia", "Endoscopy"),
        "other": ("Iný výkon", "Other"),
    },
    "report_status": {
        "registered": ("Zaregistrovaná", "Registered"),
        "partial": ("Čiastočná", "Partial"),
        "preliminary": ("Predbežná", "Preliminary"),
        "final": ("Konečná", "Final"),
        "amended": ("Pozmenená", "Amended"),
        "corrected": ("Opravená", "Corrected"),
        "appended": ("Doplnená", "Appended"),
        "cancelled": ("Zrušená", "Cancelled"),
        "entered-in-error": ("Zadaná omylom", "Entered in error"),
        "unknown": ("Neznámy stav", "Unknown"),
    },
    "encounter_kind": {
        "visit": ("Návšteva", "Visit"),
        "lab_draw": ("Odber", "Lab draw"),
        "imaging": ("Zobrazovacie vyšetrenie", "Imaging"),
        "procedure": ("Výkon", "Procedure"),
        "chemo_cycle": ("Cyklus chemoterapie", "Chemotherapy cycle"),
        "stay": ("Hospitalizácia", "Hospital stay"),
        "other": ("Iné", "Other"),
    },
    "encounter_status": {
        "planned": ("Plánovaná", "Planned"),
        "occurred": ("Uskutočnená", "Occurred"),
        "cancelled": ("Zrušená", "Cancelled"),
    },
    "curated_run_trigger": {
        "manual": ("Ručne", "Manual"),
        "mcp": ("Nástroj MCP", "MCP tool"),
        "dashboard": ("Dashboard", "Dashboard"),
        "auto": ("Priebežný režim", "Continuous mode"),
        "auto-preview": ("Náhľad priebežného režimu", "Continuous-mode preview"),
        "nightly": ("Nočný beh", "Nightly run"),
        "nightly-preview": ("Náhľad nočného behu", "Nightly preview"),
        "reocr": ("Nové OCR", "Re-OCR"),
        "reread": ("Opätovné prečítanie", "Re-read"),
        "clinical": ("Klinická extrakcia", "Clinical extraction"),
        "scorecard": ("Hodnotenie extrakcie", "Extraction scorecard"),
        "dry_report": ("Správa náhľadu extrakcie", "Extraction preview report"),
    },
    "curated_run_status": {
        "running": ("Prebieha", "Running"),
        "ok": ("Úspešný", "OK"),
        "partial": ("Čiastočný", "Partial"),
        "aborted": ("Zastavený kontrolou", "Aborted"),
        "failed": ("Zlyhal", "Failed"),
        "interrupted": ("Prerušený reštartom", "Interrupted"),
        "deferred": ("Odložený, priečinok sa ešte synchronizuje", "Deferred, folder still syncing"),
    },
    "sync_trigger": {
        "scheduled": ("Plánovaná", "Scheduled"),
        "manual": ("Ručná", "Manual"),
        "nightly": ("Nočná", "Nightly"),
        "startup": ("Pri štarte", "Startup"),
        "curated": ("Kurátorovaný priečinok", "Curated folder"),
    },
    "sync_status": {
        "running": ("Prebieha", "Running"),
        "completed": ("Dokončená", "Completed"),
        "failed": ("Zlyhala", "Failed"),
        "timeout": ("Vypršal čas", "Timed out"),
    },
    "diary_entry_type": {
        "summary": ("Zhrnutie", "Summary"),
        "decision": ("Rozhodnutie", "Decision"),
        "progress": ("Postup", "Progress"),
        "question": ("Otázka", "Question"),
        "note": ("Poznámka", "Note"),
    },
    "diary_participant": {
        "claude.ai": ("Claude.ai", "Claude.ai"),
        "claude-code": ("Claude Code", "Claude Code"),
        "chatgpt": ("ChatGPT", "ChatGPT"),
        "gemini": ("Gemini", "Gemini"),
        "other": ("Iný", "Other"),
        "oncoteam": ("Oncoteam (ukončený)", "Oncoteam (retired)"),
    },
    "diary_source": {
        "live": ("Priamo zo session", "Live session"),
        "import": ("Import prepisu", "Transcript import"),
    },
    "diary_session_type": {
        "patient": ("Pacientská", "Patient"),
        "technical": ("Technická", "Technical"),
    },
    "auth_method": {
        "oauth": ("OAuth", "OAuth"),
        "patient_bearer": ("Token pacienta", "Patient token"),
        "static_bearer": ("Statický token", "Static bearer token"),
        "stdio": ("Lokálne (stdio)", "Local (stdio)"),
        "none": ("Bez overenia", "None"),
        "dashboard_session": ("Prihlásenie do dashboardu", "Dashboard sign-in"),
        "signal": ("Signal", "Signal"),
        "scorecard": ("Hodnotenie chatu (na pozadí)", "Chat scorecard (background)"),
        "builder_key": ("Kľúč aplikácie", "Builder key"),
    },
    "mcp_client_kind": {
        "claude": ("Claude", "Claude"),
        "chatgpt": ("ChatGPT", "ChatGPT"),
        "loopback": ("Aplikácia na počítači", "App on this computer"),
        "bearer": ("Token", "Bearer token"),
        "stdio": ("Lokálne (stdio)", "Local (stdio)"),
        "other": ("Iný klient", "Other client"),
    },
    "chat_turn_result": {
        "answered": ("Odpovedané", "Answered"),
        "not_found": ("Nenájdené", "Not found"),
        "refused": ("Odmietnuté", "Refused"),
        "error": ("Chyba", "Error"),
    },
    "chat_turn_channel": {
        "dashboard": ("Dashboard", "Dashboard"),
        "signal": ("Signal", "Signal"),
        "scorecard": ("Hodnotenie chatu", "Chat scorecard"),
    },
    "usage_signal": {
        "session": ("Návšteva dashboardu", "Dashboard session"),
        "doc_detail_open": ("Otvorený detail dokumentu", "Document detail opened"),
        "quicklook_open": ("Otvorený rýchly náhľad", "Quick look opened"),
        "upload_file": ("Nahraný súbor", "File uploaded"),
        "export": ("Export údajov", "Data export"),
        "chat_turn": ("Otázka v chate", "Chat question"),
        "inbound_mail_filed": ("Zaradený e-mail s dokumentmi", "E-mail with documents filed"),
        "health_facts_save": ("Uložené zdravotné údaje z rozhovoru", "Health facts saved"),
        "health_facts_summary": ("Súhrn záznamu pre asistenta", "Record summary for an assistant"),
    },
    "llm_caller": {
        "ocr_ingest": ("Prepis strany (OCR)", "Page transcription (OCR)"),
        "ocr_retry": ("Opakovaný prepis takmer prázdnej strany", "Retry of a near-empty page"),
        "orientation": ("Otázka na otočenie strany", "Page orientation question"),
        "orientation_probe": ("Skúšobné čítanie otočenia", "Orientation probe reading"),
        "reocr_pass": ("Opätovné čítanie strany", "Re-OCR pass"),
        "reocr_tile": ("Opätovné čítanie polovice strany", "Re-OCR half page"),
        "reocr_check": ("Kontrolné čítanie druhým modelom", "Check reading by a second model"),
        "reocr_retry": ("Opakované čítanie pri re-OCR", "Re-OCR retry"),
        "classify": ("Zatriedenie dokumentu", "Document classification"),
        "extract_lab": ("Extrakcia laboratórnych hodnôt", "Lab value extraction"),
        "extract_lab_code": ("Návrh kódu laboratórnej položky", "Lab code proposal"),
        "health_facts_split": ("Rozdelenie hodnoty z rozhovoru", "Split of a value from a chat"),
        "extract_clinical": ("Extrakcia klinických údajov", "Clinical extraction"),
        "extract_exercise": ("Extrakcia cvičení", "Exercise extraction"),
        "extract_admin": ("Extrakcia úradných udalostí", "Administrative event extraction"),
        "chat": ("Chat", "Chat"),
        "chat_scorecard": ("Hodnotenie chatu", "Chat scorecard"),
        "holding_extract": ("Prepis dokumentu skúšobného účtu", "Trial document transcription"),
        "video_frames": ("Snímky videa", "Video keyframes"),
        "video_audio": ("Zvuk videa (prepis reči)", "Video audio (speech to text)"),
        "other": ("Iné", "Other"),
    },
    "llm_lane": {
        "interactive": ("Interaktívny (človek čaká)", "Interactive (a person waits)"),
        "background": ("Na pozadí", "Background"),
    },
    "discovery_signal": {
        "anon_tools_list": ("Anonymný zoznam nástrojov", "Anonymous tool list"),
        "dcr_registered": ("Registrácia klienta OAuth", "OAuth client registered"),
        "dcr_refused": ("Odmietnutá registrácia klienta", "OAuth client registration refused"),
        "consent_shown": ("Zobrazený súhlas", "Consent page shown"),
        "consent_accepted": ("Potvrdený súhlas", "Consent accepted"),
        "grant_issued": ("Vydaný prístup", "Grant issued"),
        "health_fact_stored": ("Uložený zdravotný údaj", "Health fact stored"),
        "health_fact_needs_info": ("Zdravotný údaj potrebuje doplniť", "Health fact needs info"),
        "health_fact_refused": ("Odmietnutý zdravotný údaj", "Health fact refused"),
    },
    "discovery_class": {
        "claude": ("Claude", "Claude"),
        "openai": ("OpenAI", "OpenAI"),
        "mistral": ("Mistral", "Mistral"),
        "perplexity": ("Perplexity", "Perplexity"),
        "registry_checker": ("Katalóg alebo kontrola registra", "Registry checker"),
        "chatgpt": ("ChatGPT", "ChatGPT"),
        "loopback": ("Aplikácia na počítači", "App on this computer"),
        "other": ("Iné", "Other"),
    },
    "tool_call_status": {"ok": ("OK", "OK"), "error": ("Chyba", "Error")},
    "prompt_call_type": {
        "ocr": ("OCR", "OCR"),
        "summary_tags": ("Zhrnutie a štítky", "Summary and tags"),
        "structured_metadata": ("Štruktúrované metadáta", "Structured metadata"),
        "filename_description": ("Popis do názvu súboru", "Filename description"),
        "email_classify": ("Klasifikácia e-mailu", "E-mail classification"),
        "calendar_classify": ("Klasifikácia udalosti", "Calendar classification"),
        "doc_composition": ("Zloženie dokumentu", "Document composition"),
        "doc_consolidation": ("Zlúčenie dokumentov", "Document consolidation"),
        "doc_relationships": ("Vzťahy dokumentov", "Document relationships"),
        "doc_classification": ("Klasifikácia dokumentu", "Document classification"),
        "vaccination_events": ("Očkovania", "Vaccination events"),
        "lab_values_extraction": ("Extrakcia laboratórnych hodnôt", "Lab value extraction"),
    },
    "prompt_status": {
        "ok": ("OK", "OK"),
        "error": ("Chyba", "Error"),
        "dedup_hit": ("Odpoveď z cache", "Deduplicated (cache hit)"),
    },
    "audit_action": {
        "create": ("Vytvorenie", "Create"),
        "update": ("Úprava", "Update"),
        "delete": ("Vymazanie", "Delete"),
        "restore": ("Obnovenie", "Restore"),
    },
    "patient_tier": {
        "free_onboarding": ("Úvodné obdobie zdarma", "Free onboarding"),
        "free": ("Zdarma", "Free"),
        "paid_basic": ("Platený základ", "Paid basic"),
        "paid_pro": ("Platený pro", "Paid pro"),
        "admin": ("Administrátor", "Admin"),
    },
    "patient_type": {
        "oncology": ("Onkologický pacient", "Oncology"),
        "general": ("Všeobecné zdravie", "General health"),
    },
    "language": {"en": ("Angličtina", "English"), "sk": ("Slovenčina", "Slovak")},
    # #1557 (maintainer decision 2026-12-21): also the default record label
    # (record_target.DEFAULT_LABELS reads it from here)
    "subject_kind": {
        "self": ("Môj záznam", "My record"),
        "cared_for": ("Záznam blízkeho", "Family member's record"),
        "child": ("Záznam dieťaťa", "Child's record"),
        "unknown": ("Záznam", "Record"),
    },
    "newsletter_status": {
        "pending": ("Čaká na potvrdenie", "Pending"),
        "verified": ("Potvrdený", "Verified"),
        "unsubscribed": ("Odhlásený", "Unsubscribed"),
    },
    "oauth_provider": {"google": ("Google", "Google")},
    "mcp_token_type": {
        "access": ("Prístupový token", "Access token"),
        "refresh": ("Obnovovací token", "Refresh token"),
    },
    "onboarding_event_type": {
        "created": ("Účet vytvorený", "Created"),
        "oauth_ok": ("Google pripojený", "Google connected"),
        "folder_set": ("Priečinok nastavený", "Folder set"),
        "first_sync": ("Prvá synchronizácia", "First sync"),
        "first_ai": ("Prvé spracovanie AI", "First AI processing"),
        "stuck_24h": ("Zaseknuté 24 h", "Stuck for 24 h"),
        "oauth_failure": ("Chyba pripojenia Google", "OAuth failure"),
        "doc_limit_hit": ("Dosiahnutý limit dokumentov", "Document limit reached"),
    },
    "calendar_event_status": {
        "confirmed": ("Potvrdená", "Confirmed"),
        "tentative": ("Predbežná", "Tentative"),
        "cancelled": ("Zrušená", "Cancelled"),
    },
    "device_kind": {"llm-extractor": ("Extraktor s jazykovým modelom", "LLM extractor")},
    "dashboard_access_event": {
        "sign_in": ("Prihlásenie", "Sign-in"),
        "patient_read": ("Čítanie cudzieho pacienta (admin)", "Admin read of another patient"),
        "acl_refused": ("Prístup odmietnutý", "Access refused"),
    },
    "inbound_job_state": {
        "pending": ("Čaká na spracovanie", "Pending"),
        "processing": ("Spracúva sa", "Processing"),
        "done": ("Spracované", "Done"),
        "failed": ("Zlyhalo", "Failed"),
    },
    "fact_review_outbox_state": {
        "pending": ("Čaká na zápis do Drive", "Waiting for the Drive write"),
        "written": ("Zapísané v Drive", "Written to Drive"),
        "failed": ("Zápis zlyhal", "Write failed"),
    },
    "auto_extract_stage": {
        "lab": ("Laboratórne hodnoty", "Lab values"),
        "clinical": ("Klinické údaje", "Clinical facts"),
    },
    "auto_extract_state": {
        "done": ("Hotovo", "Done"),
        "skipped": ("Vynechané", "Skipped"),
        "failed": ("Zlyhalo, skúsi sa znova", "Failed, will be retried"),
    },
    "lesion_link_decision": {
        "confirmed": ("Potvrdené: tá istá lézia", "Confirmed: the same lesion"),
        "rejected": ("Odmietnuté: iná lézia", "Rejected: a different lesion"),
    },
    "lesion_link_rule": {
        "machine": ("Totožnosť vytlačená v správe", "Identity printed in the report"),
        "candidate": ("Možno tá istá lézia", "Possibly the same lesion"),
    },
    "lesion_link_match_reason": {
        "printed_prior_equals_size": (
            "Predchádzajúca veľkosť sa rovná skoršej veľkosti",
            "Previous size equals the earlier size",
        ),
        "same_segment_label": ("Rovnaký segment", "Same segment label"),
        "overlapping_segment": ("Prekrývajúce sa segmenty", "Overlapping segments"),
        "adjacent_segment": ("Susedný segment", "Adjacent segment"),
    },
    "artifact_status": {
        "active": ("Aktívna", "Active"),
        "archived": ("Archivovaná", "Archived"),
    },
    "admin_event_kind": {
        "sick_leave": ("Práceneschopnosť (PN)", "Sick leave"),
        "benefit_decision": ("Rozhodnutie o dávke", "Benefit decision"),
        "disability_assessment": ("Posudok o invalidite", "Disability assessment"),
        "insurance": ("Poistenie", "Insurance"),
        "admin_other": ("Iná úradná vec", "Other administrative matter"),
    },
    "admin_event_action": {
        "started": ("Začiatok", "Started"),
        "extended": ("Predĺženie", "Extended"),
        "ended": ("Koniec", "Ended"),
        "decided": ("Rozhodnutie", "Decided"),
    },
    "admin_event_form": {
        "paper": ("Papierová", "Paper"),
        "electronic": ("Elektronická", "Electronic"),
    },
    "admin_event_status": {
        "active": ("Platné", "Active"),
        "retracted": ("Stiahnuté", "Withdrawn"),
    },
    "admin_suggestion_state": {
        "open": ("Čaká na potvrdenie", "Waiting for confirmation"),
        "accepted": ("Potvrdené", "Confirmed"),
        "dismissed": ("Zamietnuté", "Dismissed"),
    },
    "chat_statement_kind": {
        "lab_result": ("Laboratórny výsledok", "Lab result"),
        "vital_sign": ("Vitálna funkcia", "Vital sign"),
        "biomarker": ("Biomarker", "Biomarker"),
        "diagnosis": ("Diagnóza", "Diagnosis"),
        "medication": ("Liek", "Medication"),
        "allergy": ("Alergia", "Allergy"),
        "symptom": ("Príznak", "Symptom"),
        "procedure": ("Výkon", "Procedure"),
        "vaccination": ("Očkovanie", "Vaccination"),
        "visit": ("Návšteva", "Visit"),
    },
    "chat_statement_date_source": {
        "said": ("Povedaný dátum", "Date as said"),
        "assistant_resolved": ("Dátum dopočítal asistent", "Date resolved by the assistant"),
        "unknown": ("Dátum neznámy", "Date unknown"),
    },
    "chat_statement_status": {
        "active": ("Platné", "Active"),
        "retracted": ("Odvolané", "Retracted"),
        "superseded": ("Opakovanie platného", "Repeat of an active statement"),
    },
    "chat_statement_retract_reason": {
        "wrong": ("Nesprávne", "Wrong"),
        "duplicate": ("Duplicita", "Duplicate"),
        "not_mine": ("Nie je moje", "Not mine"),
        "outdated": ("Zastarané", "Outdated"),
    },
    "chat_confirmation_state": {
        "none": ("Nepotvrdené", "Not confirmed"),
        "confirmed": ("Potvrdené", "Confirmed"),
        "corrected": ("Opravené", "Corrected"),
        "dismissed": ("Zamietnuté", "Dismissed"),
    },
    "chat_confirmed_channel": {
        "dashboard": ("Dashboard", "Dashboard"),
        "assistant": ("Cez asistenta", "Via the assistant"),
    },
    "chat_document_relation": {
        "same_as_document": ("Rovnaké ako v dokumente", "Same as in a document"),
        "differs_from_document": ("Líši sa od dokumentu", "Differs from a document"),
    },
    "dtc_provider": {"dnaera": ("DNAera", "DNAera")},
    "dtc_status": {
        "variant_found": ("Variant nájdený", "Variant found"),
        "variant_not_found": ("Variant nenájdený", "Variant not found"),
        "other": ("Iný výsledok", "Other result"),
    },
    "dtc_category": {
        "health_risk": ("Zdravotné predispozície", "Health predispositions"),
        "carrier_status": ("Nosičstvo", "Carrier status"),
        "drug_response": ("Reakcia na lieky", "Drug response"),
        "traits": ("Vlastnosti", "Traits"),
        "wellness": ("Životný štýl", "Wellness"),
        "ancestry": ("Pôvod", "Ancestry"),
        "other": ("Iné", "Other"),
    },
    "dtc_history_change": {
        "new": ("Nový", "New"),
        "changed": ("Zmenený", "Changed"),
        "unchanged": ("Bez zmeny", "Unchanged"),
        "missing": ("Chýba v novom importe", "Missing in the new import"),
    },
    "care_item_status": {
        "active": ("Platné", "Active"),
        "archived": ("Archivované", "Archived"),
    },
    "care_actor": {
        "agent": ("Asistent", "Assistant"),
        "dashboard": ("Dashboard", "Dashboard"),
        "chat": ("Chat", "Chat"),
    },
    "care_area": {
        "agent_rules": ("Pravidlá pre asistenta", "Agent rules"),
        "doctor_questions": ("Otázky pre lekára", "Questions for the doctor"),
        "care_options": ("Možnosti liečby", "Care options"),
        "care_runs": ("Vyhľadávania možností", "Care option searches"),
        "care_signals": ("Signály", "Signals"),
        "care_sources": ("Sledované zdroje", "Watched sources"),
    },
    "care_signal_verdict": {
        "fits": ("Hodí sa", "Fits"),
        "does_not_fit": ("Nehodí sa", "Does not fit"),
        "archived": ("Archivované", "Archived"),
    },
    "care_option_kind": {
        "study": ("Klinická štúdia", "Clinical study"),
        "drug": ("Liek", "Drug"),
        "test": ("Vyšetrenie", "Test"),
    },
    "care_phase_class": {
        "phase3": ("Štúdia fázy 3", "Phase 3 study"),
        "standard": ("Štandardná liečba", "Standard of care"),
        "registered": ("Registrovaná liečba", "Registered treatment"),
        "early": ("Skorá fáza", "Early phase"),
        "other": ("Iné", "Other"),
    },
    "care_verdict": {
        "recommended": ("Odporúčané", "Recommended"),
        "watch": ("Sledovať", "Watch"),
        "unsuitable": ("Nevhodné", "Unsuitable"),
        "archived": ("Archivované", "Archived"),
    },
    "care_question_status": {
        "open": ("Otvorená", "Open"),
        "partly_answered": ("Čiastočne zodpovedaná", "Partly answered"),
        "answered": ("Zodpovedaná", "Answered"),
        "archived": ("Archivovaná", "Archived"),
    },
    "care_event_action": {
        "created": ("Vytvorené", "Created"),
        "updated": ("Upravené", "Updated"),
        "archived": ("Archivované", "Archived"),
    },
    "outreach_stage": {
        "candidate": ("Kandidát", "Candidate"),
        "proposed": ("Návrh na schválenie", "Proposed for approval"),
        "sent_waiting": ("Odoslané, čaká sa", "Sent, awaiting a reply"),
        "replied": ("Odpovedali", "Replied"),
        "waiting_trigger": ("Čaká na spúšťač", "Waiting for a trigger"),
        "closed": ("Uzavreté", "Closed"),
    },
    "outreach_waiting_on": {
        "caregiver": ("Opatrovateľ", "Caregiver"),
        "agent": ("Agent", "Agent"),
        "response": ("Odpoveď adresáta", "The addressee's reply"),
        "trigger": ("Spúšťač", "Trigger"),
        "nobody": ("Nikto", "Nobody"),
    },
    "outreach_lead_type": {
        "trial_site": ("Centrum klinickej štúdie", "Trial site"),
        "sponsor": ("Sponzor štúdie", "Trial sponsor"),
        "manufacturer": ("Výrobca", "Manufacturer"),
        "expert": ("Odborník", "Expert"),
        "home_centre": ("Domovské centrum", "Home centre"),
        "second_opinion": ("Druhý názor", "Second opinion"),
        "tumor_board": ("Onkologická komisia (tumor board)", "Tumour board"),
    },
    "outreach_channel": {
        "email": ("E-mail", "E-mail"),
        "phone": ("Telefón", "Phone"),
        "web_form": ("Webový formulár", "Web form"),
        "letter": ("List", "Letter"),
        "in_person": ("Osobne", "In person"),
        "video_call": ("Videohovor", "Video call"),
        "linkedin": ("LinkedIn", "LinkedIn"),
        "other": ("Iné", "Other"),
    },
    "outreach_contact_status": {
        "verified": ("Kontakt overený", "Contact verified"),
        "needs_verification": ("Kontakt treba overiť", "Contact needs verification"),
    },
    "outreach_trigger_type": {
        "study": ("Štúdia", "Study"),
        "signal": ("Signál", "Signal"),
        "state": ("Stav pacienta", "Patient state"),
    },
    "outreach_direction": {
        "sent": ("Odoslané", "Sent"),
        "received": ("Prijaté", "Received"),
        "internal": ("Interná poznámka", "Internal note"),
    },
    "outreach_actor": {
        "agent": ("Agent", "Agent"),
        "dashboard": ("Dashboard", "Dashboard"),
        "chat": ("Chat", "Chat"),
        "operator": ("Operátor", "Operator"),
    },
    "outreach_event_action": {
        "lead_created": ("Kontakt pridaný", "Lead created"),
        "lead_updated": ("Kontakt upravený", "Lead updated"),
        "stage_set": ("Zmenená fáza", "Stage changed"),
        "message_added": ("Pridaná správa", "Message added"),
    },
    "outreach_lang": {
        "sk": ("Slovenčina", "Slovak"),
        "cs": ("Čeština", "Czech"),
        "en": ("Angličtina", "English"),
        "de": ("Nemčina", "German"),
        "hu": ("Maďarčina", "Hungarian"),
        "pl": ("Poľština", "Polish"),
        "fr": ("Francúzština", "French"),
        "it": ("Taliančina", "Italian"),
        "es": ("Španielčina", "Spanish"),
    },
    "inbound_claimed_job_state": {
        "pending": ("Čaká na overenie", "Pending verification"),
        "processing": ("Overuje sa", "Verifying"),
        "deferred": ("Odložené (plné miesta)", "Deferred (slots full)"),
        "done": ("Overené", "Done"),
        "failed": ("Zlyhalo", "Failed"),
    },
    "consent_kind": {
        "wizard": ("Súhlas v sprievodcovi", "Consent in the wizard"),
        "by_sending": ("Súhlas poslaním dokumentov", "Consent by sending documents"),
    },
    "trial_source": {
        "welcome_email": ("E-mail na welcome@", "E-mail to welcome@"),
    },
    "inbound_quarantine_state": {
        "pending": ("Čaká na schválenie", "Waiting for approval"),
        "approved": ("Schválené", "Approved"),
        "rejected": ("Odmietnuté", "Rejected"),
        "expired": ("Vypršalo", "Expired"),
        "purged": ("Súbory vymazané po koši", "Files deleted after the trash"),
    },
    "inbound_quarantine_action": {
        "approve": ("Schváliť", "Approve"),
        "reject": ("Odmietnuť", "Reject"),
    },
    "chat_channel": {
        "dashboard": ("Dashboard", "Dashboard"),
        "signal": ("Signal", "Signal"),
        "whatsapp": ("WhatsApp", "WhatsApp"),
    },
    "chat_role": {
        "user": ("Otázka používateľa", "User question"),
        "assistant": ("Odpoveď asistenta", "Assistant answer"),
    },
    "device_source": {
        "apple_health": ("Apple Health", "Apple Health"),
    },
    "device_import_code": {
        "ok": ("Hotovo", "Done"),
        "restart": ("Prerušené reštartom servera", "Cut by a server restart"),
        "cancelled": ("Zrušené", "Cancelled"),
        "internal": ("Chyba servera", "Server error"),
        "not_zip_or_xml": ("Nie je ZIP ani XML", "Not a ZIP or XML file"),
        "zip_unreadable": ("ZIP sa nedá prečítať", "Unreadable ZIP"),
        "zip_too_many_members": ("ZIP má priveľa súborov", "Too many files in the ZIP"),
        "export_xml_not_found": ("V ZIP chýba export.xml", "No export.xml in the ZIP"),
        "zip_encrypted": ("ZIP je zašifrovaný", "Encrypted ZIP"),
        "zip_ratio": ("Podozrivo vysoká kompresia", "Suspicious compression ratio"),
        "xml_too_large": ("export.xml je príliš veľký", "export.xml too large"),
        "xml_token_too_large": ("Príliš dlhý prvok v XML", "An XML element is too long"),
        "xml_malformed": ("Poškodené XML", "Malformed XML"),
        "not_an_apple_health_export": (
            "Nie je export z Apple Zdravia",
            "Not an Apple Health export",
        ),
        "entity_declaration": ("XML s deklaráciou entít", "XML with entity declarations"),
    },
    "device_import_state": {
        "running": ("Spracúva sa", "Running"),
        "done": ("Hotovo", "Done"),
        "failed": ("Nepodarilo sa", "Failed"),
        "interrupted": ("Prerušené reštartom", "Interrupted by a restart"),
    },
    "builder_key_kind": {
        "live": ("Ostrý kľúč", "Live key"),
        "test": ("Testovací kľúč", "Test key"),
    },
    "builder_key_scope": {
        "read": ("Len na čítanie", "Read only"),
    },
    "withings_status": {
        "connected": ("Pripojené", "Connected"),
        "needs_reauth": ("Treba znova pripojiť", "Needs reconnecting"),
        "disconnected": ("Odpojené", "Disconnected"),
    },
    "withings_pull_result": {
        "ok": ("V poriadku", "OK"),
        "rate_limited": ("Withings žiada počkať", "Withings asked to wait"),
        "needs_reauth": ("Treba znova pripojiť", "Needs reconnecting"),
        "network": ("Sieť nedostupná", "Network unavailable"),
        "api_error": ("Chyba Withings", "Withings error"),
        "malformed": ("Neočakávaná odpoveď", "Unexpected answer"),
        "token_unreadable": ("Prístup sa nedá prečítať", "Access cannot be read"),
        "patient_inactive": ("Pacient nie je aktívny", "Patient not active"),
        "internal": ("Chyba servera", "Server error"),
    },
    "calendar_sync_result": {
        "ok": ("V poriadku", "OK"),
        "not_found": ("Kalendár sa nenašiel", "Calendar not found"),
        "forbidden": ("Prístup zamietnutý", "Access refused"),
        "failed": ("Zlyhalo", "Failed"),
    },
    "lang_source": {
        "domain": ("Podľa stránky, z ktorej prišiel", "From the site the person came from"),
        "accept_language": ("Podľa jazyka prehliadača", "From the browser language"),
        "explicit": ("Zvolený používateľom", "Chosen by the person"),
    },
    "lifecycle_mail_kind": {
        "welcome": ("Uvítací e-mail", "Welcome e-mail"),
        "first_ready": ("Prvé dokumenty pripravené", "First documents ready"),
        "digest": ("Prehľad spracovania", "Processing digest"),
        "attention": ("Dokumenty vyžadujú pozornosť", "Documents need attention"),
        "reauth": ("Znova pripojiť Google Drive", "Reconnect Google Drive"),
        "nudge_drive": ("Pripomienka: pripojiť Drive", "Reminder: connect Drive"),
        "nudge_documents": ("Pripomienka: prvé dokumenty", "Reminder: first documents"),
        "nudge_ask": ("Pripomienka: spýtať sa", "Reminder: ask a question"),
        "tip_chat": ("Tip: chat v Zdravomate", "Tip: chat in Oncofiles"),
        "tip_brief": ("Tip: pred návštevou lekára", "Tip: before a doctor's visit"),
        "tip_email": ("Tip: správy e-mailom", "Tip: documents by e-mail"),
        "tip_verified": ("Tip: čo znamená neoverené", "Tip: what unverified means"),
        "tip_data": ("Tip: vaše údaje sú vaše", "Tip: your data is yours"),
    },
    "patient_member_role": {
        "viewer": ("Len na čítanie", "Read-only"),
        "caregiver": ("Opatrovateľ (plný prístup)", "Caregiver (full access)"),
    },
    "patient_member_status": {
        "pending": ("Pozvánka odoslaná", "Invitation sent"),
        "accepted": ("Prijatá", "Accepted"),
        "declined": ("Odmietnutá", "Declined"),
        "revoked": ("Zrušená", "Revoked"),
    },
    "patient_member_mail_kind": {
        "invite": ("Pozvánka", "Invitation"),
        "resend": ("Opätovné odoslanie", "Resend"),
        "retry": ("Odložené odoslanie", "Deferred send"),
    },
    # exercise programs (#1353)
    "body_region": {
        "core": ("Stred tela (core)", "Core"),
        "scapula_shoulder_girdle": ("Lopatky a ramenný pletenec", "Shoulder blades and girdle"),
        "cervical_spine": ("Krčná chrbtica", "Cervical spine (neck)"),
        "thoracic_spine": ("Hrudná chrbtica", "Thoracic spine"),
        "lumbar_spine": ("Driekova chrbtica", "Lumbar spine (lower back)"),
        "pelvis": ("Panva", "Pelvis"),
        "hip": ("Bedro", "Hip"),
        "knee": ("Koleno", "Knee"),
        "ankle_foot": ("Členok a chodidlo", "Ankle and foot"),
        "shoulder": ("Rameno", "Shoulder"),
        "elbow_wrist_hand": ("Lakeť, zápästie a ruka", "Elbow, wrist and hand"),
        "whole_body": ("Celé telo", "Whole body"),
    },
    "chat_unit_source": {
        "said": ("Jednotku povedal človek", "Unit said by the person"),
        "inferred": ("Jednotku určil lokálny model", "Unit inferred by the local model"),
    },
    "composite_source": {
        "llm": ("Navrhol lokálny model", "Proposed by the local model"),
        "user": ("Zadal človek", "Entered by a person"),
    },
    "exercise_side": {
        "left": ("Ľavá strana", "Left side"),
        "right": ("Pravá strana", "Right side"),
        "both": ("Obe strany", "Both sides"),
        "alternating": ("Striedavo obe strany", "Alternating sides"),
    },
    "exercise_source_role": {
        "transcript": ("Prepis návštevy", "Visit transcript"),
        "video": ("Video ukážka", "Demonstration video"),
    },
}


# ── registry ─────────────────────────────────────────────────────────────


def _codes_of(raw: Any) -> list[str]:
    if isinstance(raw, set | frozenset):
        return sorted(raw)
    return list(dict.fromkeys(raw))


def _labels_for(name: str, spec: _Spec) -> dict[str, tuple[str, str]]:
    return spec.labels() if spec.labels else _LABELS.get(name, {})


@functools.cache
def registry() -> dict[str, Domain]:
    """Every domain, loaded from its source on first call."""
    out: dict[str, Domain] = {}
    for name, spec in _SPECS.items():
        labels = _labels_for(name, spec)
        deprecated = spec.deprecated() if callable(spec.deprecated) else spec.deprecated
        out[name] = Domain(
            name=name,
            codes=tuple(Code(code, *labels.get(code, ("", ""))) for code in _codes_of(spec.load())),
            source=spec.source,
            standard=spec.standard,
            deprecated=frozenset(deprecated),
        )
    return out


def domain(name: str) -> Domain:
    return registry()[name]


def domain_for(table: str, column: str) -> Domain | None:
    name = COLUMN_DOMAINS.get((table, column))
    return registry()[name] if name else None


def codes(name: str) -> frozenset[str]:
    return domain(name).code_set


def label(name: str, code: str, lang: str = "sk") -> str | None:
    return domain(name).label(code, lang)


def rows() -> Iterator[tuple[str, str, str, str]]:
    """(domain, code, label_sk, label_en): the content of the future ``ref_codes`` view."""
    for d in registry().values():
        for c in d.codes:
            yield d.name, c.code, c.label_sk, c.label_en


def label_gaps() -> dict[str, dict[str, set[str]]]:
    """Per domain: codes without a label (``missing``) and labels of no code (``unused``)."""
    gaps: dict[str, dict[str, set[str]]] = {}
    for name, spec in _SPECS.items():
        labels = _labels_for(name, spec)
        have = {c for c, (sk, en) in labels.items() if sk and en}
        codes_ = set(domain(name).code_set)
        missing, unused = codes_ - have, set(labels) - codes_
        if spec.labels is _entity_labels:
            unused = set()  # one shared label table serves several domains
        if missing or unused:
            gaps[name] = {"missing": missing, "unused": unused}
    return gaps

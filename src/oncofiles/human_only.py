"""What an AI agent may never complete: ``HUMAN_ONLY`` (#1392, epic #1386).

Some actions change who can reach a patient's records, or remove them. An
agent (Claude, ChatGPT, a script with an app key) may never complete
them over MCP. A person does them in the dashboard, or the maintainer does
them on the person's request. This module is the ONE list; the builder docs
(``builders_docs``) and the generated tool reference (``mcp_reference``)
render it, and ``tests/test_1392_human_only.py`` enforces it:

* every ``routes`` entry is a dashboard route that exists with that method;
* every ``operator_tools`` entry is an operator tool (``/ops/mcp`` only),
  never a user tool;
* no user tool (``tool_surface.USER_TOOLS``) reaches a ``completers``
  function (AST walk from each user tool's function across the package);
* ``confirm_assistant_record``: ``verify_fact`` / ``correct_fact`` refuse a
  fact an assistant entered (``fact_labels.is_assistant``) with
  ``human_approval_required``; it stays "entered by the assistant, not
  verified". A health fact an assistant saved from a conversation is
  confirmed, corrected or dismissed on the dashboard card by a listed
  caregiver of the record (``POST /api/health-facts/confirm``, #1562), each
  decision after a fresh Google sign-in in that browser bound to that one
  decision by a server nonce. That proves a fresh sign-in of the account; it
  does not prove a person is at the keyboard against software that controls
  the whole browser.

``completers`` name the functions that complete an action: ``module.func``
(an oncofiles module function) or ``.method`` (a ``Database`` method, matched
by attribute name). ``live=False`` marks an action that does not exist yet
(kept so the rule is already on record); it is not rendered on public pages.
"""

from __future__ import annotations

from dataclasses import dataclass

DASHBOARD = "dashboard"  # a person, signed in, in the dashboard
ON_REQUEST = "on_request"  # the maintainer, on the person's request
NOT_AVAILABLE = "not_available"  # nobody can complete it today


@dataclass(frozen=True)
class HumanOnlyAction:
    code: str
    en: str
    sk: str
    where: str  # DASHBOARD | ON_REQUEST | NOT_AVAILABLE
    routes: tuple[str, ...] = ()  # "METHOD /path" of the dashboard routes that do it
    operator_tools: tuple[str, ...] = ()  # /ops/mcp tools that do it (never user tools)
    completers: tuple[str, ...] = ()  # functions that complete it (lock test)
    live: bool = True


HUMAN_ONLY: tuple[HumanOnlyAction, ...] = (
    HumanOnlyAction(
        "create_access_token",
        "Create an app key for a client without sign-in",
        "Vytvoriť kľúč aplikácie pre klienta bez prihlásenia",
        DASHBOARD,
        routes=("POST /api/builder-keys/create",),
        completers=("oncofiles.builder_keys.create", ".insert_builder_key"),
    ),
    HumanOnlyAction(
        "revoke_access_token",
        "Revoke an app key",
        "Zrušiť kľúč aplikácie",
        DASHBOARD,
        routes=("POST /api/builder-keys/revoke",),
        operator_tools=("revoke_patient_tokens",),
        completers=("oncofiles.builder_keys.revoke", ".revoke_patient_tokens"),
    ),
    HumanOnlyAction(
        "device_import_key",
        "Create or revoke a device import key",
        "Vytvoriť alebo zrušiť kľúč na import zo zariadenia",
        DASHBOARD,
        routes=("POST /api/apple-health/token", "POST /api/apple-health/disconnect"),
        completers=(
            "oncofiles.apple_health.create_token",
            "oncofiles.apple_health.disconnect",
        ),
    ),
    HumanOnlyAction(
        "invitation",
        "Invite someone, change or end their access, or accept an invitation",
        "Pozvať niekoho, zmeniť alebo ukončiť jeho prístup, prijať pozvánku",
        DASHBOARD,
        routes=(
            "POST /api/members/invite",
            "POST /api/members/resend",
            "POST /api/members/revoke",
            "POST /api/members/ai-connector",
            "POST /api/members/renew",
            "POST /api/invitations/accept",
            "POST /api/invitations/decline",
        ),
        completers=(
            "oncofiles.sharing.invite",
            "oncofiles.sharing.resend",
            "oncofiles.sharing.revoke",
            "oncofiles.sharing.set_ai_connector",
            "oncofiles.sharing.renew_access",
            "oncofiles.sharing.decide",
        ),
        live=False,  # off in production until the feature switch is set
    ),
    HumanOnlyAction(
        "public_link",
        "Create, renew or revoke a read-only link",
        "Vytvoriť, predĺžiť alebo zrušiť odkaz len na čítanie",
        DASHBOARD,
        routes=(
            "POST /api/public-links/create",
            "POST /api/public-links/renew",
            "POST /api/public-links/revoke",
        ),
        completers=(
            "oncofiles.public_links.create",
            "oncofiles.public_links.renew",
            "oncofiles.public_links.revoke",
        ),
        live=False,  # off in production until the feature switch is set
    ),
    HumanOnlyAction(
        "drive_connect",
        "Connect a Google Drive folder",
        "Pripojiť priečinok na Google Drive",
        DASHBOARD,
        routes=("POST /api/gdrive-set-folder",),
        operator_tools=("gdrive_set_folder", "setup_gdrive"),
        completers=("oncofiles.drive_folder_link.connect_folder", ".update_oauth_folder"),
    ),
    HumanOnlyAction(
        "drive_disconnect",
        "Disconnect Google Drive",
        "Odpojiť Google Drive",
        DASHBOARD,
        routes=("POST /api/drive-disconnect",),
        completers=("oncofiles.data_rights.disconnect_drive", ".delete_oauth_tokens"),
    ),
    HumanOnlyAction(
        "erasure",
        "Erase a patient's data",
        "Vymazať údaje pacienta",
        ON_REQUEST,
        operator_tools=("erase_patient", "erase_account_traces"),
        completers=(
            "oncofiles.patient_erasure.erase_patient",
            "oncofiles.account_erasure.erase_account",
        ),
    ),
    HumanOnlyAction(
        "confirm_assistant_record",
        "Confirm or correct a record an assistant entered",
        "Potvrdiť alebo opraviť záznam, ktorý zadal asistent",
        DASHBOARD,
        routes=("POST /api/health-facts/confirm",),
        completers=("oncofiles.chat_store.set_confirmation",),
        live=False,  # off in production until the health facts switch is set
    ),
    HumanOnlyAction(
        "confirm_assistant_rule",
        "Confirm a rule an assistant wrote for itself",
        "Potvrdiť pravidlo, ktoré si zapísal asistent",
        DASHBOARD,
        routes=("POST /api/agent-rules/decide",),
        completers=(".care_confirm_rule",),
    ),
    HumanOnlyAction(
        "cell_change",
        "Move a patient between the demo and the real service",
        "Presunúť pacienta medzi ukážkou a skutočnou službou",
        NOT_AVAILABLE,
        live=False,
    ),
)

HUMAN_ONLY_BY_CODE = {a.code: a for a in HUMAN_ONLY}

# How a person completes an action, per language (rendered next to each action).
WHERE_TEXT = {
    DASHBOARD: {
        "en": "a person, signed in, in the dashboard",
        "sk": "človek, prihlásený, v prehľade",
    },
    ON_REQUEST: {
        "en": "the maintainer, on the person's request",
        "sk": "správca služby, na žiadosť človeka",
    },
    NOT_AVAILABLE: {
        "en": "nobody yet: the record stays marked as entered by the assistant, not verified",
        "sk": "zatiaľ nikto: záznam zostáva označený ako zadaný asistentom, neoverený",
    },
}

# The answer of verify_fact / correct_fact for a fact an assistant entered.
HUMAN_APPROVAL_REQUIRED = "human_approval_required"


def live_actions() -> tuple[HumanOnlyAction, ...]:
    return tuple(a for a in HUMAN_ONLY if a.live)

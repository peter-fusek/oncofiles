"""How a fact was obtained, as shown to readers (#726 infra review of #729).

Rows written by the LLM extractor of the non-lab kinds (``extracted_by``
starting with ``llm-clinical``) keep ``verification = machine`` in the DB,
but every read output that shows them says so: ``method = "llm-clinical"``
and a ``verification_label`` that differs from rule-parsed / re-read machine
facts. The verifier only checks that the text is printed on the page; the
interpretation (which line is the diagnosis, a current vs a historical
regimen) is the model's and is not verified.

Until cross-document dedupe exists (#730), identical LLM rows from several
documents are grouped at read time into one item with ``sources``.

Lab facts written by the LLM lab writer (#714, ``extracted_by`` starting with
``llm-lab``) are labelled the same way, with ``method = "llm-lab"``: the
verifier checked that label, value, unit and date are printed in the evidence
line on the page; the model chose which line belongs to which test.

Visits imported from the caregiver's chosen Google calendars (#1317,
``extracted_by = "calendar"``) have ``method = "calendar"`` and, while
unverified, their own label: typed by a person into a calendar, never read from
a document.

Facts an AI assistant entered through ``add_clinical_record`` (#1387,
``extracted_by = assistant:<client kind>``) have ``method = "assistant"`` and,
unless a person verified or corrected them, their own label: entered by the
assistant, never checked against a document (never "machine-verified").

Who reviewed a ``verified`` / ``corrected`` fact (#1388): the label names the
channel when the row says it (``review_channel`` of its ``updated_by``). A
review made through an MCP tool (Claude.ai, ChatGPT, Claude Code, …) is made
by an AI assistant acting for the signed-in person, so it is labelled "via an
AI assistant", never "by a person"; only a person's own dashboard action
(``dashboard:<hash>``) is "by a person". Without a known channel (a reader
that does not select ``updated_by``) the label is neutral ("confirmed in a
review"). The DB ``verification`` values are unchanged.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Callable, Hashable

from oncofiles.database._facts import (
    ASSISTANT_FAMILY,
    DEVICE_FAMILY,
    LLM_CLINICAL_FAMILY,
    LLM_FAMILIES,
    LLM_LAB_FAMILY,
)

LLM_METHOD = LLM_CLINICAL_FAMILY
LLM_LAB_METHOD = LLM_LAB_FAMILY
# measured by a device (#1304, ``device_store``): ``extracted_by = device:<source>``
DEVICE_METHOD = "device"
CALENDAR_METHOD = "calendar"  # == database._calendar_sources.CALENDAR_EXTRACTED_BY
ASSISTANT_METHOD = "assistant"  # ``add_clinical_record`` (#1387)
DEDUPE_ISSUE = "#730"
LLM_NOTE = (
    "Rows with method 'llm-clinical' were read by the local model: the verifier only "
    "checked that the text is printed on the page. The interpretation (which line is the "
    "diagnosis, a current vs a historical regimen) is the model's and is not verified. "
    "Identical rows from several documents are one item with 'sources'. Rows with method "
    "'llm-lab' are lab values read by the local model where no rule parser knows the "
    "layout: label, value, unit and date were checked against the printed line."
)

# #1645 U-021: Slovak says "potvrdené", never the noun "kontrola" (a check-up
# visit): a reading must never look confirmed by a doctor at a visit.
_LABELS = {
    "llm": {"en": "text verified on page, read by the model",
            "sk": "prečítané modelom, text overený"},
    "machine": {"en": "machine-verified", "sk": "overené strojom"},
    "unverified": {"en": "unverified", "sk": "neoverené"},
    "llm_unverified": {"en": "read by the model, text not verified",
                       "sk": "prečítané modelom, text neoverený"},
    "calendar_unverified": {"en": "from your calendar, not verified",
                            "sk": "z vášho kalendára, neoverené"},
    "assistant_unverified": {"en": "entered by the assistant, not verified",
                             "sk": "zadané asistentom, neoverené"},
    "verified": {"en": "confirmed in a review", "sk": "potvrdené podľa zdroja"},
    "corrected": {"en": "corrected in a review", "sk": "opravené podľa zdroja"},
    "verified_person": {"en": "verified by a person", "sk": "potvrdené ručne"},
    "corrected_person": {"en": "corrected by a person", "sk": "opravené ručne"},
    "verified_assistant": {"en": "confirmed via an AI assistant",
                           "sk": "potvrdené cez AI asistenta"},
    "corrected_assistant": {"en": "corrected via an AI assistant",
                            "sk": "opravené cez AI asistenta"},
    "device": {"en": "measured by a device", "sk": "namerané zariadením"},
}  # fmt: skip
# device values count like machine-verified ones (#1304): read from the device
# itself, never from uncertain text, so statistics include them
_RANK = {"verified": 0, "corrected": 0, "machine": 1, "device": 1, "unverified": 2}


def is_llm(extracted_by: str | None) -> bool:
    """Written by an LLM writer family (``llm-clinical``, ``llm-lab``)."""
    return str(extracted_by or "").startswith(LLM_FAMILIES)


def is_device(extracted_by: str | None) -> bool:
    """Measured by a device (#1304): ``extracted_by = device:<source>``."""
    return str(extracted_by or "").startswith(DEVICE_FAMILY)


def is_assistant(extracted_by: str | None) -> bool:
    """Entered by an AI assistant through a user tool (#1387)."""
    return str(extracted_by or "").startswith(ASSISTANT_FAMILY)


def device_source(extracted_by: str | None) -> str | None:
    """The connector a device fact came from (``device:<source>`` → ``<source>``)."""
    return str(extracted_by)[len(DEVICE_FAMILY) :] or None if is_device(extracted_by) else None


def method_of(extracted_by: str | None) -> str | None:
    """``llm-clinical`` | ``llm-lab`` | ``device`` | ``rule`` (rule parsers,
    re-reads) | ``calendar`` (a chosen Google calendar, #1317) | ``assistant``
    (``add_clinical_record``, #1387) | None (manual / legacy)."""
    eb = str(extracted_by or "")
    if eb.startswith(DEVICE_FAMILY):
        return DEVICE_METHOD
    if eb.startswith(ASSISTANT_FAMILY):
        return ASSISTANT_METHOD
    if eb.startswith(LLM_LAB_FAMILY):
        return LLM_LAB_METHOD
    if eb.startswith(LLM_CLINICAL_FAMILY):
        return LLM_METHOD
    if eb == CALENDAR_METHOD:
        return CALENDAR_METHOD
    return "rule" if eb.startswith("rule") else None


# Review channels (#1388): who stood behind a verify / correct.
CHANNEL_ASSISTANT = "assistant"  # an AI assistant through an MCP tool, for the person
CHANNEL_PERSON = "person"  # the person's own dashboard action
REVIEW_CHANNELS = (CHANNEL_ASSISTANT, CHANNEL_PERSON)
# agent_user prefixes of the MCP review tools: ``assistant:`` since #1388; the
# older ``user:`` / ``mcp-bearer:`` / ``local`` values were written by the same
# MCP tools (the only review path then), so they are assistant reviews too
_ASSISTANT_PREFIXES = ("assistant:", "user:", "mcp-bearer:")
# journal entries' ``by`` (fact_review_journal.by_of): ``dash-…`` = dashboard
JOURNAL_PERSON_PREFIX = "dash-"


# every prefix ``review_channel`` gives a meaning; a caller-supplied actor
# string must never start with one (security review of #1388)
RESERVED_ACTOR_PREFIXES = ("dashboard:", "journal:", *_ASSISTANT_PREFIXES)


def untrusted_actor(value: str | None) -> str | None:
    """A free actor string a tool caller supplied (``created_by`` /
    ``changed_by``), made unable to claim a review channel: a value that
    starts with a reserved prefix, or is ``local``, is stored as
    ``caller:<value>``, which ``review_channel`` reads as unknown."""
    if value is None:
        return None
    text = str(value).strip()
    if text == "local" or text.startswith(RESERVED_ACTOR_PREFIXES):
        return f"caller:{text}"
    return text


def review_channel(reviewed_by: str | None) -> str | None:
    """``assistant`` | ``person`` | None (unknown) for a fact row's
    ``updated_by`` (the agent of its last review). A row restored from the
    Drive journal (``journal:<by>``) keeps the channel of the entry: ``dash-…``
    is a person, every other journal ``by`` (``asst-…`` and the older hash or
    credential values, all written by the MCP tools) an assistant."""
    agent = str(reviewed_by or "").strip()
    if not agent:
        return None
    if agent.startswith("dashboard:"):
        return CHANNEL_PERSON
    if agent.startswith("journal:"):
        by = agent[len("journal:") :]
        if not by:
            return None
        return CHANNEL_PERSON if by.startswith(JOURNAL_PERSON_PREFIX) else CHANNEL_ASSISTANT
    if agent.startswith(_ASSISTANT_PREFIXES) or agent == "local":
        return CHANNEL_ASSISTANT
    return None


def verification_label(
    verification: str | None, extracted_by: str | None, reviewed_by: str | None = None
) -> dict | None:
    """``{"en": …, "sk": …}`` for a verification state; LLM rows get their own.

    ``reviewed_by`` (the row's ``updated_by``) names the channel of a
    ``verified`` / ``corrected`` state (#1388, :func:`review_channel`); None
    gives the neutral label, never "by a person"."""
    if not verification:
        return None
    if verification in ("verified", "corrected"):
        channel = review_channel(reviewed_by)
        key = f"{verification}_{channel}" if channel else verification
        return dict(_LABELS[key])
    llm = is_llm(extracted_by)
    if is_assistant(extracted_by) and verification in ("machine", "unverified"):
        # never checked against a document: not even a stray 'machine' says so
        return dict(_LABELS["assistant_unverified"])
    if verification == "machine":
        return dict(_LABELS["llm" if llm else "machine"])
    if verification == "unverified":
        if str(extracted_by or "") == CALENDAR_METHOD:
            return dict(_LABELS["calendar_unverified"])
        return dict(_LABELS["llm_unverified" if llm else "unverified"])
    return dict(_LABELS[verification]) if verification in _LABELS else None


FLAG_PRINTED = "printed"
FLAG_GENERIC = "generic"


def flag_source(flag: str | None, metadata: dict | str | None) -> str | None:
    """Where a served ``flag`` comes from (#929): ``printed`` | ``generic`` | None.

    ``generic``: computed in code from a generic reference range
    (``facts_rules.GENERIC_REF`` / ``GENERIC_REF_BY_SEX``) for a value printed
    without one, stored as ``metadata.flag_source = "generic"``. Every other
    flag is the lab's own (a printed range, a printed arrow or mark, the stored
    ``arrow`` source included) → ``printed``. No flag → None. ``metadata`` is
    the fact's metadata dict or its ``metadata_json`` text."""
    if not flag:
        return None
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata or "{}")
        except ValueError:
            metadata = {}
    if isinstance(metadata, dict) and metadata.get("flag_source") == FLAG_GENERIC:
        return FLAG_GENERIC
    return FLAG_PRINTED


def label_row(row: dict, *, verification_key: str = "verification") -> dict:
    """Add ``method`` and ``verification_label`` (from ``extracted_by``)."""
    eb = row.get("extracted_by")
    row["method"] = method_of(eb)
    row["verification_label"] = verification_label(
        row.get(verification_key), eb, row.get("updated_by")
    )
    return row


def device_marks(extracted_by: str | None, metadata: dict | str | None) -> dict:
    """``device_source`` (the connector) and ``device`` of a device-measured
    fact (#1304), else ``{}``. Not ``source``: ``fact_series`` points already
    carry a ``source`` key (the document) whose value must not change.

    ``device`` is the shared ``devices`` row as the writer recorded it in the
    fact's metadata (``kind``, ``name``, ``model``): a device model, never a
    serial number."""
    if not is_device(extracted_by):
        return {}
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata or "{}")
        except ValueError:
            metadata = {}
    dev = metadata.get("device") if isinstance(metadata, dict) else None
    out: dict = {"device_source": device_source(extracted_by)}
    if isinstance(dev, dict):
        out["device"] = {k: dev[k] for k in ("kind", "name", "model") if dev.get(k)}
    return out


def norm(value) -> str:
    return re.sub(r"\s+", " ", str(value if value is not None else "")).strip().lower()


def condition_norm(value) -> str:
    """The grouping key of a diagnosis text (#1256 N2), stronger than ``norm``
    for trivial differences between two prints of one text: NFC, casefold,
    every punctuation character a space, whitespace collapsed, then a token
    repeated IMMEDIATELY collapsed to one ("susp., susp. X" = "susp. X").
    Deliberately no fuzzy or edit-distance matching: texts that differ by one
    letter stay two items, so a misreading stays visible. A display rule only:
    nothing is merged or deleted in the DB."""
    text = unicodedata.normalize("NFC", str(value if value is not None else "")).casefold()
    text = "".join(" " if unicodedata.category(ch).startswith("P") else ch for ch in text)
    tokens: list[str] = []
    for token in text.split():
        if not tokens or tokens[-1] != token:
            tokens.append(token)
    return " ".join(tokens)


def group_llm(
    rows: list[dict],
    key: Callable[[dict], Hashable],
    *,
    document_key: str = "source_document_id",
    page_key: str = "page_number",
    id_key: str = "id",
) -> list[dict]:
    """Group identical LLM rows across documents (same ``key``) into one item
    with ``sources: [{document_id, page, id, verification}]``; the item keeps
    the strongest verification of its sources. Other rows are not grouped.
    Every row gets ``method`` and ``verification_label``. Order: the first
    occurrence of each group."""
    out: list[dict] = []
    groups: dict[Hashable, dict] = {}
    for row in rows:
        if not is_llm(row.get("extracted_by")):
            out.append(label_row(row))
            continue
        source = {
            "document_id": row.get(document_key), "page": row.get(page_key),
            "id": row.get(id_key), "verification": row.get("verification"),
        }  # fmt: skip
        k = key(row)
        item = groups.get(k)
        if item is None:
            item = groups[k] = {**row, "sources": [source]}
            out.append(item)
            continue
        item["sources"].append(source)
        if _RANK.get(row.get("verification"), 3) < _RANK.get(item.get("verification"), 3):
            item["verification"] = row.get("verification")
            if "updated_by" in row or "updated_by" in item:  # the channel of that review
                item["updated_by"] = row.get("updated_by")
    for item in groups.values():
        item["per_document"] = False
        label_row(item)
    return out

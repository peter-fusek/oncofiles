"""Deterministic tidy of health facts an assistant reports from a chat (#1559 Tier 0).

Epic #1552: when the person asks, their AI assistant sends the facts they
said ("my glucose was 6,2 yesterday"). Before anything is kept, this module
tidies each item at once, with **no model call, no I/O and no DB write**:

* **Name.** The vocabulary (``facts_rules.Vocabulary``) first: the lab side
  for ``lab_result`` / ``vital_sign``, the biomarker side for ``biomarker``.
  For the lab side also the code's own sk / en name and its SAID aliases
  (``fact_codes.said_aliases_json``: words people say, e.g. "pulz"; never a
  printed-label alias, so no document parser reads them), when that key
  names one code only (``TidyContext.said``, #1560).
  A one-typo fuzzy hit is returned only as ``code_status: proposed`` and the
  item carries the flag ``label_fuzzy`` (never a silent match). The other
  kinds (medication, diagnosis, …) keep their name as said, uncoded.
* **Value.** ``value_as_said`` is always a string: decimal comma, a leading
  comparator (``<``, ``≥``, ``pod``, ``less than`` …), one number only
  (two numbers = ``several_values``; a number said in words, "6 a pol", is
  never parsed: ``value_not_in_quote``). The unit converts to the code's
  canonical unit through the vocabulary's ``unit_conversions``; an unknown or
  missing unit = ``unit_missing``. The canonical value must be inside
  ``facts_rules.plausible_range``, else ``implausible_value``.
* **Date.** ``when_as_said`` through ``chat.dates.parse`` (one day), or a
  month on its own ("v marci", "03/2027", month precision kept), in the
  patient zone (``chat.clock``). ``when_iso`` from the assistant is taken only
  when the words give no date (``date_source: assistant_resolved``) and never
  against them. More than one day ahead, before 1900, or the record's known
  birth date = ``date_ambiguous``. No date said = ``date_source: unknown``.
* **Consistency.** The name (or one of the code's aliases), the value (its
  digits, or the ``value_as_said`` words as whole words) and the unit must
  appear in ``said_span``: "the value must appear in the words the assistant
  reports the person said". This proves self-consistency only, never that the
  person said it. There is no parser for number words.
  **A value said without its noun (#1560):** "dnes som vážil 97 kg" holds no
  word of the weight's name. For a lab / vital item whose name matched a code
  EXACTLY, the name need not be in the quote when the value AND its unit are
  (the unit said, never an inferred one) and the quote names no OTHER code
  (``_names_other_code``: vocabulary data, no word list); flag
  ``name_not_in_quote``. The name is the assistant's own label either way.
* **Refusals.** A birth number (with or without its slash), a date written
  after a birth word, an insurance number, an rsID, or a credential-shaped
  string anywhere in the item: the item is refused and nothing of it is kept.
  The shapes are the shared ones (``outreach`` birth patterns,
  ``llm_input.has_rsid``, ``app_log.contains_credential``).

``needs_info`` codes (registered in ``mcp_errors.REASONS``): ``unit_missing``,
``date_ambiguous``, ``name_unrecognised``, ``value_not_in_quote``,
``implausible_value``, ``several_values``, ``not_personal``.

``sanitize_text`` removes control, zero-width and bidi characters (used on
every input field before matching and storage); ``sanitize_output`` also
neutralises markdown links and images and HTML tags, for the later output
envelope. Tier 1 (local-model code proposals) is a separate, flagged step.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import date, timedelta
from typing import Any

from oncofiles.app_log import contains_credential
from oncofiles.chat import clock
from oncofiles.chat import dates as chat_dates
from oncofiles.chat.grounding import fold
from oncofiles.curated.facts_rules import Vocabulary, _unit_key, norm_label, plausible_range
from oncofiles.curated.llm_input import has_rsid
from oncofiles.outreach import _BIRTH_DATE_TEXT_RE as BIRTH_DATE_TEXT_RE
from oncofiles.outreach import _BIRTH_NUMBER_RE as BIRTH_NUMBER_RE

# ── vocabulary of the module ────────────────────────────────────────────────

# the store's kinds (chat_store.TidyItem, #1558): there is no "note" kind
KINDS: tuple[str, ...] = (
    "lab_result",
    "vital_sign",
    "biomarker",
    "diagnosis",
    "medication",
    "allergy",
    "symptom",
    "procedure",
    "vaccination",
    "visit",
)
LAB_SIDE_KINDS = frozenset({"lab_result", "vital_sign"})
CODED_KINDS = LAB_SIDE_KINDS | {"biomarker"}
VALUE_REQUIRED_KINDS = LAB_SIDE_KINDS

NEEDS_INFO_CODES: tuple[str, ...] = (
    "unit_missing",
    "date_ambiguous",
    "name_unrecognised",
    "value_not_in_quote",
    "implausible_value",
    "several_values",
    "not_personal",
)
# refusals: nothing of the item is kept (codes in mcp_errors.REASONS)
REFUSAL_CODES: tuple[str, ...] = (
    "birth_number",
    "birth_date_text",
    "insurance_number",
    "raw_genotype_excluded",
    "credential_in_text",
)
# structure errors of one item (existing mcp_errors.REASONS codes)
INVALID_CODES: tuple[str, ...] = ("invalid_value", "missing_field", "too_long", "unknown_field")

OUTCOME_TIDIED = "tidied"
OUTCOME_NEEDS_INFO = "needs_info"
OUTCOME_REFUSED = "refused"
OUTCOME_INVALID = "invalid"

# the field names of chat_store.TidyItem (#1558), in its order
STORE_ITEM_FIELDS: tuple[str, ...] = (
    "kind",
    "code",
    "value_num",
    "value_text",
    "value_comparator",
    "unit_canonical",
    "effective_date",
    "date_precision",
    "date_source",
    "name_as_said",
    "said_span",
    "unit_as_said",
    "dose",
    "symptom",
    "external_id",
    "split_of",
    "unit_source",
    "composite_key",
    "composite_components",
)

DATE_SOURCES: tuple[str, ...] = ("said", "assistant_resolved", "unknown")
DATE_PRECISIONS: tuple[str, ...] = ("day", "month")

# Receipt label of every chat item (issue #1559). Keys are ISO 639-1
# codes: "cs" is Czech.
VERIFICATION_LABEL: dict[str, str] = {
    "en": "said in a conversation, not verified",
    "sk": "povedané v rozhovore, neoverené",
    "cs": "řečeno v rozhovoru, neověřeno",
}
VERIFICATION_LABEL_EN = VERIFICATION_LABEL["en"]
VERIFICATION_LABEL_SK = VERIFICATION_LABEL["sk"]
VERIFICATION_LABEL_CS = VERIFICATION_LABEL["cs"]

# field limits (characters, after sanitising)
SAID_SPAN_MAX = 120
SYMPTOM_NAME_MAX = 80
NAME_MAX = 120
SHORT_FIELD_MAX = 60
WHEN_MAX = 80
EXTERNAL_ID_MAX = 64
REQUIRED_FIELDS: tuple[str, ...] = ("external_id", "kind", "name_as_said", "said_span")
OPTIONAL_FIELDS: tuple[str, ...] = (
    "value_as_said",
    "unit_as_said",
    "when_as_said",
    "when_iso",
    "dose_as_said",
    "status",
)
ITEM_FIELDS = frozenset(REQUIRED_FIELDS + OPTIONAL_FIELDS)
# the free-text fields kept (sealed) by the store
TEXT_FIELDS: tuple[str, ...] = (
    "name_as_said",
    "said_span",
    "value_as_said",
    "unit_as_said",
    "when_as_said",
    "dose_as_said",
)

MIN_YEAR = 1900
MAX_DAYS_AHEAD = 1
STEM_MIN_WORD = 5  # a name word this long matches by its stem (declension)
STEM_DROP = 2  # letters a stem may drop at the end
STEM_MIN = 4  # a stem is never shorter
_EXTERNAL_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,64}")
_STATUS_RE = re.compile(r"[a-z_]{1,24}")


# ── text sanitising ─────────────────────────────────────────────────────────

_LINE_BREAKS = frozenset("\t\n\r\x0b\x0c\x85\u2028\u2029")


def sanitize_text(value: str | None) -> str:
    """``value`` without control (Cc), format (Cf: zero-width, bidi, soft
    hyphen) or unassigned characters; line breaks and tabs become a space,
    runs of spaces collapse, NFC, trimmed. The one cleaning step of every
    input field before matching and storage."""
    if not value:
        return ""
    out = []
    for ch in unicodedata.normalize("NFC", str(value)):
        if ch in _LINE_BREAKS:
            out.append(" ")
        elif unicodedata.category(ch) in ("Cc", "Cf", "Cn", "Cs", "Co"):
            continue
        else:
            out.append(ch)
    return re.sub(r"\s+", " ", "".join(out)).strip()


_MD_IMAGE = re.compile(r"!\[([^\]\n]{0,500})\]\s*(?:\([^)\n]*\)|\[[^\]\n]*\])")
_MD_LINK = re.compile(r"\[([^\]\n]{0,500})\]\s*(?:\([^)\n]*\)|\[[^\]\n]*\])")
_MD_REF_DEF = re.compile(r"\[[^\]\n]{0,200}\]:\s*\S+")
_MD_AUTOLINK = re.compile(r"<((?:https?|ftp|mailto|data|javascript):[^>\s]*)>", re.I)
_HTML_TAG = re.compile(r"</?[A-Za-z!][^>]{0,500}>")


def sanitize_output(value: str | None) -> str:
    """``sanitize_text`` plus neutralised markup, for user text placed in an
    output envelope: a markdown image keeps only its alt text, a markdown link
    only its label (the target is dropped), a reference definition and an
    autolink lose their URL, HTML tags are removed, and any ``![`` / ``](``
    left over is broken up so no client renders it."""
    text = sanitize_text(value)
    if not text:
        return ""
    for _ in range(3):  # nested forms ("[![x](u)](v)") peel off in turn
        before = text
        text = _MD_IMAGE.sub(lambda m: m.group(1), text)
        text = _MD_LINK.sub(lambda m: m.group(1), text)
        if text == before:
            break
    text = _MD_REF_DEF.sub("", text)
    text = _MD_AUTOLINK.sub("", text)
    text = _HTML_TAG.sub("", text)
    text = text.replace("![", "! [").replace("](", "] (")
    return re.sub(r"\s+", " ", text).strip()


# ── refusals ────────────────────────────────────────────────────────────────

# a Slovak / Czech birth number written without its slash: YYMMDD + 3-4 digits
# (month 01-12, 51-62, +20 / +70 forms; day 01-31), a run of exactly 9-10 digits
_BIRTH_NUMBER_NO_SLASH = re.compile(
    r"(?<![\d.,])\d{2}(?:[05][1-9]|[16][0-2]|[27][1-9]|[38][0-2])"
    r"(?:0[1-9]|[12]\d|3[01])\d{3,4}(?![\d.,])"
)
# an insurance / card number: an insurance word followed by a number, or a
# European health insurance card number (a run of 20 digits)
_INSURANCE_RE = re.compile(
    r"(?:poist\w*|pojist\w*|poji[sš]t\w*|insurance|insured|ehic|preukaz\w*|pr[uů]kaz\w*"
    r"|kart\w* poist\w*)\D{0,30}\d[\d\s/-]{5,}"
    r"|(?<!\d)\d{20}(?!\d)",
    re.I,
)


def refusal_code(text: str) -> str | None:
    """The refusal code of ``text`` (already sanitised), or None."""
    if not text:
        return None
    if BIRTH_NUMBER_RE.search(text) or _BIRTH_NUMBER_NO_SLASH.search(text):
        return "birth_number"
    if BIRTH_DATE_TEXT_RE.search(text):
        return "birth_date_text"
    if _INSURANCE_RE.search(fold(text)):
        return "insurance_number"
    if has_rsid(text):
        return "raw_genotype_excluded"
    if contains_credential(text):
        return "credential_in_text"
    return None


# A general statement, not a fact about the person: a norm or reference range,
# what is "usually" or "in general" true (folded phrases, conservative list).
_NOT_PERSONAL = re.compile(
    r"\b(?:norma je|normalna hodnota|normalne hodnoty|normalni hodnota|referencn\w* rozsah"
    r"|referencn\w* hodnot\w*|normal range|reference range|normal value|normal is"
    r"|in general|generally|vseobecne|obecne plati|obvykle by mal\w*|should be below"
    r"|should be under|ma byt pod|mala by byt|by mal\w* byt)\b"
)


# ── context and result ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class TidyContext:
    """What a tidy call needs: the loaded vocabulary (its rows carry
    ``unit_conversions`` and the plausible range), today in the patient zone,
    and the record's known birth date (or None)."""

    vocab: Vocabulary
    today: date
    birth_date: date | None = None
    composites: tuple[Composite, ...] = ()
    # lab side only: norm_label(sk / en name or said alias) -> row, for keys
    # the vocabulary's own aliases do not hold and that name ONE code (#1560)
    said: dict[str, dict] = dc_field(default_factory=dict, compare=False)

    @classmethod
    def from_rows(
        cls,
        rows: list[dict],
        *,
        birth_date: date | str | None = None,
        today: date | str | None = None,
        composites: list[dict] | None = None,
    ) -> TidyContext:
        """Build from ``db.fact_code_vocabulary()`` rows (and, optionally, the
        learned ``db.fact_code_composites()`` rows, #1582; none = no split). ``today`` defaults to
        ``chat.clock.today()`` (Europe/Bratislava unless ``CHAT_TIMEZONE``)."""
        t = today or clock.today()
        b = birth_date
        vocab = Vocabulary.from_rows(rows)
        return cls(
            vocab=vocab,
            today=t if isinstance(t, date) else date.fromisoformat(t),
            birth_date=b if isinstance(b, date) or b is None else _iso_date(b),
            composites=Composite.from_rows(composites or [], vocab),
            said=said_names(rows, vocab),
        )

    def composite_for(self, name: str) -> Composite | None:
        """The learned composite of the name as said (folded exact), or None."""
        key = name_key(name)
        return next((c for c in self.composites if c.name_key == key), None)


def said_names(rows: list[dict], vocab: Vocabulary) -> dict[str, dict]:
    """Extra name keys of the LAB side for things a person says (#1560): each
    code's ``name_sk`` / ``name_en`` ("Body weight") and its ``said_aliases``
    (``fact_codes.said_aliases_json``: "pulz", "tep"). A key the vocabulary's
    printed aliases already hold is left to them; a key two codes share names
    neither. Read only by the chat tidy, never by a document parser."""
    out: dict[str, dict | None] = {}
    for r in rows:
        row = vocab.by_code.get(r.get("code"))
        if row is None:  # biomarker side, device-only codes
            continue
        for text in (r.get("name_sk"), r.get("name_en"), *(r.get("said_aliases") or [])):
            key = norm_label(str(text or ""))
            if not key or key in vocab.by_alias:
                continue
            other = out.get(key, row)
            out[key] = row if other is not None and other["code"] == row["code"] else None
    return {k: v for k, v in out.items() if v is not None}


@dataclass(frozen=True)
class Composite:
    """One LEARNED composite reading (#1582, table ``fact_code_composites``):
    the folded name said (``name_key``), its component fact codes rows in the
    order the numbers are said, and the separator ("128/82")."""

    name_key: str
    components: tuple[dict, ...]
    separator: str

    @classmethod
    def from_rows(cls, rows: list[dict], vocab: Vocabulary) -> tuple[Composite, ...]:
        """TRUSTED rows only (security review of #1582): source ``user``, or a
        row a person confirmed a fact of this record from. A model
        proposal nobody confirmed was learned during some other save and is
        never reused alone. Rows whose components are not all known lab-side
        codes are left out too (a composite that cannot be split is none)."""
        out = []
        for r in rows:
            if not is_trusted_row(r):
                continue
            comp = composite_from_codes(
                r.get("name_key") or "", r.get("components") or [], r.get("separator"), vocab
            )
            if comp is not None:
                out.append(comp)
        return tuple(out)


def is_trusted_row(row: dict) -> bool:
    """A learned composite row may split without the model (#1582): source
    ``user``, or a person confirmed such a split in this very record. Another
    record's confirmation never counts: one account must not decide how the
    numbers of everybody else are read."""
    return row.get("source") == "user" or bool(row.get("confirmed_here"))


def composite_from_codes(
    name: str, codes: list[str], separator: str | None, vocab: Vocabulary
) -> Composite | None:
    """A composite for ``name`` (folded here) from component ``codes``, or None
    when a code is unknown on the lab side, there are fewer than two, or the
    separator is not one of ``SPLIT_SEPARATORS``."""
    rows = [vocab.by_code.get(c) if isinstance(c, str) else None for c in codes]
    key = name_key(name)
    if len(rows) < 2 or any(r is None for r in rows) or separator not in SPLIT_SEPARATORS:
        return None
    if not key:
        return None
    return Composite(name_key=key, components=tuple(rows), separator=separator)


@dataclass
class TidiedItem:
    """One item after the tidy. ``outcome`` is tidied | needs_info | refused |
    invalid; ``reason`` is the code of anything but tidied. ``text`` holds the
    sanitised free-text fields for sealed storage (empty for a refused or an
    invalid item: nothing of it is kept)."""

    external_id: str | None
    outcome: str
    reason: str | None = None
    field: str | None = None
    kind: str | None = None
    code: str | None = None
    code_status: str | None = None  # matched | proposed | None
    value_num: float | None = None
    value_text: str | None = None
    value_comparator: str | None = None
    unit_canonical: str | None = None
    effective_date: str | None = None
    date_precision: str | None = None
    date_source: str = "unknown"
    status: str | None = None
    flags: list[str] = dc_field(default_factory=list)
    text: dict[str, str] = dc_field(default_factory=dict)
    # the position of the input item this one came from (a composite reading
    # gives several tidied items of one input item, #1582)
    item_index: int | None = None
    # the learned composite this part was split by (#1582), else None; with
    # its components as stored (``composite_components_json``), so a person's
    # confirmation counts only for that very mapping
    composite_key: str | None = None
    composite_components: str | None = None
    # the caller's external_id of the reading this part was split from (#1582)
    split_of: str | None = None
    # "inferred" when the local model named the unit and the tidy checked it
    unit_source: str | None = None

    @property
    def needs_info(self) -> str | None:
        return self.reason if self.outcome == OUTCOME_NEEDS_INFO else None

    def to_store_item(self) -> dict[str, Any] | None:
        """The store's input (``chat_store.TidyItem`` of #1558, the same field
        names, ``STORE_ITEM_FIELDS``), or None for an item that is not tidied
        (nothing of it may be stored). ``dose`` is the dose as said; ``symptom``
        is the symptom name as said (symptom kind only)."""
        if self.outcome != OUTCOME_TIDIED:
            return None
        return {
            "kind": self.kind,
            "code": self.code,
            "value_num": self.value_num,
            "value_text": self.value_text,
            "value_comparator": self.value_comparator,
            "unit_canonical": self.unit_canonical,
            "effective_date": self.effective_date,
            "date_precision": self.date_precision,
            "date_source": self.date_source,
            "name_as_said": self.text.get("name_as_said"),
            "said_span": self.text.get("said_span"),
            "unit_as_said": self.text.get("unit_as_said"),
            "dose": self.text.get("dose_as_said"),
            "symptom": self.text.get("name_as_said") if self.kind == "symptom" else None,
            "external_id": self.external_id,
            "split_of": self.split_of,
            "unit_source": self.unit_source,
            "composite_key": self.composite_key,
            "composite_components": self.composite_components,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "external_id": self.external_id,
            "outcome": self.outcome,
            "reason": self.reason,
            "field": self.field,
            "kind": self.kind,
            "code": self.code,
            "code_status": self.code_status,
            "value_num": self.value_num,
            "value_text": self.value_text,
            "value_comparator": self.value_comparator,
            "unit_canonical": self.unit_canonical,
            "effective_date": self.effective_date,
            "date_precision": self.date_precision,
            "date_source": self.date_source,
            "status": self.status,
            "flags": list(self.flags),
            "text": dict(self.text),
        }


class _Stop(Exception):  # noqa: N818 - internal control flow, never escapes
    def __init__(self, outcome: str, reason: str, field_name: str | None = None):
        super().__init__(reason)
        self.outcome, self.reason, self.field_name = outcome, reason, field_name


def _need(reason: str, field_name: str | None = None) -> _Stop:
    return _Stop(OUTCOME_NEEDS_INFO, reason, field_name)


# ── public entry points ─────────────────────────────────────────────────────


def tidy_items(items: list[Any], ctx: TidyContext) -> list[TidiedItem]:
    """Tidy every item, in order. Pure: no I/O, no model, no DB. A composite
    reading ("128/82", #1582) gives one tidied item per component, in order;
    every result carries ``item_index``, the position of its input item."""
    out: list[TidiedItem] = []
    for i, item in enumerate(items):
        for t in tidy_item_parts(item, ctx):
            t.item_index = i
            out.append(t)
    return out


def tidy_item(item: Any, ctx: TidyContext) -> TidiedItem:
    """One input item, one result (a composite reading: its first part; use
    ``tidy_item_parts`` for every part)."""
    return tidy_item_parts(item, ctx)[0]


def tidy_item_parts(
    item: Any, ctx: TidyContext, *, units: dict[str, str] | None = None
) -> list[TidiedItem]:
    """The tidy of one input item: one result, or one per component when the
    item names a LEARNED composite reading ("krvný tlak" 128/82, #1582) and
    would otherwise end ``name_unrecognised`` / ``several_values``.
    ``units``: code → a unit the local model named for a number said without
    one (checked here by ``unit_is_clear``, never trusted as given)."""
    first = _tidy_one(item, ctx, units=units)
    if first.outcome != OUTCOME_NEEDS_INFO or first.reason not in SPLIT_REASONS:
        return [first]
    cand = split_candidate(item)
    if cand is None:
        return [first]
    composite = ctx.composite_for(cand[0]["name_as_said"])
    if composite is None:
        return [first]
    parts = tidy_split(item, composite, ctx, units=units)
    if parts and all(p.outcome == OUTCOME_TIDIED for p in parts):
        return parts
    if len(parts) == 1 and parts[0].outcome == OUTCOME_INVALID:
        return parts  # a part id over the external-id limit: nothing is kept
    return [first]


def _tidy_one(item: Any, ctx: TidyContext, *, units: dict[str, str] | None = None) -> TidiedItem:
    ext = None
    if isinstance(item, dict) and isinstance(item.get("external_id"), str):
        ext = item["external_id"][:EXTERNAL_ID_MAX]
    try:
        clean = _structure(item)
        ext = clean["external_id"]
        return _tidy(clean, ctx, units=units)
    except _Stop as stop:
        return _stopped(item, ext, stop)


def _stopped(item: Any, ext: str | None, stop: _Stop) -> TidiedItem:
    out = TidiedItem(external_id=ext, outcome=stop.outcome, reason=stop.reason)
    out.field = stop.field_name
    if stop.outcome == OUTCOME_NEEDS_INFO and isinstance(item, dict):
        # a needs_info item may be asked again: keep its kind for the receipt
        out.kind = item.get("kind") if item.get("kind") in KINDS else None
    return out


# ── structure ───────────────────────────────────────────────────────────────


def _structure(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise _Stop(OUTCOME_INVALID, "invalid_value")
    unknown = sorted(str(k) for k in item if k not in ITEM_FIELDS)
    if unknown:
        raise _Stop(OUTCOME_INVALID, "unknown_field", unknown[0][:64])
    clean: dict[str, Any] = {}
    for name in REQUIRED_FIELDS + OPTIONAL_FIELDS:
        raw = item.get(name)
        if raw is None:
            if name in REQUIRED_FIELDS:
                raise _Stop(OUTCOME_INVALID, "missing_field", name)
            continue
        if isinstance(raw, int | float) and not isinstance(raw, bool) and name == "value_as_said":
            raise _Stop(OUTCOME_INVALID, "invalid_value", name)  # always a string
        if not isinstance(raw, str):
            raise _Stop(OUTCOME_INVALID, "invalid_value", name)
        text = sanitize_text(raw)
        if not text:
            if name in REQUIRED_FIELDS:
                raise _Stop(OUTCOME_INVALID, "missing_field", name)
            continue
        clean[name] = text
    if not _EXTERNAL_ID_RE.fullmatch(clean["external_id"]):
        raise _Stop(OUTCOME_INVALID, "invalid_value", "external_id")
    if clean["kind"] not in KINDS:
        raise _Stop(OUTCOME_INVALID, "invalid_value", "kind")
    limits = {
        "said_span": SAID_SPAN_MAX,
        "name_as_said": SYMPTOM_NAME_MAX if clean["kind"] == "symptom" else NAME_MAX,
        "value_as_said": SHORT_FIELD_MAX,
        "unit_as_said": SHORT_FIELD_MAX,
        "dose_as_said": SHORT_FIELD_MAX,
        "when_as_said": WHEN_MAX,
        "when_iso": len("YYYY-MM-DD"),
    }
    for name, limit in limits.items():
        if name in clean and len(clean[name]) > limit:
            raise _Stop(OUTCOME_INVALID, "too_long", name)
    if "status" in clean and not _STATUS_RE.fullmatch(clean["status"]):
        raise _Stop(OUTCOME_INVALID, "invalid_value", "status")
    for name in REQUIRED_FIELDS + OPTIONAL_FIELDS:
        if name in clean and (code := refusal_code(clean[name])):
            raise _Stop(OUTCOME_REFUSED, code, name)
    return clean


# ── the tidy ────────────────────────────────────────────────────────────────


def _tidy(
    item: dict[str, Any],
    ctx: TidyContext,
    *,
    part: tuple[dict, tuple[float, ...]] | None = None,
    units: dict[str, str] | None = None,
) -> TidiedItem:
    """The tidy of one item. ``part`` = (component row, the sibling numbers of
    the same reading) for one component of a composite reading (#1582)."""
    kind = item["kind"]
    span = item["said_span"]
    span_f = fold(span)
    if _NOT_PERSONAL.search(span_f):
        raise _need("not_personal", "said_span")
    out = TidiedItem(external_id=item["external_id"], outcome=OUTCOME_TIDIED, kind=kind)
    out.status = item.get("status")
    out.text = {k: item[k] for k in TEXT_FIELDS if k in item}

    row = None
    if part is not None:
        row = part[0]
        out.code, out.code_status = row["code"], "matched"
    elif kind in CODED_KINDS:
        row, fuzzy = _match_name(kind, item["name_as_said"], ctx)
        if row is None:
            raise _need("name_unrecognised", "name_as_said")
        out.code = row["code"]
        out.code_status = "proposed" if fuzzy else "matched"
        if fuzzy:
            out.flags.append("label_fuzzy")

    value_raw = item.get("value_as_said")
    if kind in VALUE_REQUIRED_KINDS and not value_raw:
        raise _need("value_not_in_quote", "value_as_said")
    if value_raw:
        _apply_value(out, item, row, (units or {}).get(row["code"]) if row else None)

    eff, precision, source = _resolve_date(item.get("when_as_said"), item.get("when_iso"), ctx)
    out.effective_date, out.date_precision, out.date_source = eff, precision, source

    _check_consistency(out, item, row, span, span_f, part=part, ctx=ctx)
    return out


# ── composite readings (#1582) ──────────────────────────────────────────────

# Characters that join the numbers of one reading ("128/82"). A dash never:
# "120-130" is a range.
SPLIT_SEPARATORS: tuple[str, ...] = ("/", "|", ";")
SPLIT_REASONS: tuple[str, ...] = ("name_unrecognised", "several_values")
_SPLIT_NUM = r"\d+(?:[.,]\d+)?"
SplitShape = tuple[str, tuple[str, ...], str]  # separator, number tokens, trailing unit


def name_key(name: str | None) -> str:
    """The folded name as said (lower case, no diacritics, single spaces):
    the key of a learned composite."""
    return " ".join(fold(sanitize_text(name)).split())


def composite_components_json(codes) -> str:
    """The ordered component codes as ``fact_code_composites.components_json``
    stores them (``json.dumps`` of the list): the signature a person's
    confirmation is counted against (#1582)."""
    return json.dumps(list(codes))


def split_shape(value: str | None, unit: str | None = None) -> SplitShape | None:
    """``(separator, number tokens, trailing text)`` when ``value`` is two or
    more plain numbers joined by ONE separator of ``SPLIT_SEPARATORS`` (spaces
    around it allowed), then at most a unit; else None. No comparator."""
    rest = sanitize_text(value)
    if not rest:
        return None
    if unit and fold(rest).endswith(fold(unit)) and rest != unit:
        rest = rest[: len(rest) - len(unit)].strip()
    for sep in SPLIT_SEPARATORS:
        if sep not in rest:
            continue
        pattern = rf"\s*({_SPLIT_NUM})((?:\s*{re.escape(sep)}\s*{_SPLIT_NUM})+)"
        m = re.match(pattern, rest)
        if m is None:
            continue
        tokens = (m.group(1), *re.findall(_SPLIT_NUM, m.group(2)))
        trailing = rest[m.end() :].strip()
        if trailing and (any(ch.isdigit() for ch in trailing) or not _unit_key(trailing)):
            return None
        return sep, tokens, trailing
    return None


def split_candidate(item: Any) -> tuple[dict[str, Any], SplitShape] | None:
    """``(clean item, split shape)`` of a well-formed lab / vital item whose
    value is a reading of several numbers, else None. Never raises."""
    try:
        clean = _structure(item)
    except _Stop:
        return None
    if clean["kind"] not in LAB_SIDE_KINDS:
        return None
    shape = split_shape(clean.get("value_as_said"), clean.get("unit_as_said"))
    return (clean, shape) if shape is not None else None


def tidy_split(
    item: Any, c: Composite, ctx: TidyContext, *, units: dict[str, str] | None = None
) -> list[TidiedItem]:
    """Split one reading by composite ``c``: one result per component
    (``<external_id>:<CODE>``), each through the normal tidy (unit rules,
    plausible range, date, every number in the person's words; the sibling
    numbers of the reading are not "several values"). An empty list when the
    item is no reading of ``c`` (other separator or number count); a result
    that is not tidied carries its own reason. Pure."""
    cand = split_candidate(item)
    if cand is None:
        return []
    clean, (sep, tokens, trailing) = cand
    if sep != c.separator or len(tokens) != len(c.components):
        return []
    values = tuple(_to_float(t) for t in tokens)
    out = []
    for comp, token, number in zip(c.components, tokens, values, strict=True):
        ext = f"{clean['external_id']}:{comp['code']}"
        if len(ext) > EXTERNAL_ID_MAX or not _EXTERNAL_ID_RE.fullmatch(ext):
            return [_stopped(item, clean["external_id"],
                             _Stop(OUTCOME_INVALID, "invalid_value", "external_id"))]  # fmt: skip
        sub = dict(clean)
        sub["external_id"] = ext
        sub["value_as_said"] = f"{token} {trailing}".strip()
        siblings = tuple(v for v in values if v != number)
        try:
            t = _tidy(sub, ctx, part=(comp, siblings), units=units)
        except _Stop as stop:
            t = _stopped(sub, ext, stop)
            t.code = comp["code"]
            out.append(t)
            continue
        t.text["value_as_said"] = clean["value_as_said"]  # the reading as said
        t.composite_key = c.name_key
        t.composite_components = composite_components_json(r["code"] for r in c.components)
        t.split_of = clean["external_id"]
        t.flags.append("composite_split")
        out.append(t)
    return out


def code_question(item: Any) -> dict[str, Any] | None:
    """The clean fields of a well-formed lab / vital item with ONE plain
    number (a unit may follow it), else None: what may be asked about a name
    no code matches (#1560). Never raises. Pure."""
    try:
        clean = _structure(item)
    except _Stop:
        return None
    if clean["kind"] not in LAB_SIDE_KINDS:
        return None
    _, rest = _split_comparator(clean.get("value_as_said") or "")
    numbers = list(_NUMBER.finditer(rest))
    if len(numbers) != 1 or rest[: numbers[0].start()].strip():
        return None
    trailing = rest[numbers[0].end() :].strip()
    clean["unit_for_code"] = clean.get("unit_as_said") or trailing or None
    return clean


def unit_question(item: Any, ctx: TidyContext) -> dict | None:
    """The code row of a lab / vital item whose number was said WITHOUT a
    unit (exact name match only, never a fuzzy one), or None. Pure."""
    try:
        clean = _structure(item)
    except _Stop:
        return None
    if clean["kind"] not in LAB_SIDE_KINDS or clean.get("unit_as_said"):
        return None
    _, rest = _split_comparator(clean.get("value_as_said") or "")
    if not _NUMBER.fullmatch(rest.strip()):
        return None  # a unit in the value, words or several numbers
    row, fuzzy = _match_name(clean["kind"], clean["name_as_said"], ctx)
    return row if row is not None and not fuzzy and row.get("unit_canonical") else None


def tidy_with_code(
    item: Any, row: dict, ctx: TidyContext, *, units: dict[str, str] | None = None
) -> TidiedItem | None:
    """The tidy of a lab / vital item under the code ``row`` that somebody
    else chose for its name (the local model, from an offered list, #1560):
    every other rule as usual (one value, unit, plausible range, date, the
    value in the person's words). None for a malformed or other-kind item.
    The caller marks the result (``code_status: proposed``). Pure."""
    try:
        clean = _structure(item)
    except _Stop:
        return None
    if clean["kind"] not in LAB_SIDE_KINDS or ctx.vocab.by_code.get(row.get("code")) is None:
        return None
    try:
        return _tidy(clean, ctx, part=(row, ()), units=units)
    except _Stop as stop:
        out = _stopped(clean, clean["external_id"], stop)
        out.code = row["code"]
        return out


def _match_name(kind: str, name: str, ctx: TidyContext) -> tuple[dict | None, bool]:
    vocab = ctx.vocab
    if kind == "biomarker":
        hit = vocab.match_biomarker(name)
        if hit is None and (hit := vocab.match_biomarker_fuzzy(name)) is not None:
            return hit, True
        return hit, False
    hit = vocab.match(name) or ctx.said.get(norm_label(name))
    if hit is None and (hit := vocab.match_fuzzy(name)) is not None:
        return hit, True
    return hit, False


# ── values and units ────────────────────────────────────────────────────────

# a number not part of a longer number: "6,2" "6.2" "120"
_NUMBER = re.compile(r"(?<![\d.,])\d+(?:[.,]\d+)?(?!\d|[.,]\d)")
_SYMBOL_COMPARATORS: tuple[tuple[str, str], ...] = (
    ("<=", "<="), ("=<", "<="), ("≤", "<="), (">=", ">="), ("=>", ">="), ("≥", ">="),
    ("<", "<"), (">", ">"),
)  # fmt: skip
# folded comparator words at the start of the value, longest first
_WORD_COMPARATORS: tuple[tuple[str, str], ...] = tuple(
    sorted(
        {
            "menej ako": "<", "menej nez": "<", "mene nez": "<", "mene jak": "<",
            "less than": "<", "below": "<", "under": "<", "pod": "<",
            "viac ako": ">", "viac nez": ">", "vic nez": ">", "vice nez": ">",
            "more than": ">", "above": ">", "over": ">", "nad": ">",
            "najviac": "<=", "nanajvys": "<=", "at most": "<=",
            "najmenej": ">=", "aspon": ">=", "at least": ">=",
        }.items(),
        key=lambda kv: -len(kv[0]),
    )
)  # fmt: skip


def _split_comparator(value: str) -> tuple[str | None, str]:
    for sym, op in _SYMBOL_COMPARATORS:
        if value.startswith(sym):
            return op, value[len(sym) :].strip()
    folded = fold(value)
    if len(folded) == len(value):
        for words, op in _WORD_COMPARATORS:
            if folded.startswith(words + " ") or folded == words:
                return op, value[len(words) :].strip()
    return None, value


def _to_float(token: str) -> float:
    return float(token.replace(",", "."))


def _unit_keys(row: dict) -> tuple[str, dict[str, float]]:
    canonical = _unit_key(row.get("unit_canonical"))
    conv = {_unit_key(k): float(f) for k, f in (row.get("unit_conversions") or {}).items()}
    return canonical, conv


def unit_is_clear(row: dict, value: float, unit: str | None) -> bool:
    """Is ``unit`` the one clear reading of a number said without a unit
    (#1582, maintainer decision 2026-12-21)? Vocabulary data only: the unit
    is the code's canonical unit or one ``unit_conversions`` converts from,
    the value converted with it is inside ``plausible_range``, AND no OTHER
    unit of the code would also give a plausible value (then the person is
    asked). A code without a plausible range has every unit plausible, so it
    is clear only when it has one unit."""
    canonical_key, conv = _unit_keys(row)
    options = dict(conv)
    if canonical_key:
        options[canonical_key] = 1.0
    ukey = _unit_key(unit)
    if not ukey or ukey not in options:
        return False
    bounds = plausible_range(row)

    def plausible(factor: float) -> bool:
        return bounds is None or bounds[0] <= round(value * factor, 6) <= bounds[1]

    if not plausible(options[ukey]):
        return False
    return not any(plausible(f) for k, f in options.items() if k != ukey)


def _apply_value(
    out: TidiedItem, item: dict, row: dict | None, inferred_unit: str | None = None
) -> None:
    comparator, rest = _split_comparator(item["value_as_said"])
    unit_given = item.get("unit_as_said")
    if unit_given and fold(rest).endswith(fold(unit_given)) and rest != unit_given:
        rest = rest[: len(rest) - len(unit_given)].strip()  # "2,1 10^9/l" with that unit
    numbers = list(_NUMBER.finditer(rest))
    if len(numbers) > 1:
        raise _need("several_values", "value_as_said")
    if not numbers:
        if out.kind in VALUE_REQUIRED_KINDS:
            raise _need("value_not_in_quote", "value_as_said")
        out.value_text = item["value_as_said"]  # a qualitative result ("pozitívny")
        return
    if out.kind == "biomarker":
        # a biomarker result is kept as said ("20 %", "TPS 50"): no unit conversion
        out.value_text = item["value_as_said"]
        return
    m = numbers[0]
    if rest[: m.start()].strip():
        raise _need("value_not_in_quote", "value_as_said")
    trailing = rest[m.end() :].strip()
    value = _to_float(m.group())
    if row is None:
        # an uncoded kind with a number (a dose said as the value): kept as text
        out.value_text = item["value_as_said"]
        return
    canonical_key, conv = _unit_keys(row)
    unit_said = item.get("unit_as_said")
    if trailing:
        tkey = _unit_key(trailing)
        if tkey != canonical_key and tkey not in conv:
            raise _need("value_not_in_quote", "value_as_said")  # "6 a pol": words
        if unit_said and _unit_key(unit_said) != tkey:
            raise _need("unit_missing", "unit_as_said")
        unit_said = trailing
    inferred = False
    if not _unit_key(unit_said) and inferred_unit and canonical_key:
        # no unit said: the local model's unit, only when it is the one clear one
        if not unit_is_clear(row, value, inferred_unit):
            raise _need("unit_missing", "unit_as_said")
        unit_said, inferred = inferred_unit, True
    ukey = _unit_key(unit_said)
    if canonical_key:
        if not ukey:
            raise _need("unit_missing", "unit_as_said")
        if ukey == canonical_key:
            canonical = value
        elif ukey in conv:
            canonical = round(value * conv[ukey], 6)
        else:
            raise _need("unit_missing", "unit_as_said")
    else:
        if ukey and ukey not in conv:
            raise _need("unit_missing", "unit_as_said")
        canonical = round(value * conv[ukey], 6) if ukey else value
    bounds = plausible_range(row)
    if bounds is not None and not (bounds[0] <= canonical <= bounds[1]):
        raise _need("implausible_value", "value_as_said")
    out.value_num = canonical
    out.value_comparator = comparator
    out.unit_canonical = row.get("unit_canonical") or None
    if inferred:
        out.unit_source = "inferred"  # never shown as said
        out.flags.append("unit_inferred_by_model")
    elif unit_said:
        out.text["unit_as_said"] = unit_said
    if ukey and ukey != canonical_key:
        out.flags.append("unit_converted")


# ── dates ───────────────────────────────────────────────────────────────────

_MONTH_ALT = "|".join(sorted(chat_dates.MONTHS, key=len, reverse=True))
_MONTH_WORD = re.compile(rf"(?<![a-z])({_MONTH_ALT})(?![a-z])(?:\s+(\d{{4}}))?")
_MONTH_NUMERIC = re.compile(
    r"(?<![\d.])(\d{1,2})\s*[./]\s*(\d{4})(?![\d.])|(?<!\d)(\d{4})-(\d{2})(?![\d-])"
)
_LAST_YEAR = re.compile(r"\b(?:loni|vlani|vloni|minuly rok|minuleho roku|lonsk\w*|last year)\b")
_THIS_YEAR = re.compile(r"\b(?:tento rok|tohto roku|letos|letosn\w*|this year)\b")
_ISO_DAY = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_ISO_MONTH = re.compile(r"(\d{4})-(\d{2})")


def _iso_date(value: str) -> date | None:
    m = _ISO_DAY.fullmatch(value.strip())
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


_Parsed = tuple[str, Any]  # ("day", date) | ("month", (year, month)) | ("ambiguous", None)
_AMBIGUOUS: _Parsed = ("ambiguous", None)


def _parse_iso(value: str | None) -> _Parsed | None:
    if not value:
        return None
    if (d := _iso_date(value)) is not None:
        return ("day", d)
    m = _ISO_MONTH.fullmatch(value.strip())
    if m and 1 <= int(m.group(2)) <= 12:
        return ("month", (int(m.group(1)), int(m.group(2))))
    return _AMBIGUOUS


def _parse_said(text: str | None, today: date) -> _Parsed | None:
    if not text:
        return None
    if chat_dates.since(text, today) is not None:
        return _AMBIGUOUS  # "od 15. 3.": an open window, not a day
    windows = chat_dates.parse(text, today)
    if windows:
        if len(windows) == 1 and windows[0].single:
            return ("day", windows[0].start)
        return _AMBIGUOUS
    folded = fold(text)
    months: list[tuple[int, int | None]] = []
    for m in _MONTH_WORD.finditer(folded):
        months.append((chat_dates.MONTHS[m.group(1)], int(m.group(2)) if m.group(2) else None))
    for m in _MONTH_NUMERIC.finditer(folded):
        if m.group(1):
            months.append((int(m.group(1)), int(m.group(2))))
        else:
            months.append((int(m.group(4)), int(m.group(3))))
    if len(months) != 1 or not 1 <= months[0][0] <= 12:
        return _AMBIGUOUS
    month, year = months[0]
    if year is None:
        if _LAST_YEAR.search(folded):
            year = today.year - 1
        elif _THIS_YEAR.search(folded):
            year = today.year
        else:  # the most recent such month, never a future one
            year = today.year if month <= today.month else today.year - 1
    return ("month", (year, month))


def _resolve_date(
    when_as_said: str | None, when_iso: str | None, ctx: TidyContext
) -> tuple[str | None, str | None, str]:
    said = _parse_said(when_as_said, ctx.today)
    iso = _parse_iso(when_iso)
    if iso == _AMBIGUOUS:
        raise _need("date_ambiguous", "when_iso")
    if said is not None and said != _AMBIGUOUS:
        if iso is not None and not _agrees(said, iso):
            raise _need("date_ambiguous", "when_iso")
        chosen, source = said, "said"
    elif iso is not None:
        chosen, source = iso, "assistant_resolved"
    elif said == _AMBIGUOUS:
        raise _need("date_ambiguous", "when_as_said")
    else:
        return None, None, "unknown"
    kind, value = chosen
    latest = ctx.today + timedelta(days=MAX_DAYS_AHEAD)
    if kind == "day":
        if value > latest or value.year < MIN_YEAR or value == ctx.birth_date:
            raise _need("date_ambiguous", "when_as_said" if source == "said" else "when_iso")
        return value.isoformat(), "day", source
    year, month = value
    if date(year, month, 1) > latest or year < MIN_YEAR:
        raise _need("date_ambiguous", "when_as_said" if source == "said" else "when_iso")
    return f"{year:04d}-{month:02d}", "month", source


def _agrees(said: _Parsed, iso: _Parsed) -> bool:
    """The assistant's ISO date says the same as the words (a day inside a
    said month agrees; the said precision is kept)."""
    if said[0] == "day" and iso[0] == "day":
        return said[1] == iso[1]
    s_month = (said[1].year, said[1].month) if said[0] == "day" else said[1]
    i_month = (iso[1].year, iso[1].month) if iso[0] == "day" else iso[1]
    if said[0] == "day" and iso[0] == "month":
        return False  # the words name a day the assistant did not
    return s_month == i_month


# ── consistency with the quote ──────────────────────────────────────────────

_WORD = re.compile(r"[^\W_]+")
_DATE_SHAPES = re.compile(
    r"\d{4}-\d{1,2}(?:-\d{1,2})?|\d{1,2}\s*\.\s*\d{1,2}\s*\.(?:\s*\d{4})?"
    r"|\d{1,2}\s*/\s*\d{4}|(?<!\d)(?:19|20)\d{2}(?!\d)"
    rf"|\d{{1,2}}\s*\.?\s*(?:{_MONTH_ALT})(?![a-z])"
)
# a standalone value-like number of the quote (not a time, not one side of
# "120/80", not glued to letters before it: "HbA1c")
_VALUE_NUMBER = re.compile(r"(?<![\w.,:/])(?<!\d-)\d+(?:[.,]\d+)?(?!\d|[.,]\d|[:/]\d)")


def _word_re(token: str) -> str:
    if len(token) >= STEM_MIN_WORD and token.isalpha():
        stem = token[: max(STEM_MIN, len(token) - STEM_DROP)]
        return rf"(?<![^\W_]){re.escape(stem)}[^\W_]*"
    return rf"(?<![^\W_]){re.escape(token)}(?![^\W_])"


def _name_in(name: str, span_f: str) -> bool:
    tokens = _WORD.findall(fold(name))
    return bool(tokens) and all(re.search(_word_re(t), span_f) for t in tokens)


def _names_of(item: dict, row: dict | None) -> list[str]:
    names = [item["name_as_said"]]
    if row:
        names += [row["code"], *(row.get("aliases") or []), *(row.get("said_aliases") or [])]
        names += [row[k] for k in ("name_sk", "name_en") if row.get(k)]
    return names


def _unit_in(unit: str, span: str) -> bool:
    norm = unit.lower().replace("µ", "u").replace("μ", "u").replace(" ", "")
    if not norm:
        return False
    pattern = r"\s*".join(re.escape(c) for c in norm)
    hay = span.lower().replace("µ", "u").replace("μ", "u")
    return re.search(rf"(?<![^\W\d_]){pattern}(?![^\W\d_])", hay) is not None


def _check_consistency(
    out: TidiedItem,
    item: dict,
    row: dict | None,
    span: str,
    span_f: str,
    *,
    part: tuple[dict, tuple[float, ...]] | None = None,
    ctx: TidyContext | None = None,
):
    names = _names_of(item, row)  # the name as said ("krvný tlak") names both parts
    named = any(_name_in(n, span_f) for n in names)
    if not named and not _may_go_unnamed(out, row, span, span_f, ctx):
        raise _need("name_unrecognised", "said_span")
    value_raw = item.get("value_as_said")
    if out.value_num is not None and value_raw:
        _, rest = _split_comparator(value_raw)
        said_value = _to_float(_NUMBER.search(rest).group())
        in_digits = any(_to_float(m.group()) == said_value for m in _NUMBER.finditer(span))
        if not in_digits and not _value_words_in(value_raw, span_f):
            raise _need("value_not_in_quote", "said_span")
        unit = out.text.get("unit_as_said")
        if unit and not _unit_in(unit, span):
            raise _need("unit_missing", "said_span")
        siblings = part[1] if part is not None else ()
        if _other_values(item, names, unit, span, said_value, siblings):
            raise _need("several_values", "said_span")
    elif out.value_text and value_raw and not _value_words_in(value_raw, span_f):
        raise _need("value_not_in_quote", "said_span")
    if not named:
        out.flags.append("name_not_in_quote")


OTHER_NAME_MIN = 3  # a shorter alias ("K", "Na") is also an everyday word


def _may_go_unnamed(
    out: TidiedItem, row: dict | None, span: str, span_f: str, ctx: TidyContext | None
) -> bool:
    """A value said without its noun ("dnes som vážil 97 kg", #1560): a lab /
    vital item under an exactly matched code, a number, and (for a code with a
    unit) the unit SAID in the quote, never an inferred one. And the quote
    must not name another code. The value / unit checks that follow still
    apply."""
    if row is None or ctx is None or out.kind not in LAB_SIDE_KINDS:
        return False
    if out.code_status != "matched" or out.value_num is None:
        return False
    if row.get("unit_canonical"):
        unit = out.text.get("unit_as_said")
        if out.unit_source == "inferred" or not unit or not _unit_in(unit, span):
            return False
    return not _names_other_code(row, span_f, ctx)


def _names_other_code(row: dict, span_f: str, ctx: TidyContext) -> bool:
    """The quote holds a name of a lab-side code other than ``row`` (its code,
    a printed alias, a said name; vocabulary data only). Names shorter than
    ``OTHER_NAME_MIN`` letters are not looked for."""
    for key, other in (*ctx.vocab.by_alias.items(), *ctx.said.items()):
        if other["code"] == row["code"] or len(key) < OTHER_NAME_MIN:
            continue
        if _name_in(key, span_f):
            return True
    return False


def _value_words_in(value: str, span_f: str) -> bool:
    words = _WORD.findall(fold(value))
    if not words:
        return False
    pattern = r"\W+".join(re.escape(w) for w in words)
    return re.search(rf"(?<![^\W_]){pattern}(?![^\W_])", span_f) is not None


def _other_values(
    item: dict,
    names: list[str],
    unit: str | None,
    span: str,
    value: float,
    siblings: tuple[float, ...] = (),
) -> bool:
    """The quote holds another standalone number next to the value (after the
    date, the unit, the name and its aliases are blanked): two values in one
    quote. ``siblings`` are the other numbers of the same composite reading
    ("128 / 82"), never a second value."""
    hay = fold(span)
    if unit and any(ch.isdigit() for ch in unit):  # "10^9/l"
        hay = hay.replace(fold(unit), " ")
    when = item.get("when_as_said")
    if when:
        hay = hay.replace(fold(when), " ")
    hay = _DATE_SHAPES.sub(" ", hay)
    for n in sorted({fold(x) for x in names if x}, key=len, reverse=True):
        if any(ch.isdigit() for ch in n):
            hay = re.sub(rf"(?<![^\W_]){re.escape(n)}(?![^\W_])", " ", hay)
    others = {_to_float(m.group()) for m in _VALUE_NUMBER.finditer(hay)} - {value, *siblings}
    return bool(others)


# ── a person's correction (the confirmation card, #1562) ────────────────────

CORRECTION_DATE_MAX = len("YYYY-MM-DD")


def tidy_correction(
    *,
    kind: str,
    code_row: dict | None,
    value: str | None,
    unit: str | None,
    when_iso: str | None,
    ctx: TidyContext,
) -> TidiedItem:
    """The value (with its unit) and / or the date a person corrects on the
    dashboard, through the SAME rules as a save: sanitised, the refusal shapes,
    ``_apply_value`` (a comparator, one number, the unit converted to the
    code's canonical one, the plausible range) and ``_resolve_date`` (an ISO
    day or month, never ahead, never the birth date). There is no quote check:
    the person types the value, nobody reports it. Only the fields given are
    set; nothing else is read. ``outcome`` tidied, else needs_info / refused /
    invalid with ``reason`` and ``field`` (the input name)."""
    out = TidiedItem(external_id=None, outcome=OUTCOME_TIDIED, kind=kind)
    try:
        if kind not in KINDS:
            raise _Stop(OUTCOME_INVALID, "invalid_value", "kind")
        clean: dict[str, str] = {}
        limits = {"value_as_said": SHORT_FIELD_MAX, "unit_as_said": SHORT_FIELD_MAX,
                  "when_iso": CORRECTION_DATE_MAX}  # fmt: skip
        for name, raw in (("value_as_said", value), ("unit_as_said", unit), ("when_iso", when_iso)):
            if raw is None:
                continue
            if not isinstance(raw, str):
                raise _Stop(OUTCOME_INVALID, "invalid_value", name)
            text = sanitize_text(raw)
            if not text:
                continue
            if len(text) > limits[name]:
                raise _Stop(OUTCOME_INVALID, "too_long", name)
            if code := refusal_code(text):
                raise _Stop(OUTCOME_REFUSED, code, name)
            clean[name] = text
        if "value_as_said" not in clean and "when_iso" not in clean:
            raise _Stop(OUTCOME_INVALID, "missing_field", "value_as_said")
        if "unit_as_said" in clean and "value_as_said" not in clean:
            raise _Stop(OUTCOME_INVALID, "missing_field", "value_as_said")
        if "value_as_said" in clean:
            _apply_value(out, clean, code_row)
        if "when_iso" in clean:
            eff, precision, _source = _resolve_date(None, clean["when_iso"], ctx)
            out.effective_date, out.date_precision = eff, precision
    except _Stop as stop:
        return _stopped(None, None, stop)
    out.text = {}
    return out

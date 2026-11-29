"""Fact verifications and corrections journaled into the curated sidecar (#1052).

Maintainer decision "option A": a person's review of a fact (``verify_fact``,
``unverify_fact``, ``correct_fact``) is also written into the Drive sidecar
of the fact's source document, so Drive stays the complete record and a
re-index from an empty DB restores the reviews.

**Format.** One front-matter line of the sidecar, key ``fact_review``, value a
compact JSON list (no spaces; a ``#`` inside a string is written as
``\\u0023`` so no front-matter reader can take it for a comment), at most one
entry per fact::

    fact_review: [{"fact_id":"<fhir_id>","code":"HGB","day":"2027-03-05",
                   "action":"corrected","value_num":12.5,"unit":"g/dl",
                   "at":"2027-03-07T10:00:00Z","by":"3f9a0c1d2e4b"}]

* ``fact_id``: the fact's stable ``fhir_id`` (the match key);
* ``code`` / ``day``: the fact's code and its day as the extractor dated it
  (the fallback match key; a later correction keeps the first ``day``);
* ``family``: the writer family of the row (``rule`` | ``llm-lab`` |
  ``llm-clinical``); a fallback match never crosses families;
* ``action``: ``verified`` | ``unverified`` | ``corrected``;
* ``value_num`` or ``value_text`` and ``unit``: for ``verified`` /
  ``unverified`` the value the person saw (a verification is restored only
  onto a row that still holds it, :func:`holds_value`); for ``corrected`` the
  corrected STATE, plus ``occurred_at`` only when the date was corrected;
* ``at``: UTC time of the review (newer wins in a conflict);
* ``by``: a keyed caller hash prefix (``secrets_keys.caller_email_hash``) or
  the credential kind (``operator``, ``patient``, ``local``), never an e-mail.

Never a patient name, an evidence quote, a note or a reason. Every other byte
of the sidecar stays as it is (the body and every other front-matter line):
only that one line is added or replaced, checked before the write.

This module is the only holder of the edit. Its only Drive write is
``ops.update_text`` on the sidecar (``drive_ops``: read back, never retried,
refuses anything but a text state file); ``contract_writes()`` is held by the
caller (``tools.curated``), exactly like the #919 confirm-review. Pure apart
from the two ``ops`` calls in :func:`write`.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date

from oncofiles.curated.runner import _split_sidecar

JOURNAL_KEY = "fact_review"
ACTIONS = ("verified", "unverified", "corrected")
# writer families (``database._facts``): the rule parsers first, then the LLM ones
FAMILIES = ("rule", "llm-lab", "llm-clinical")
MAX_ENTRIES = 400  # per sidecar; beyond it the write is refused (journal_full)

_LINE_RE = re.compile(rf"^{JOURNAL_KEY}:[ \t]*(.*?)[ \t]*$", re.M)
_FACT_ID_RE = re.compile(r"^[0-9A-Za-z-]{8,64}$")
_CODE_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,40}$")
_BY_RE = re.compile(r"^[A-Za-z0-9_-]{1,24}$")
_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_TEXT_MAX = 120
_UNIT_MAX = 24


class JournalRefusedError(Exception):
    """The sidecar cannot take the journal; ``code`` says why. Nothing was written."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# ── entries ──────────────────────────────────────────────────────────────


def _iso_day(value) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return date.fromisoformat(value.strip()[:10]).isoformat()
    except ValueError:
        return None


def _plain(value, limit: int) -> str | None:
    """A short single-line printable string, or None (also for an e-mail-like text)."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > limit or "@" in value:
        return None
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        return None
    return value


def normalise_at(value) -> str | None:
    """``YYYY-MM-DDTHH:MM:SSZ`` from an ISO instant (``T`` or space, optional
    ``Z``/fraction), or None."""
    if not isinstance(value, str):
        return None
    v = value.strip().replace(" ", "T")
    if len(v) >= 19 and _AT_RE.match(v[:19] + "Z"):
        return v[:19] + "Z"
    return None


def by_of(agent_user: str | None) -> str:
    """The ``by`` field: a keyed hash prefix or the credential kind, never an e-mail."""
    agent = (agent_user or "").strip()
    kind, _, rest = agent.partition(":")
    if kind == "user":  # "user:<keyed hash>" (or "user:unkeyed" without a key)
        token = re.sub(r"[^0-9a-f]", "", rest.lower())[:12] if rest != "unkeyed" else ""
        return token or "unkeyed"
    if kind == "mcp-bearer" and rest in ("operator", "patient"):
        return rest
    if kind == "journal" and _BY_RE.match(rest or ""):
        return rest
    return "local" if agent in ("", "local") else "unknown"


def family_of(extracted_by: str | None) -> str:
    """The writer family of a fact row: ``llm-lab`` | ``llm-clinical`` | ``rule``
    (rule parsers, manual rows and everything else that no LLM family wrote)."""
    eb = str(extracted_by or "")
    for fam in FAMILIES[1:]:
        if eb.startswith(fam):
            return fam
    return "rule"


def _value_fields(raw: dict, out: dict) -> bool:
    """Copy ``value_num`` / ``value_text`` / ``unit`` of ``raw`` into ``out``;
    False when a present value does not validate."""
    num, text = raw.get("value_num"), raw.get("value_text")
    if isinstance(num, bool):
        num = None
    if isinstance(num, int | float):
        out["value_num"] = float(num)
    elif text is not None:
        text = _plain(text, _TEXT_MAX)
        if text is None:
            return False
        out["value_text"] = text
    if raw.get("unit") is not None:
        unit = _plain(raw.get("unit"), _UNIT_MAX)
        if unit is None:
            return False
        out["unit"] = unit
    return True


def clean_entry(raw) -> dict | None:
    """A validated entry (only known keys, safe values), or None."""
    if not isinstance(raw, dict):
        return None
    fact_id = raw.get("fact_id")
    action = raw.get("action")
    at = normalise_at(raw.get("at"))
    by = raw.get("by")
    if not (isinstance(fact_id, str) and _FACT_ID_RE.match(fact_id)):
        return None
    if action not in ACTIONS or at is None or not (isinstance(by, str) and _BY_RE.match(by)):
        return None
    out: dict = {"fact_id": fact_id}
    code = raw.get("code")
    out["code"] = code if isinstance(code, str) and _CODE_RE.match(code) else None
    out["day"] = _iso_day(raw.get("day"))
    out["family"] = raw.get("family") if raw.get("family") in FAMILIES else "rule"
    out["action"] = action
    if not _value_fields(raw, out):
        return None
    if action == "corrected":
        if raw.get("occurred_at") is not None:
            occurred = raw.get("occurred_at")
            if _iso_day(occurred) is None or not isinstance(occurred, str) or len(occurred) > 25:
                return None
            out["occurred_at"] = occurred.strip()
        if not ({"value_num", "value_text", "unit", "occurred_at"} & set(out)):
            return None  # a correction that restores nothing
    out["at"] = at
    out["by"] = by
    return out


def make_entry(action: str, fact: dict, *, fact_id: str | None, day: str | None, at: str,
               by: str) -> dict | None:  # fmt: skip
    """The journal entry for a review just made on ``fact`` (the row after the
    change). ``day``: the fact's day as the extractor dated it (the old row's
    day for a correction). Every entry carries the value and unit the person
    saw (a correction: the corrected ones) and the writer family. None when
    the entry would not validate."""
    raw: dict = {"fact_id": fact_id, "code": fact.get("code"), "day": day, "action": action,
                 "family": family_of(fact.get("extracted_by")), "at": at, "by": by}  # fmt: skip
    if fact.get("value_num") is not None:
        raw["value_num"] = fact["value_num"]
    elif fact.get("value_text") is not None:
        raw["value_text"] = fact["value_text"]
    if fact.get("unit") is not None:
        raw["unit"] = fact["unit"]
    if action == "corrected":
        try:
            meta = json.loads(fact.get("metadata_json") or "{}")
        except (TypeError, ValueError):
            meta = {}
        if isinstance(meta, dict) and meta.get("date_source") == "corrected":
            raw["occurred_at"] = fact.get("occurred_at")
    return clean_entry(raw)


def unit_key(unit: str | None) -> str:
    """The facts model's unit comparison key (``_verification._unit_key``)."""
    return (unit or "").lower().replace("µ", "u").replace("μ", "u").replace(" ", "")


def holds_value(row: dict, entry: dict) -> bool:
    """Does ``row`` still hold the value (and unit) the entry was made on?

    Numbers compare at six decimals, texts stripped and case-folded, units by
    the facts model's unit key. An entry without a value matches a row without
    one. A verification is restored only onto the very value a person checked.
    """
    if "value_num" in entry:
        num = row.get("value_num")
        if num is None or round(float(num), 6) != round(float(entry["value_num"]), 6):
            return False
    elif "value_text" in entry:
        text = row.get("value_text")
        if text is None or str(text).strip().casefold() != entry["value_text"].casefold():
            return False
    elif row.get("value_num") is not None or (row.get("value_text") or "").strip():
        return False
    return "unit" not in entry or unit_key(row.get("unit")) == unit_key(entry["unit"])


def same_review(a: dict | None, b: dict | None) -> bool:
    """Same action, time and value (the backfill's idempotence check)."""
    if not a or not b:
        return False
    keys = ("action", "at", "value_num", "value_text", "unit", "occurred_at")
    return all(a.get(k) == b.get(k) for k in keys)


def merge(entries: list[dict], new: dict) -> list[dict]:
    """``entries`` with ``new`` applied: one entry per fact, the newer ``at``
    wins (a tie goes to ``new``), and an existing ``day`` is kept."""
    out: list[dict] = []
    placed = False
    for e in entries:
        if e["fact_id"] != new["fact_id"]:
            out.append(e)
            continue
        placed = True
        if new["at"] >= e["at"]:
            merged = dict(new)
            if e.get("day"):
                merged["day"] = e["day"]
            if e.get("code") and not merged.get("code"):
                merged["code"] = e["code"]
            out.append(merged)
        else:
            out.append(e)
    if not placed:
        out.append(dict(new))
    return out


def merge_all(entries: list[dict], news) -> list[dict]:
    for n in news:
        c = clean_entry(n)
        if c is not None:
            entries = merge(entries, c)
    return entries


def latest_by_fact(entries) -> dict[str, dict]:
    """fact_id → the newest valid entry of ``entries`` (any order)."""
    return {e["fact_id"]: e for e in merge_all([], entries)}


# ── the sidecar line ─────────────────────────────────────────────────────


def serialize(entries: list[dict]) -> str:
    """Compact, ASCII-only JSON; ``#`` escaped so a reader never sees a comment."""
    text = json.dumps(entries, ensure_ascii=True, separators=(",", ":"), sort_keys=False)
    return text.replace("#", "\\u0023")


def _entries_of_front(front: str) -> list[dict]:
    m = _LINE_RE.search(front)
    if not m:
        return []
    try:
        raw = json.loads(m.group(1))
    except ValueError:
        raise JournalRefusedError("journal_unreadable") from None
    if not isinstance(raw, list):
        raise JournalRefusedError("journal_unreadable")
    return merge_all([], raw)


def read_journal(sidecar_text: str) -> tuple[list[dict], bool]:
    """``(valid entries, unreadable)`` of a sidecar: ``unreadable`` is True when
    a ``fact_review:`` line exists but is not a JSON list (a hand edit); the
    caller counts it (``journal_unreadable``), never ignores it silently."""
    parts = _split_sidecar(sidecar_text or "")
    if parts is None:
        return [], False
    try:
        return _entries_of_front(parts[0]), False
    except JournalRefusedError:
        return [], True


def entries_of(sidecar_text: str) -> list[dict]:
    """The valid journal entries of a sidecar ([] without front matter or key,
    and for an unreadable line: use :func:`read_journal` to tell them apart)."""
    return read_journal(sidecar_text)[0]


def _set_line(front: str, value: str) -> str:
    line = f"{JOURNAL_KEY}: {value}"
    if _LINE_RE.search(front):
        return _LINE_RE.sub(lambda _m: line, front, count=1)
    return f"{front}\n{line}"


def with_entries(sidecar_text: str, news) -> str | None:
    """The sidecar with ``news`` merged into its journal, or None when nothing
    changes. Raises ``JournalRefusedError`` (``no_front_matter``,
    ``journal_unreadable``, ``journal_full``, ``edit_check_failed``)."""
    parts = _split_sidecar(sidecar_text)
    if parts is None:
        raise JournalRefusedError("no_front_matter")
    front, rest = parts
    current = _entries_of_front(front)
    merged = merge_all(current, news)
    if merged == current:
        return None
    if len(merged) > MAX_ENTRIES:
        raise JournalRefusedError("journal_full")
    new_front = _set_line(front, serialize(merged))
    new_text = f"---\n{new_front}\n---{rest}"
    # the edit check: the body byte for byte, every other front line unchanged,
    # and the journal reads back as exactly the merged list
    check = _split_sidecar(new_text)
    if check is None or check[1] != rest or _strip_line(check[0]) != _strip_line(front):
        raise JournalRefusedError("edit_check_failed")
    if _entries_of_front(check[0]) != merged:
        raise JournalRefusedError("edit_check_failed")
    return new_text


def _strip_line(front: str) -> str:
    return "\n".join(ln for ln in front.split("\n") if not _LINE_RE.match(ln))


def carry(old_text: str, new_text: str) -> str:
    """``new_text`` (a re-OCR rewrite or a restored backup of the same sidecar)
    with the journal of ``old_text`` merged in, so a rewrite never drops a
    person's reviews. Unchanged when the old text has no journal, or when the
    new text has no front matter or cannot take it (the DB keeps the reviews;
    the backfill can journal them again)."""
    old = entries_of(old_text)
    if not old:
        return new_text
    try:
        out = with_entries(new_text, old)
    except JournalRefusedError:
        return new_text
    return new_text if out is None else out


def content_sha(raw: bytes) -> str:
    """sha256 of a sidecar WITHOUT its journal line (#678 re-read keys).

    A journal write must not void a verify-only re-read of the same text: the
    re-read is keyed to the sidecar sha. For a sidecar without a journal line
    this is exactly ``sha256(raw)``, so no stored key changes."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return hashlib.sha256(raw).hexdigest()
    parts = _split_sidecar(text)
    if parts is None or not _LINE_RE.search(parts[0]):
        return hashlib.sha256(raw).hexdigest()
    front = _strip_line(parts[0])
    return hashlib.sha256(f"---\n{front}\n---{parts[1]}".encode()).hexdigest()


# ── the write ────────────────────────────────────────────────────────────


def write(ops, sidecar_id: str, entries) -> str:
    """Read the sidecar, merge ``entries`` into its journal, write it once.

    ``ops`` is a ``drive_ops.DriveOps`` inside ``contract_writes()`` (held by
    the caller). Returns ``"written"`` or ``"unchanged"``; raises
    ``JournalRefusedError`` as :func:`with_entries` (plus ``sidecar_unreadable``),
    and any Drive error propagates (the caller keeps the outbox row pending).
    """
    try:
        text = ops.download(sidecar_id).decode("utf-8")
    except UnicodeDecodeError:
        # re-encoding a replaced text would change bytes of the sidecar
        raise JournalRefusedError("sidecar_unreadable") from None
    new_text = with_entries(text, entries)
    if new_text is None:
        return "unchanged"
    ops.update_text(sidecar_id, new_text)
    return "written"

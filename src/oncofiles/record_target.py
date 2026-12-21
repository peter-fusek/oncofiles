"""Record targeting: which record an assistant's write lands in (#1557 section 2).

A caregiver may hold several records (their own, a parent's, a child's). A
write tool must never guess: a value about the caregiver must not land in a
relative's record because that record happened to be the stored selection.
This module is the ONE write-target rule for the upcoming health-facts tools.

Rule (``decide``, pure):

* implicit only when the account has exactly one record AND that record is
  ``self`` (``record_ref`` absent; ``about`` absent or ``self``);
* ``about`` without ``record_ref`` resolves when exactly ONE of the account's
  records has that ``subject_kind`` (the person said whose record it is,
  e.g. "my record"); several of that kind need ``record_ref``;
* otherwise ``record_ref`` (the record's ``public_ref``, or the slug of one of
  the account's OWN records) plus ``about`` (self | cared_for | child) equal
  to the record's ``subject_kind`` is required;
* else a needs-info refusal: ``record_required`` (no / unknown / foreign
  ``record_ref``, or ``about`` missing), ``record_mismatch`` (``about``
  differs from the record's ``subject_kind``), ``subject_unknown`` (the
  record's ``subject_kind`` is still ``unknown``: the owner sets it in the
  dashboard first). Each carries the dashboard link, the account's own
  records (``record_ref``, ``label``, ``about``; never a name, slug or id)
  and a ``hint``, so the assistant can ask the person and call again.

Who may write (``caller_records``):

* an MCP OAuth caller bound to a Google account: the records whose
  ``caregiver_email`` matches that account. Read-only grants (#1173 viewers)
  are never records of the account; an admin gets no bypass (only records
  the admin is a caregiver of);
* stdio (the local single-user server): every active record;
* everything else (the static operator bearer, ``onco_`` patient tokens,
  builder keys, an unbound OAuth token, no token): ``write_not_allowed``.

``patient_selection`` (the stored ``select_patient`` choice) is NEVER read
here. An unknown and a foreign ``record_ref`` give the same answer, so the
reference is no existence oracle. Agent-facing output carries ``public_ref``
and ``record_label`` only, never the patient's name (unless the owner chose
it as the label).
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field
from typing import Any

SUBJECT_KINDS: tuple[str, ...] = ("self", "cared_for", "child", "unknown")
ABOUT_VALUES: tuple[str, ...] = ("self", "cared_for", "child")

PUBLIC_REF_PREFIX = "rec_"
PUBLIC_REF_LEN = 10
PUBLIC_REF_ALPHABET = "0123456789abcdefghjkmnpqrstvwxyz"  # Crockford base32, lowercase
_PUBLIC_REF_RE = re.compile(r"rec_[0-9abcdefghjkmnpqrstvwxyz]{10}")

RECORD_LABEL_MAX = 40


# The label a record shows when its owner set none (sk, en): the labels of
# the ``subject_kind`` vocab domain (maintainer decision 2026-12-21), never a
# copy. A default label never holds the patient's name.
def _vocab_labels() -> dict[str, tuple[str, str]]:
    from oncofiles.vocab import _LABELS

    return dict(_LABELS["subject_kind"])


DEFAULT_LABELS: dict[str, tuple[str, str]] = _vocab_labels()

# Refusal codes (all in mcp_errors.REASONS).
RECORD_REQUIRED = "record_required"
RECORD_MISMATCH = "record_mismatch"
SUBJECT_UNKNOWN = "subject_unknown"
WRITE_NOT_ALLOWED = "write_not_allowed"
INVALID_INPUT = "invalid_input"
REFUSAL_CODES: tuple[str, ...] = (
    RECORD_REQUIRED,
    RECORD_MISMATCH,
    SUBJECT_UNKNOWN,
    WRITE_NOT_ALLOWED,
    INVALID_INPUT,
)

# Auth methods (persistent_oauth.caller_auth_method) that may write.
WRITE_AUTH_METHODS = frozenset({"oauth", "stdio"})


def new_public_ref() -> str:
    """A fresh random ``rec_`` reference (about 50 bits, no meaning)."""
    return PUBLIC_REF_PREFIX + "".join(
        secrets.choice(PUBLIC_REF_ALPHABET) for _ in range(PUBLIC_REF_LEN)
    )


def normalize_public_ref(value: object) -> str | None:
    """The canonical (lowercase) form of a well-formed reference, else None.

    Crockford reading rules: ``o`` reads as 0, ``i`` / ``l`` as 1.
    """
    if not isinstance(value, str):
        return None
    raw = value.strip().lower()
    if not raw.startswith(PUBLIC_REF_PREFIX):
        return None
    body = raw[len(PUBLIC_REF_PREFIX) :].translate(str.maketrans("oil", "011"))
    ref = PUBLIC_REF_PREFIX + body
    return ref if _PUBLIC_REF_RE.fullmatch(ref) else None


def subject_kind_error(value: object) -> str | None:
    """None for a valid ``subject_kind``, else ``invalid_input``."""
    return None if isinstance(value, str) and value in SUBJECT_KINDS else INVALID_INPUT


def clean_record_label(value: object) -> tuple[str | None, str | None]:
    """``(label, None)`` for a valid label ('' clears it), else ``(None, code)``.

    At most ``RECORD_LABEL_MAX`` characters, no control characters.
    """
    if value is None:
        return "", None
    if not isinstance(value, str):
        return None, INVALID_INPUT
    label = " ".join(value.split())
    if len(label) > RECORD_LABEL_MAX or any(ord(c) < 32 or ord(c) == 127 for c in label):
        return None, INVALID_INPUT
    return label, None


def effective_label(subject_kind: str, record_label: str | None, lang: str = "en") -> str:
    """The owner's label, else the default label of ``subject_kind``.

    ``lang`` is the record's ``preferred_lang``: ``sk`` gives the Slovak
    label, anything else the English one.
    """
    if record_label and record_label.strip():
        return record_label.strip()
    sk, en = DEFAULT_LABELS.get(subject_kind, DEFAULT_LABELS["unknown"])
    return sk if lang == "sk" else en


def account_labels(patients) -> dict[str, str]:
    """``{patient_id: effective label}`` over ONE account's records.

    Records that share the same default label get " 2", " 3", … in
    ``created_at`` order (the oldest keeps the plain label). A label the owner
    set is never changed.
    """
    out: dict[str, str] = {}
    groups: dict[str, list] = {}
    for p in patients:
        if p.record_label and p.record_label.strip():
            out[p.patient_id] = p.record_label.strip()
            continue
        base = effective_label(p.subject_kind, None, p.preferred_lang)
        groups.setdefault(base, []).append(p)
    for base, members in groups.items():
        members.sort(key=lambda p: (p.created_at is None, p.created_at or 0, p.patient_id))
        for i, p in enumerate(members):
            out[p.patient_id] = base if i == 0 else f"{base} {i + 1}"
    return out


def dashboard_link() -> str:
    from oncofiles import config

    return f"{config.EN_SITE_URL}/dashboard"


@dataclass(frozen=True)
class Record:
    """One record of the calling account, as the rule needs it."""

    patient_id: str
    subject_kind: str
    public_ref: str
    record_label: str  # effective (owner's label or the subject_kind default)
    # The record's slug, only to match a ``record_ref`` an assistant took from
    # list_patients; never shown to an assistant.
    slug: str = field(default="", repr=False, compare=False)

    def agent_view(self) -> dict[str, str]:
        """One entry of a refusal's ``records`` list: never the id, slug or name."""
        return {
            "record_ref": self.public_ref,
            "label": self.record_label,
            "about": self.subject_kind,
        }


@dataclass(frozen=True)
class Target:
    patient_id: str
    public_ref: str
    record_label: str

    def agent_view(self) -> dict[str, str]:
        """What an assistant may see: never the patient id or name."""
        return {"record_ref": self.public_ref, "record_label": self.record_label}


NEEDS_INFO_CODES: tuple[str, ...] = (RECORD_REQUIRED, RECORD_MISMATCH, SUBJECT_UNKNOWN)
RECORD_HINT = "Ask the person which record, then call again with record_ref and about."


@dataclass(frozen=True)
class Refusal:
    reason: str
    # The caller's own records (agent views), set on a needs-info refusal.
    records: tuple[dict[str, str], ...] = field(default=(), compare=False)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"error": self.reason}
        if self.reason in NEEDS_INFO_CODES:
            out["dashboard_url"] = dashboard_link()
            out["records"] = [dict(r) for r in self.records]
            out["hint"] = RECORD_HINT
        return out


def with_records(refusal: Refusal, records) -> Refusal:
    """``refusal`` carrying the agent views of ``records`` (needs-info codes only)."""
    if refusal.reason not in NEEDS_INFO_CODES:
        return refusal
    return Refusal(refusal.reason, tuple(r.agent_view() for r in records))


def find_record(records, record_ref: object) -> Record | None:
    """The caller's own record a ``record_ref`` names: its ``public_ref``, else
    the slug of one of THESE records. Only the caller's own records are
    searched, so an unknown and a foreign reference (slug or ref) both give
    None."""
    if not isinstance(record_ref, str) or not record_ref.strip():
        return None
    ref = normalize_public_ref(record_ref)
    if ref is not None:
        return next((r for r in records if r.public_ref == ref), None)
    slug = record_ref.strip().lower()
    return next((r for r in records if r.slug and r.slug.lower() == slug), None)


def decide(
    records: list[Record] | tuple[Record, ...],
    *,
    record_ref: str | None = None,
    about: str | None = None,
) -> Target | Refusal:
    """The write rule over the account's own records (pure, no I/O)."""
    out = _decide(records, record_ref=record_ref, about=about)
    return with_records(out, records) if isinstance(out, Refusal) else out


def _decide(records, *, record_ref, about) -> Target | Refusal:
    if about is not None and about not in ABOUT_VALUES:
        return Refusal(INVALID_INPUT)
    if record_ref is None or (isinstance(record_ref, str) and not record_ref.strip()):
        if len(records) == 1:
            only = records[0]
            if only.subject_kind == "self":
                if about in (None, "self"):
                    return Target(only.patient_id, only.public_ref, only.record_label)
                return Refusal(RECORD_MISMATCH)
            if only.subject_kind == "unknown":
                return Refusal(SUBJECT_UNKNOWN)
        if about is not None:
            # the person said whose record it is: one record of that kind resolves
            kind = [r for r in records if r.subject_kind == about]
            if len(kind) == 1:
                r = kind[0]
                return Target(r.patient_id, r.public_ref, r.record_label)
            if len(records) == 1:
                return Refusal(RECORD_MISMATCH)
        return Refusal(RECORD_REQUIRED)
    record = find_record(records, record_ref)
    if record is None:
        # unknown and foreign references answer the same (no oracle)
        return Refusal(RECORD_REQUIRED)
    if record.subject_kind == "unknown":
        return Refusal(SUBJECT_UNKNOWN)
    if about is None:
        return Refusal(RECORD_REQUIRED)
    if about != record.subject_kind:
        return Refusal(RECORD_MISMATCH)
    return Target(record.patient_id, record.public_ref, record.record_label)


@dataclass(frozen=True)
class Caller:
    """The verified caller of a write: its auth method and bound account."""

    auth_method: str
    email: str = ""

    @classmethod
    def from_context(cls, transport: str = "") -> Caller:
        from oncofiles import persistent_oauth as po

        method = po.caller_auth_method(transport)
        if po.builder_key_for_caller() is not None:
            method = "builder_key"
        return cls(auth_method=method, email=po._verified_caller_email.get() or "")


async def caller_records(db: Any, caller: Caller) -> list[Record] | Refusal:
    """The records the caller may write to (own records only, never viewed ones)."""
    from oncofiles.persistent_oauth import _email_matches_caregiver

    if caller.auth_method not in WRITE_AUTH_METHODS:
        return Refusal(WRITE_NOT_ALLOWED)
    if caller.auth_method == "oauth" and not caller.email.strip():
        return Refusal(WRITE_NOT_ALLOWED)  # an unbound OAuth token owns nothing
    patients = await db.list_patients(active_only=True)
    if caller.auth_method == "oauth":
        patients = [
            p for p in patients if _email_matches_caregiver(caller.email, p.caregiver_email)
        ]
    labels = account_labels(patients)
    records: list[Record] = []
    for p in patients:  # sequential: one DB connection
        ref = p.public_ref or await db.ensure_public_ref(p.patient_id)
        records.append(
            Record(
                patient_id=p.patient_id,
                subject_kind=p.subject_kind,
                public_ref=ref,
                record_label=labels[p.patient_id],
                slug=p.slug or "",
            )
        )
    return records


async def resolve_write_target(
    db: Any,
    *,
    record_ref: str | None = None,
    about: str | None = None,
    caller: Caller | None = None,
    transport: str = "",
) -> Target | Refusal:
    """Resolve the record a write goes to, or a refusal (see the module docstring)."""
    who = caller or Caller.from_context(transport)
    records = await caller_records(db, who)
    if isinstance(records, Refusal):
        return records
    return decide(records, record_ref=record_ref, about=about)

"""Read-time ranking of imaging rows per examination (#1104). Nothing is
stored, merged or deleted: like the #802 dedupe, a hidden row is only left out
of a read output and listed with the row shown instead.

Every v13 imaging row (lesion size, imaging finding, conclusion, and the
imaging procedure of an examination) carries ``metadata.examination_key``
(``curated.imaging_exam``) and ``metadata.context``. Rows of one patient whose
keys resolve to the same canonical key (``imaging_exam.canonical_keys``) are
ONE examination. Each row has a source role, from its context and its
document's category:

* ``result``: the examination's own radiology report (an imaging document,
  context ``this_examination``);
* ``quote``: a visit report (or any other document) repeating its findings;
* ``request``: a request (žiadanka, category referral) restating it in its
  epicrisis; ``history``: an anamnesis restating it elsewhere.

Ranking per examination: result > quote > request / history.

* A row of a lower role is hidden only behind its real counterpart in the
  best role present (``quoted_examination`` behind the report, ``history``
  behind a quote): the same code and the same lesion / site (folded label, or
  the same organ + segment + side printed), a site-less finding by its text, a
  conclusion once per examination. A lower row with no counterpart stays.
* Identical rows of DIFFERENT documents of one examination (same code, label,
  organ / segment / side, value and text) collapse into ONE: the first is
  shown and lists the others in ``sources``; the others are hidden as
  ``quote_copy`` (``report_copy`` for two copies of a report), like
  ``fact_labels.group_llm``. Two rows of one document are two printed items.
* Verification wins over role: a ``verified`` / ``corrected`` row is never
  hidden, nor a row better verified than the row shown instead.
* Imaging procedures follow the same roles: a lower-role procedure of an
  examination is hidden behind the best one, copies of one role collapse.

``examination_id`` is derived from the canonical key, so it is stable only
while the set of mentions is: when a more specific mention of the same
examination arrives (a region, or a day for a month-only mention), the
canonical key and with it the ``examination_id`` change. Clients must not
store it as a permanent id; the facts' own ids stay stable.

Pure; the DB rows come from ``db.imaging_exam_rows``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from oncofiles.curated import imaging_exam

RESULT, QUOTE, REQUEST, HISTORY = "result", "quote", "request", "history"
ROLES = (RESULT, QUOTE, REQUEST, HISTORY)
ROLE_RANK = {RESULT: 0, QUOTE: 1, REQUEST: 2, HISTORY: 2}
REPORT_CATEGORIES = frozenset({"imaging"})
REQUEST_CATEGORIES = frozenset({"referral"})
REASON_QUOTED = "quoted_examination"
REASON_HISTORY = "history"
REASON_QUOTE_COPY = "quote_copy"
REASON_REPORT_COPY = "report_copy"
_VERIFICATION_RANK = {"verified": 0, "corrected": 0, "machine": 1, "device": 1, "unverified": 2}


def meta_of(row: dict) -> dict:
    raw = row.get("metadata_json")
    if isinstance(raw, dict):
        return raw
    try:
        meta = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def role_of(context: str | None, category: str | None) -> str:
    """The source role of one row (module docstring)."""
    cat = category or ""
    if cat in REQUEST_CATEGORIES:
        return REQUEST
    if context == "history":
        return HISTORY
    if context == "this_examination" and cat in REPORT_CATEGORIES:
        return RESULT
    return QUOTE


@dataclass
class Member:
    entity: str  # "fact" | "procedure"
    row: dict
    meta: dict
    role: str

    @property
    def rank(self) -> int:
        return ROLE_RANK[self.role]

    @property
    def id(self) -> int:
        return self.row["id"]


@dataclass
class Examination:
    id: str
    key: str
    identity: dict
    members: list[Member] = field(default_factory=list)

    @property
    def best_rank(self) -> int:
        return min(m.rank for m in self.members)

    def roles(self) -> dict[str, list[Member]]:
        out: dict[str, list[Member]] = {r: [] for r in ROLES}
        for m in self.members:
            out[m.role].append(m)
        return out


@dataclass
class Ranking:
    examinations: dict[str, Examination] = field(default_factory=dict)
    # hidden row id -> {"reason", "keep": row id, "examination_id"}
    hidden_facts: dict[int, dict] = field(default_factory=dict)
    hidden_procedures: dict[int, dict] = field(default_factory=dict)
    # shown fact id -> the ids of the identical copies it stands for
    sources: dict[int, list[int]] = field(default_factory=dict)
    fact_member: dict[int, tuple[Examination, Member]] = field(default_factory=dict)
    procedure_member: dict[int, tuple[Examination, Member]] = field(default_factory=dict)

    def fact_info(self, row_id: int) -> dict:
        """Optional keys of one fact row: ``examination_id``, ``source_role``
        and ``context``; empty for a row without an examination."""
        hit = self.fact_member.get(row_id)
        if not hit:
            return {}
        exam, m = hit
        out = {"examination_id": exam.id, "source_role": m.role}
        if m.meta.get("context"):
            out["context"] = m.meta["context"]
        return out

    def procedure_info(self, row_id: int) -> dict:
        hit = self.procedure_member.get(row_id)
        if not hit:
            return {}
        exam, m = hit
        return {"examination_id": exam.id, "source_role": m.role}


def _order(m: Member) -> tuple:
    r = m.row
    return (
        m.rank, _VERIFICATION_RANK.get(r.get("verification"), 3),
        str(r.get("document_date") or ""), r.get("source_document_id") or 0, r["id"],
    )  # fmt: skip


PLACE_KEYS = ("organ", "segment", "side")
CONCLUSION_CODE = "IMAGING_CONCLUSION"
PROTECTED = frozenset({"verified", "corrected"})


def _place(m: Member) -> tuple:
    """Organ, segment and side as printed (folded), from the row's metadata."""
    return tuple(imaging_exam.fold(m.meta.get(k)) for k in PLACE_KEYS)


def _fact_identity(m: Member) -> tuple:
    r = m.row
    value = r.get("value_canonical")
    if value is None:
        value = r.get("value_num")
    return (
        r.get("code"), imaging_exam.fold(r.get("label_original")), _place(m), value,
        imaging_exam.fold(r.get("value_text")),
    )  # fmt: skip


def _vrank(m: Member) -> int:
    return _VERIFICATION_RANK.get(m.row.get("verification"), 3)


def _may_hide(m: Member, keep: Member) -> bool:
    """A person's review is never hidden, nor a row better verified than the
    row shown instead (verified / corrected > machine > unverified)."""
    return m.row.get("verification") not in PROTECTED and _vrank(m) >= _vrank(keep)


def _counterpart(m: Member, b: Member) -> bool:
    """``b`` reports the same thing as ``m``: the same code and the same
    lesion / site (folded label, or the same organ + segment + side printed);
    a site-less finding by its text; a conclusion is one per examination."""
    if m.row.get("code") != b.row.get("code"):
        return False
    if m.row.get("code") == CONCLUSION_CODE:
        return True
    la = imaging_exam.fold(m.row.get("label_original"))
    lb = imaging_exam.fold(b.row.get("label_original"))
    if la or lb:
        if la and la == lb:
            return True
        pa, pb = _place(m), _place(b)
        return any(pa) and pa == pb
    return imaging_exam.fold(m.row.get("value_text")) == imaging_exam.fold(b.row.get("value_text"))


def _identity(meta: dict) -> dict | None:
    ident = meta.get("examination")
    if isinstance(ident, dict) and ident.get("key"):
        parsed = imaging_exam.parse_key(ident["key"])
        if parsed:
            return parsed
    return imaging_exam.parse_key(meta.get("examination_key"))


def rank(patient_id: str, facts: list[dict], procedures: list[dict] = ()) -> Ranking:  # noqa: PLR0912
    """The examinations of one patient and what each read output hides."""
    anchored: list[tuple[str, dict, dict, dict]] = []
    for entity, rows in (("fact", facts), ("procedure", procedures)):
        for r in rows:
            meta = meta_of(r)
            ident = _identity(meta)
            if ident:
                anchored.append((entity, r, meta, ident))
    canon = imaging_exam.canonical_keys(i for *_, i in anchored)
    out = Ranking()
    for entity, r, meta, ident in anchored:
        key = canon[ident["key"]]
        exam = out.examinations.get(key)
        if exam is None:
            exam = out.examinations[key] = Examination(
                id=imaging_exam.examination_id(patient_id, key), key=key,
                identity=imaging_exam.parse_key(key) or ident,
            )  # fmt: skip
        m = Member(entity, r, meta, role_of(meta.get("context"), r.get("document_category")))
        exam.members.append(m)
        target = out.fact_member if entity == "fact" else out.procedure_member
        target[r["id"]] = (exam, m)

    for exam in out.examinations.values():
        best = exam.best_rank
        reason_lower = REASON_QUOTED if best == ROLE_RANK[RESULT] else REASON_HISTORY
        facts_ = sorted((m for m in exam.members if m.entity == "fact"), key=_order)
        best_facts = [m for m in facts_ if m.rank == best]
        shown: list[Member] = []
        for m in facts_:
            if m.rank > best:
                # best_facts is in _order: the first counterpart is the best verified
                keep = next((b for b in best_facts if _counterpart(m, b)), None)
                if keep is not None and _may_hide(m, keep):
                    out.hidden_facts[m.id] = {"reason": reason_lower, "keep": keep.id,
                                              "examination_id": exam.id}  # fmt: skip
                    continue
            shown.append(m)
        first: dict[tuple, Member] = {}
        docs_of: dict[int, set] = {}
        for m in shown:  # identical rows of other documents: one, with sources
            k = (m.rank, _fact_identity(m))
            kept = first.get(k)
            doc = m.row.get("source_document_id")
            if kept is None:
                first[k] = m
                docs_of[m.id] = {doc}
                continue
            if doc is None or doc in docs_of[kept.id] or not _may_hide(m, kept):
                continue  # within one document two rows are two printed items
            reason = REASON_REPORT_COPY if m.role == RESULT else REASON_QUOTE_COPY
            out.hidden_facts[m.id] = {"reason": reason, "keep": kept.id,
                                      "examination_id": exam.id}  # fmt: skip
            out.sources.setdefault(kept.id, []).append(m.id)
            docs_of[kept.id].add(doc)

        procs = sorted((m for m in exam.members if m.entity == "procedure"), key=_order)
        if procs:
            keep_proc = procs[0]
            for m in procs[1:]:
                if not _may_hide(m, keep_proc):
                    continue
                if m.rank > keep_proc.rank:
                    reason = REASON_QUOTED if keep_proc.role == RESULT else REASON_HISTORY
                elif m.role == RESULT:
                    reason = REASON_REPORT_COPY
                else:
                    reason = REASON_QUOTE_COPY
                out.hidden_procedures[m.id] = {"reason": reason, "keep": keep_proc.id,
                                               "examination_id": exam.id}  # fmt: skip
    return out

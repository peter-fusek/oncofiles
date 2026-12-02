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

* A row of a lower role is hidden when a row of the best role present has the
  same code (``quoted_examination`` behind the report, ``history`` behind a
  report or a quote); the shown row is the best-role row with the same label,
  else the first with that code. A lower row with no such counterpart stays.
* Identical rows of one examination that stay (same code, label, value and
  text) collapse into ONE: the first is shown and lists the others in
  ``sources``; the others are hidden as ``quote_copy`` (``report_copy`` for
  two copies of a report), like ``fact_labels.group_llm``.
* Imaging procedures follow the same roles: a lower-role procedure of an
  examination is hidden behind the best one, copies of one role collapse.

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
_VERIFICATION_RANK = {"verified": 0, "corrected": 0, "machine": 1, "unverified": 2}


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


def _fact_identity(m: Member) -> tuple:
    r = m.row
    value = r.get("value_canonical")
    if value is None:
        value = r.get("value_num")
    return (
        r.get("code"), imaging_exam.fold(r.get("label_original")), value,
        imaging_exam.fold(r.get("value_text")),
    )  # fmt: skip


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
                same = [b for b in best_facts if b.row.get("code") == m.row.get("code")]
                if same:
                    label = imaging_exam.fold(m.row.get("label_original"))
                    keep = next(
                        (
                            b
                            for b in same
                            if imaging_exam.fold(b.row.get("label_original")) == label
                        ),
                        same[0],
                    )
                    out.hidden_facts[m.id] = {"reason": reason_lower, "keep": keep.id,
                                              "examination_id": exam.id}  # fmt: skip
                    continue
            shown.append(m)
        first: dict[tuple, Member] = {}
        for m in shown:  # identical rows of one examination: one, with sources
            k = (m.rank, _fact_identity(m))
            kept = first.get(k)
            if kept is None:
                first[k] = m
                continue
            reason = REASON_REPORT_COPY if m.role == RESULT else REASON_QUOTE_COPY
            out.hidden_facts[m.id] = {"reason": reason, "keep": kept.id,
                                      "examination_id": exam.id}  # fmt: skip
            out.sources.setdefault(kept.id, []).append(m.id)

        procs = sorted((m for m in exam.members if m.entity == "procedure"), key=_order)
        if procs:
            keep_proc = procs[0]
            for m in procs[1:]:
                if m.rank > keep_proc.rank:
                    reason = REASON_QUOTED if keep_proc.role == RESULT else REASON_HISTORY
                elif m.role == RESULT:
                    reason = REASON_REPORT_COPY
                else:
                    reason = REASON_QUOTE_COPY
                out.hidden_procedures[m.id] = {"reason": reason, "keep": keep_proc.id,
                                               "examination_id": exam.id}  # fmt: skip
    return out

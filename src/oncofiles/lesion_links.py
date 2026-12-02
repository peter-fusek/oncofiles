"""Lesion identity across imaging examinations (#1102): link, never merge.

Radiologists pick different example lesions on each examination and label
segments differently, so two reports rarely say which lesion is which. This
module proposes links between the measured lesions (``LESION_SIZE`` rows) of
two DIFFERENT examinations of one patient, at read time, over the
examinations of ``imaging_exams.rank`` (only the rows it shows; a hidden
quote is a copy of a shown row). Nothing is merged, stored or deleted here.

* **Machine link** (``rule = machine``): the identity is printed. ALL of
  - the same organ as printed (whitespace / case folded only);
  - the same segment label as printed (whitespace / case folded only);
  - the later lesion's printed previous size (``previous_size_mm``, #1105)
    equals the earlier lesion's size (both in mm);
  - the later lesion's compared examination (``compared_to_date``) matches the
    earlier examination's date at the printed precision, and it is the only
    examination of that modality on that date holding a lesion of the organ;
  - one-to-one: no other lesion on either side matches the same way.
* **Candidate link** (``rule = candidate``, verification ``unverified``,
  reason ``identity_not_printed``): possibly the same lesion. Only for the
  same organ, an equal, overlapping or adjacent segment label (adjacency is
  the small data table below: liver segments 1-8, lung segments per lobe;
  any other organ needs an equal label) and the earlier size within
  ``SIZE_TOLERANCE_MM`` / ``SIZE_TOLERANCE_REL`` of the later lesion's printed
  previous size. A lesion without a printed previous size gets no candidate,
  a printed side that differs blocks every link, a lesion with more than
  ``MAX_CANDIDATES`` candidates towards one examination gets none (when in
  doubt, no candidate), and an unverified row never takes part.
* A person **confirms** or **rejects** a link (``confirm_lesion_link``); the
  decision is stored by ``link_id`` (``lesion_link_reviews``) and wins over
  the rule: a rejected machine link is no link, a confirmed candidate is one.
* ``lesion_track_id``: the connected lesions of machine and confirmed links,
  a UUIDv5 over the patient and the track's earliest member. A track that
  would hold two lesions of one examination gets no id.

Ids are built from a lesion's printed identity (document, its own
examination key, label, organ, segment, side), not from its fact id:
llm-clinical fact ids are minted anew by every re-extraction, while the
printed identity stays, so a person's decision survives a re-extraction. Two
lesions of one document with the same printed identity are left unlinked.
Pure; no I/O.
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from dataclasses import dataclass, field

from oncofiles.curated import imaging_exam

LESION_CODE = "LESION_SIZE"
MACHINE, CANDIDATE = "machine", "candidate"
RULES = (MACHINE, CANDIDATE)
CONFIRMED, REJECTED = "confirmed", "rejected"
DECISIONS = (CONFIRMED, REJECTED)
# status of a link after a person's review: the rule, or the decision
STATUSES = (MACHINE, CANDIDATE, CONFIRMED, REJECTED)
REASON_IDENTITY_NOT_PRINTED = "identity_not_printed"
# match_reason codes
PRINTED_PRIOR_EQUALS_SIZE = "printed_prior_equals_size"
SAME_SEGMENT_LABEL = "same_segment_label"
OVERLAPPING_SEGMENT = "overlapping_segment"
ADJACENT_SEGMENT = "adjacent_segment"
MATCH_REASONS = (PRINTED_PRIOR_EQUALS_SIZE, SAME_SEGMENT_LABEL, OVERLAPPING_SEGMENT,
                 ADJACENT_SEGMENT)  # fmt: skip
# match_confidence buckets
HIGH, MEDIUM, LOW = "high", "medium", "low"
CONFIDENCES = (HIGH, MEDIUM, LOW)
SIZE_TOLERANCE_MM = 3.0
SIZE_TOLERANCE_REL = 0.2
MAX_CANDIDATES = 2
_EPS = 1e-6
_TRUSTED = frozenset({"machine", "verified", "corrected"})
# never change: every link id and track id a client cached would change
LINK_NAMESPACE = uuid.UUID("3a51c6c2-7d0e-4f53-8c11-11020a1e5101")
TRACK_NAMESPACE = uuid.UUID("3a51c6c2-7d0e-4f53-8c11-11020a1e5102")

# ── segment data (anatomy, not layout) ──────────────────────────────────
ORGAN_WORDS = {
    "liver": ("hepar", "pecen", "liver", "jater", "jatr"),
    "lung": ("pluc", "plic", "pulmo", "lung"),
}
# Couinaud liver segments: neighbours (symmetric)
_LIVER_EDGES = ((1, 2), (1, 4), (1, 7), (1, 8), (2, 3), (2, 4), (3, 4), (4, 5), (4, 8),
                (5, 6), (5, 8), (6, 7), (7, 8))  # fmt: skip
LIVER_SEGMENTS = frozenset(range(1, 9))
# lung segments by lobe: segments of one lobe are neighbours
LUNG_LOBES = {
    "right": ({1, 2, 3}, {4, 5}, {6, 7, 8, 9, 10}),
    "left": ({1, 2, 3, 4, 5}, {6, 7, 8, 9, 10}),
}
LUNG_SEGMENTS = frozenset(range(1, 11))
SIDE_WORDS = {
    "right": ("vprav", "prav", "dx", "right", "pravy", "prava"),
    "left": ("vlav", "lav", "sin", "left", "lavy", "lava", "lev"),
}
_ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8,
          "ix": 9, "x": 10}  # fmt: skip
_PREFIX = r"(?:segment|segm|seg|s)\.?\s*"
_ARABIC = re.compile(rf"(?<![a-z0-9])(?:{_PREFIX})?(\d{{1,2}})[ab]?(?![0-9])")
_ROMAN_LONG = re.compile(
    r"(?<![a-z0-9])(?:" + _PREFIX + r")?(viii|vii|iii|vi|iv|ix|ii)[ab]?(?![a-z])"
)
_ROMAN_SHORT = re.compile(r"(?<![a-z0-9])" + _PREFIX + r"(i|v|x)[ab]?(?![a-z])")


def norm(text) -> str:
    """As printed, whitespace and case folded only (no other change)."""
    return " ".join(unicodedata.normalize("NFC", str(text or "")).split()).casefold()


def organ_kind(organ) -> str | None:
    folded = imaging_exam.fold(organ)
    for kind, words in ORGAN_WORDS.items():
        if any(w in folded for w in words):
            return kind
    return None


def side_kind(side) -> str | None:
    folded = imaging_exam.fold(side)
    for kind, words in SIDE_WORDS.items():
        if any(re.search(rf"(?<![a-z]){w}", folded) for w in words):
            return kind
    return None


def segments_of(label, valid: frozenset[int]) -> frozenset[int] | None:
    """The segment numbers a printed label names ("S7/8" → {7, 8}, "S IVa" →
    {4}); None when it names none or one outside ``valid``."""
    text = imaging_exam.fold(label)
    nums = [int(m.group(1)) for m in _ARABIC.finditer(text)]
    nums += [_ROMAN[m.group(1)] for m in _ROMAN_LONG.finditer(text)]
    nums += [_ROMAN[m.group(1)] for m in _ROMAN_SHORT.finditer(text)]
    if not nums or any(n not in valid for n in nums):
        return None
    return frozenset(nums)


def _liver_adjacent(a: int, b: int) -> bool:
    return (a, b) in _LIVER_EDGES or (b, a) in _LIVER_EDGES


def _lung_adjacent(a: int, b: int, side: str | None) -> bool:
    sides = [side] if side in LUNG_LOBES else list(LUNG_LOBES)
    # without a printed side the pair must share a lobe on every side
    return all(any(a in lobe and b in lobe for lobe in LUNG_LOBES[s]) for s in sides)


def segment_relation(organ: str | None, side: str | None, a, b) -> str | None:
    """How two printed segment labels of one organ relate: ``same_segment_label``,
    ``overlapping_segment`` (a shared segment number), ``adjacent_segment``
    (neighbours in the data table), or None."""
    if not norm(a) or not norm(b):
        return None
    if norm(a) == norm(b):
        return SAME_SEGMENT_LABEL
    kind = organ_kind(organ)
    valid = LIVER_SEGMENTS if kind == "liver" else LUNG_SEGMENTS if kind == "lung" else None
    if valid is None:
        return None
    sa, sb = segments_of(a, valid), segments_of(b, valid)
    if not sa or not sb:
        return None
    if sa & sb:
        return OVERLAPPING_SEGMENT
    if kind == "liver":
        near = any(_liver_adjacent(x, y) for x in sa for y in sb)
    else:
        near = all(_lung_adjacent(x, y, side_kind(side)) for x in sa for y in sb)
    return ADJACENT_SEGMENT if near else None


# ── lesions and links ────────────────────────────────────────────────────


@dataclass(frozen=True)
class Lesion:
    row_id: int
    fact_id: str | None
    exam: object  # imaging_exams.Examination
    key: str  # printed identity, the base of link and track ids
    organ: str
    segment: str
    side: str
    size: float | None
    prior: float | None
    compared_date: str
    compared_modality: str | None
    document_id: int | None

    @property
    def date(self) -> str:
        return self.exam.identity["date"]

    @property
    def modality(self) -> str:
        return self.exam.identity["modality"]


@dataclass
class Link:
    link_id: str
    earlier: Lesion
    later: Lesion
    rule: str
    match_reason: str
    match_confidence: str
    status: str = ""

    def __post_init__(self):
        self.status = self.status or self.rule

    @property
    def verification(self) -> str:
        return {MACHINE: "machine", CANDIDATE: "unverified", CONFIRMED: "verified",
                REJECTED: "rejected"}[self.status]  # fmt: skip

    @property
    def reasons(self) -> list[str]:
        return [REASON_IDENTITY_NOT_PRINTED] if self.rule == CANDIDATE else []

    @property
    def tracked(self) -> bool:
        return self.status in (MACHINE, CONFIRMED)

    def other(self, row_id: int) -> Lesion:
        return self.later if self.earlier.row_id == row_id else self.earlier

    def view(self, row_id: int | None = None) -> dict:
        """One link as the read side shows it (ids and codes only)."""
        out: dict = {"link_id": self.link_id, "status": self.status, "rule": self.rule,
                     "verification": self.verification, "match_reason": self.match_reason,
                     "match_confidence": self.match_confidence}  # fmt: skip
        if self.reasons:
            out["reasons"] = self.reasons
        if row_id is None:
            out["earlier_fact_id"] = self.earlier.fact_id
            out["later_fact_id"] = self.later.fact_id
        else:
            other = self.other(row_id)
            out["fact_id"] = other.fact_id
            out["examination_id"] = other.exam.id
            out["direction"] = "earlier" if other is self.earlier else "later"
        return out


def _num(value) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def lesion_key(row: dict, meta: dict) -> str:
    return "|".join((
        str(row.get("source_document_id") or ""), str(meta.get("examination_key") or ""),
        norm(row.get("label_original")), norm(meta.get("organ")), norm(meta.get("segment")),
        norm(meta.get("side")),
    ))  # fmt: skip


def lesions_of(ranking, fact_ids: dict[int, str]) -> list[Lesion]:
    """The linkable lesions: shown ``LESION_SIZE`` rows of an examination with a
    printed organ, trusted verification and a printed identity unique within
    their document."""
    found: list[Lesion] = []
    for exam in ranking.examinations.values():
        for m in exam.members:
            r = m.row
            if m.entity != "fact" or r.get("code") != LESION_CODE:
                continue
            if m.id in ranking.hidden_facts or r.get("verification") not in _TRUSTED:
                continue
            if not norm(m.meta.get("organ")):
                continue
            found.append(Lesion(
                row_id=m.id, fact_id=fact_ids.get(m.id), exam=exam, key=lesion_key(r, m.meta),
                organ=norm(m.meta.get("organ")), segment=norm(m.meta.get("segment")),
                side=norm(m.meta.get("side")), size=_num(r.get("value_canonical")),
                prior=_num(m.meta.get("previous_size_mm")),
                compared_date=str(m.meta.get("compared_to_date") or ""),
                compared_modality=imaging_exam.modality_of(m.meta.get("compared_to")),
                document_id=r.get("source_document_id"),
            ))  # fmt: skip
    counts: dict[str, int] = {}
    for les in found:
        counts[les.key] = counts.get(les.key, 0) + 1
    return [les for les in found if counts[les.key] == 1]


def link_id(patient_id: str, earlier_key: str, later_key: str) -> str:
    return str(uuid.uuid5(LINK_NAMESPACE, f"{patient_id}|{earlier_key}|{later_key}"))


def track_id(patient_id: str, earliest_key: str) -> str:
    return str(uuid.uuid5(TRACK_NAMESPACE, f"{patient_id}|{earliest_key}"))


def _before(a: str, b: str) -> bool:
    """Date ``a`` is surely before ``b`` (a month holding the day is not)."""
    return a < b and not b.startswith(a)


def _sides_differ(a: Lesion, b: Lesion) -> bool:
    return bool(a.side and b.side and side_kind(a.side) != side_kind(b.side))


def _compared_exams(later: Lesion, lesions: list[Lesion], *, exact: bool) -> list:
    """The earlier examinations the later lesion's printed comparison can
    mean: same modality, date at the printed precision, holding a lesion of
    its organ. ``exact``: the examination's date must be at least as precise
    as the printed one (a day inside a printed month); else either way."""
    when, modality = later.compared_date, later.compared_modality or later.modality
    exams = {}
    for les in lesions:
        e = les.exam
        if e is later.exam or les.organ != later.organ or e.identity["modality"] != modality:
            continue
        d = e.identity["date"]
        if not _before(d, later.date):
            continue
        if d.startswith(when) or (not exact and when.startswith(d)):
            exams[e.key] = e
    return list(exams.values())


def _previous_exam(later: Lesion, lesions: list[Lesion]):
    """Without a printed comparison: the latest earlier examination of the
    same modality holding a lesion of the organ (one only, else None)."""
    earlier = {
        les.exam.key: les.exam for les in lesions
        if les.exam is not later.exam and les.organ == later.organ
        and les.modality == later.modality and _before(les.date, later.date)
    }  # fmt: skip
    if not earlier:
        return None
    latest = max(e.identity["date"] for e in earlier.values())
    top = [e for e in earlier.values() if e.identity["date"] == latest]
    return top[0] if len(top) == 1 else None


def _machine_match(a: Lesion, b: Lesion) -> bool:
    return (
        a.organ == b.organ and bool(a.segment) and a.segment == b.segment
        and a.size is not None and b.prior is not None and abs(a.size - b.prior) < _EPS
        and not _sides_differ(a, b)
    )  # fmt: skip


def _candidate(a: Lesion, b: Lesion) -> tuple[str, str] | None:
    """(match_reason, match_confidence) of a possible pair, or None."""
    if a.organ != b.organ or _sides_differ(a, b) or a.size is None or b.prior is None:
        return None
    if abs(a.size - b.prior) > max(SIZE_TOLERANCE_MM, SIZE_TOLERANCE_REL * b.prior) + _EPS:
        return None
    relation = segment_relation(a.organ, b.side or a.side, a.segment, b.segment)
    if relation is None:
        return None
    if relation == SAME_SEGMENT_LABEL and abs(a.size - b.prior) < _EPS:
        return relation, HIGH
    return relation, LOW if relation == ADJACENT_SEGMENT else MEDIUM


def propose(patient_id: str, ranking, fact_ids: dict[int, str]) -> list[Link]:
    """Machine and candidate links of one patient (module docstring)."""
    lesions = lesions_of(ranking, fact_ids)
    by_exam: dict[str, list[Lesion]] = {}
    for les in lesions:
        by_exam.setdefault(les.exam.key, []).append(les)
    links: list[Link] = []
    # machine: per later lesion, the one compared examination
    machine_pairs: list[tuple[Lesion, Lesion]] = []
    for b in lesions:
        if b.prior is None or not b.compared_date or not b.segment:
            continue
        exams = _compared_exams(b, lesions, exact=True)
        if len(exams) != 1:
            continue
        hits = [a for a in by_exam[exams[0].key] if _machine_match(a, b)]
        if len(hits) == 1:
            machine_pairs.append((hits[0], b))
    # one-to-one: an earlier lesion claimed by two later lesions of one exam is ambiguous
    claims: dict[tuple[str, str], int] = {}
    for a, b in machine_pairs:
        claims[(a.key, b.exam.key)] = claims.get((a.key, b.exam.key), 0) + 1
    paired: set[str] = set()
    for a, b in machine_pairs:
        if claims[(a.key, b.exam.key)] == 1:
            links.append(Link(link_id(patient_id, a.key, b.key), a, b, MACHINE,
                              PRINTED_PRIOR_EQUALS_SIZE, HIGH))  # fmt: skip
            paired.add(f"{b.key}>{a.exam.key}")
            paired.add(f"{a.key}<{b.exam.key}")
    # candidates: towards the compared examination, else the previous one
    proposals: list[tuple[Lesion, Lesion, str, str]] = []
    for b in lesions:
        if b.prior is None:
            continue
        if b.compared_date:
            exams = _compared_exams(b, lesions, exact=False)
            target = exams[0] if len(exams) == 1 else None
        else:
            target = _previous_exam(b, lesions)
        if target is None or f"{b.key}>{target.key}" in paired:
            continue
        found = []
        for a in by_exam[target.key]:
            if f"{a.key}<{b.exam.key}" in paired:
                continue
            if hit := _candidate(a, b):
                found.append((a, b, *hit))
        if 0 < len(found) <= MAX_CANDIDATES:
            proposals.extend(found)
    per_earlier: dict[tuple[str, str], int] = {}
    for a, b, *_ in proposals:
        per_earlier[(a.key, b.exam.key)] = per_earlier.get((a.key, b.exam.key), 0) + 1
    for a, b, reason, confidence in proposals:
        if per_earlier[(a.key, b.exam.key)] <= MAX_CANDIDATES:
            links.append(Link(link_id(patient_id, a.key, b.key), a, b, CANDIDATE, reason,
                              confidence))  # fmt: skip
    return links


@dataclass
class Resolved:
    patient_id: str
    links: list[Link]
    by_row: dict[int, list[Link]] = field(default_factory=dict)
    track_of: dict[int, str] = field(default_factory=dict)
    by_id: dict[str, Link] = field(default_factory=dict)

    def row_keys(self, row_id: int) -> dict:
        """Optional read keys of one lesion row (empty without a link):
        ``lesion_track_id`` (machine or confirmed links only),
        ``candidate_same_as`` (fact ids of open candidates), ``match_reason`` /
        ``match_confidence`` (of its strongest open candidate) and
        ``lesion_links`` (every link that is not rejected, with its id)."""
        out: dict = {}
        if row_id in self.track_of:
            out["lesion_track_id"] = self.track_of[row_id]
        links = [lk for lk in self.by_row.get(row_id, ()) if lk.status != REJECTED]
        open_ = [lk for lk in links if lk.status == CANDIDATE]
        if open_:
            out["candidate_same_as"] = [lk.other(row_id).fact_id for lk in open_]
            best = min(open_, key=lambda lk: CONFIDENCES.index(lk.match_confidence))
            out["match_reason"] = best.match_reason
            out["match_confidence"] = best.match_confidence
        if links:
            out["lesion_links"] = [lk.view(row_id) for lk in links]
        return out


def _components(links: list[Link]) -> list[set[int]]:
    parent: dict[int, int] = {}

    def find(x: int) -> int:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for lk in links:
        parent[find(lk.earlier.row_id)] = find(lk.later.row_id)
    groups: dict[int, set[int]] = {}
    for x in list(parent):
        groups.setdefault(find(x), set()).add(x)
    return list(groups.values())


def two_in_one_examination(members: list[Lesion]) -> bool:
    exams = [m.exam.key for m in members]
    return len(exams) != len(set(exams))


def resolve(patient_id: str, links: list[Link], reviews: dict[str, str]) -> Resolved:
    """Apply people's decisions (``link_id`` → confirmed | rejected) and build
    the tracks of machine and confirmed links."""
    out = Resolved(patient_id, links)
    lesion_of: dict[int, Lesion] = {}
    for lk in links:
        if reviews.get(lk.link_id) in DECISIONS:
            lk.status = reviews[lk.link_id]
        out.by_id[lk.link_id] = lk
        for end in (lk.earlier, lk.later):
            out.by_row.setdefault(end.row_id, []).append(lk)
            lesion_of[end.row_id] = end
    for group in _components([lk for lk in links if lk.tracked]):
        members = [lesion_of[r] for r in group]
        if two_in_one_examination(members):
            continue  # contradictory: no track
        first = min(members, key=lambda m: (m.date, m.key))
        tid = track_id(patient_id, first.key)
        for m in members:
            out.track_of[m.row_id] = tid
    return out


def would_conflict(resolved: Resolved, link: Link) -> bool:
    """Confirming ``link`` would put two lesions of one examination into one
    track."""
    tracked = [lk for lk in resolved.links if lk.tracked and lk is not link] + [link]
    lesion_of = {e.row_id: e for lk in tracked for e in (lk.earlier, lk.later)}
    for group in _components(tracked):
        if link.earlier.row_id in group and two_in_one_examination([lesion_of[r] for r in group]):
            return True
    return False

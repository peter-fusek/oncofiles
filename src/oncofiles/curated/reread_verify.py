"""Verify-only re-reads (#678): a local re-read confirms Cowork-era values.

The old sidecar text and its dates stay; nothing is written to Drive. The
source is read again locally (two vision passes, #660) and parsed with the
same rules. A Cowork-era fact loses its ``cowork_ocr`` reason only when

* the re-read has the same code and value on the same page, at least as many
  times as the old text has it (a repeated trend value never confirms several
  facts with one match), on a line both passes agree on (no ``[?]``), and
* the fact's date is printed on that page of the re-read too. Without the
  date, ``cowork_ocr`` becomes ``date_unconfirmed`` and the fact stays
  unverified: the Cowork date came from the same unreliable OCR.

Results are stored as keys only — (code, value hash, day, page) — never as
text, and are valid only for the sidecar sha and source md5 they were made on.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter

from oncofiles.curated import roman_month

CONFIRMABLE = "cowork_ocr"


def value_hash(value) -> str:
    return hashlib.sha256(str(value).encode()).hexdigest()[:16]


def fact_key(code: str, value, day: str, page) -> tuple:
    return (code, value_hash(value), (day or "")[:10], int(page or 0))


def date_printed(day: str | None, text: str) -> bool:
    """Is ``day`` printed in ``text``? With its year in any form; a bare
    day.month ("3.8.") counts only when the page shows that day and month with
    no other year, so a page quoting two years never confirms the wrong one.
    A Roman-numeral month reads as its number (#1168: "3.VIII.2027")."""
    if not day or not re.match(r"\d{4}-\d{2}-\d{2}", day):
        return False
    text = roman_month.normalise(text)
    y, m, d = int(day[:4]), int(day[5:7]), int(day[8:10])
    dm = rf"(?<!\d)0?{d}\.\s?0?{m}\."
    if re.search(dm + rf"\s?(?:{y}|{y % 100:02d})(?!\d)", text):
        return True
    if re.search(rf"(?<!\d){y}-{m:02d}-{d:02d}(?!\d)", text):
        return True
    other_year = re.search(dm + r"\s?\d{2}(?:\d{2})?(?!\d)", text)
    return not other_year and bool(re.search(dm + r"(?!\s?\d)", text))


def _dates_of(fact: dict) -> list[str]:
    """The printed date(s) that dated this fact: a range needs both ends."""
    meta = fact.get("meta") or {}
    if meta.get("date_range_start") and meta.get("date_range_end"):
        return [meta["date_range_start"], meta["date_range_end"]]
    return [(fact.get("occurred_at") or "")[:10]]


ASSESS_VERSION = 2
_PRINTED = ("printed", "printed_range")


def _usable(f: dict) -> bool:
    return (
        bool(f.get("code"))
        and f.get("value_canonical") is not None
        and ("[?]" not in (f.get("evidence") or ""))
    )


def _candidates(old_facts: list[dict]) -> list[dict]:
    return [
        f
        for f in old_facts
        if CONFIRMABLE in ((f.get("meta") or {}).get("unverified_reasons") or [])
        and f.get("value_canonical") is not None
    ]


def pages_with_candidates(old_facts: list[dict], *, old_page_count: int) -> set[int] | None:
    """Re-read pages (1-based) whose text ``assess`` can use to confirm a fact;
    ``None`` = every page (#593 adaptive passes).

    Only a paged old sidecar (``old_page_count`` > 1) narrows it: ``assess``
    then matches each candidate on its own page number only, and reads the
    date from that same page, so the text of any other page cannot change
    the result. An unpaged sidecar matches on any page, and a candidate
    without a page number could sit anywhere: every page."""
    if old_page_count <= 1:
        return None
    pages: set[int] = set()
    for f in _candidates(old_facts):
        try:
            page = int(f.get("page_number") or 0)
        except (TypeError, ValueError):
            return None
        if page < 1:
            return None
        pages.add(page)
    return pages


def assess(
    old_facts: list[dict], new_facts: list[dict], new_pages: list[str],
    *, old_page_count: int | None = None,
) -> dict:  # fmt: skip
    """Which old Cowork-era facts the re-read confirms.

    ``old_facts``: id, code, value_canonical, occurred_at, page_number, meta.
    ``new_facts``: facts parsed from the re-read (same parser), with
    page_number, code, value_canonical, occurred_at, evidence, metadata.
    Returns {"confirmed": [ids], "date_unconfirmed": [ids], "unconfirmed": [ids]}.

    A paged old sidecar is matched page by page. A Cowork-era sidecar is often
    unpaged (no page markers, so every old fact sits on "page 1") while the
    re-read is paged (``old_page_count``: pages of the old sidecar, i.e.
    its page markers); then the match is on the re-read's own dated facts:
    the same code, value AND date, where the re-read printed that date itself
    (never the report-date fallback), as a document-level multiset, and the
    old date must be printed on the page of the matching new fact (#678 v2).
    """
    candidates = _candidates(old_facts)
    if old_page_count is None:  # callers without the sidecar: infer from the facts
        old_page_count = max([int(f.get("page_number") or 1) for f in old_facts] or [1])
    unpaged = len(new_pages) > 1 and old_page_count <= 1
    if unpaged:
        return _assess_unpaged(candidates, new_facts, new_pages)
    new_count: Counter = Counter(
        (f.get("page_number"), f.get("code"), f.get("value_canonical"))
        for f in new_facts
        if _usable(f)
    )
    old_count: Counter = Counter(
        (f.get("page_number"), f.get("code"), f.get("value_canonical")) for f in candidates
    )
    out: dict[str, list[int]] = {"confirmed": [], "date_unconfirmed": [], "unconfirmed": []}
    for f in candidates:
        key = (f.get("page_number"), f.get("code"), f.get("value_canonical"))
        if new_count[key] < old_count[key]:
            out["unconfirmed"].append(f["id"])
            continue
        page = int(f.get("page_number") or 0)
        text = new_pages[page - 1] if 0 < page <= len(new_pages) else ""
        if all(date_printed(d, text) for d in _dates_of(f)):
            out["confirmed"].append(f["id"])
        else:
            out["date_unconfirmed"].append(f["id"])
    return out


def _assess_unpaged(candidates: list[dict], new_facts: list[dict], new_pages: list[str]) -> dict:
    pages_of: dict[tuple, list[int]] = {}
    for f in new_facts:
        meta = f.get("metadata") or f.get("meta") or {}
        if not _usable(f) or meta.get("date_source") not in _PRINTED:
            continue
        key = (f["code"], f["value_canonical"], (f.get("occurred_at") or "")[:10])
        pages_of.setdefault(key, []).append(int(f.get("page_number") or 1))
    out: dict[str, list[int]] = {"confirmed": [], "date_unconfirmed": [], "unconfirmed": []}
    groups: dict[tuple, list[dict]] = {}
    for f in candidates:
        key = (f["code"], f["value_canonical"], (f.get("occurred_at") or "")[:10])
        groups.setdefault(key, []).append(f)
    for key, olds in groups.items():
        pages = pages_of.get(key, [])
        if len(pages) < len(olds):  # every old fact needs its own new match
            out["unconfirmed"].extend(f["id"] for f in olds)
            continue
        for f, page in zip(olds, pages, strict=False):
            text = new_pages[page - 1] if 0 < page <= len(new_pages) else ""
            if all(date_printed(d, text) for d in _dates_of(f)):
                out["confirmed"].append(f["id"])
            else:
                out["unconfirmed"].append(f["id"])
    return out


def diagnostics(old_facts: list[dict], new_facts: list[dict], *, old_page_count: int) -> dict:
    """Counts only (never values) to explain a low confirmation rate: how many
    facts each read has, how many code+value pairs and codes they share, and
    how the re-read dated its facts."""
    from collections import Counter

    def pairs(fs):
        return Counter((f.get("code"), f.get("value_canonical")) for f in fs
                       if f.get("code") and f.get("value_canonical") is not None)  # fmt: skip

    old_p, new_p = pairs(old_facts), pairs(new_facts)
    sources = Counter(((f.get("metadata") or f.get("meta") or {}).get("date_source") or "none")
                      for f in new_facts if f.get("code"))  # fmt: skip
    return {
        "old_facts": sum(old_p.values()),
        "new_facts": sum(new_p.values()),
        "code_value_shared": sum((old_p & new_p).values()),
        "codes_shared": len({c for c, _ in old_p} & {c for c, _ in new_p}),
        "codes_only_old": sorted({c for c, _ in old_p} - {c for c, _ in new_p}),
        "new_date_sources": dict(sources),
        "old_pages": old_page_count,
    }


def result_keys(assessment: dict, old_by_id: dict[int, dict], *, method: str = "") -> dict:
    """The stored form: keys only, no ids (ids change on every re-extraction)."""

    def keys(ids):
        return sorted(
            list(fact_key(old_by_id[i]["code"], old_by_id[i]["value_canonical"],
                          old_by_id[i]["occurred_at"], old_by_id[i]["page_number"]))
            for i in ids
        )  # fmt: skip

    return {"assess_version": ASSESS_VERSION, "method": method,
            "confirmed": keys(assessment["confirmed"]),
            "date_unconfirmed": keys(assessment["date_unconfirmed"])}  # fmt: skip


def _has_key(keys: set[tuple], key: tuple, meta: dict) -> bool:
    """Is ``key`` stored? A fact dated under a printed range also matches a
    key of the same code, value and page dated inside its range: results
    stored before #726 keyed range facts by the range midpoint, now they
    sit at the range end."""
    if key in keys:
        return True
    lo, hi = (meta.get("date_range_start") or "")[:10], (meta.get("date_range_end") or "")[:10]
    if not lo or not hi:
        return False
    code, vhash, _, page = key
    return any(k[0] == code and k[1] == vhash and k[3] == page and lo <= k[2] <= hi for k in keys)


def apply_plan(result: dict, facts: list[dict]) -> list[tuple[int, str, dict]]:
    """(fact id, new verification, new metadata) for current facts of one
    document, from a stored result. Only ``cowork_ocr`` is ever removed;
    every other reason stays, and only unverified rows are considered."""
    confirmed = {tuple(k) for k in result.get("confirmed", [])}
    no_date = {tuple(k) for k in result.get("date_unconfirmed", [])}
    plan = []
    for f in facts:
        if f.get("verification") != "unverified":
            continue
        meta = dict(f.get("meta") or {})
        reasons = list(meta.get("unverified_reasons") or [])
        if CONFIRMABLE not in reasons:
            continue
        key = fact_key(f["code"], f["value_canonical"], f["occurred_at"], f["page_number"])
        is_confirmed = _has_key(confirmed, key, meta)
        if is_confirmed:
            rest = [r for r in reasons if r != CONFIRMABLE]
        elif _has_key(no_date, key, meta):
            rest = sorted({*(r for r in reasons if r != CONFIRMABLE), "date_unconfirmed"})
        else:
            continue
        meta["reread_checked"] = True
        if is_confirmed:
            meta["verified_by_reread"] = True  # only when the re-read confirmed it
        if rest:
            meta["unverified_reasons"] = rest
        else:
            meta.pop("unverified_reasons", None)
        plan.append((f["id"], "unverified" if rest else "machine", meta))
    return plan


# Units printed on Slovak lab sheets, besides those of the fact codes (#712).
_UNIT_WORDS = (
    "mmol umol µmol μmol nmol pmol mol ukat µkat μkat nkat kat g mg ug µg μg ng pg "
    "l dl ml ul µl μl fl mm cm s min h iu u ie mu miu kiu mosm kg mmhg arb ratio inr"
)
_WORD = re.compile(r"[^\W\d_]+")
FINGERPRINT_MAX_LINES = 80
FINGERPRINT_MAX_CHARS = 200


def _fold(word: str) -> str:
    import unicodedata

    s = unicodedata.normalize("NFKD", word.lower())
    return "".join(c for c in s if not unicodedata.combining(c)).replace("μ", "µ")


def known_words(vocab) -> frozenset[str]:
    """Words that may stay readable in a fingerprint: the words of every fact
    code, alias and unit (lab vocabulary, never patient data)."""
    words = {_fold(w) for w in _UNIT_WORDS.split()}
    for row in vocab.by_code.values():
        texts = [
            row.get("code") or "",
            *(row.get("aliases") or []),
            row.get("unit_canonical") or "",
        ]
        texts += list((row.get("unit_conversions") or {}).keys())
        for t in texts:
            words.update(_fold(w) for w in _WORD.findall(str(t)))
    return frozenset(words)


def mask_line(line: str, known: frozenset[str]) -> str:
    """Digits → 9; a word → a's of its length unless it is a known lab word."""
    line = re.sub(r"\d", "9", line)
    return _WORD.sub(lambda m: m.group(0) if _fold(m.group(0)) in known else "a" * len(m.group(0)),
                     line)  # fmt: skip


def fingerprint(pages: list[str], vocab) -> dict:
    """The masked shape of a re-read's text (#712): enough to see why the
    parser found nothing (separators, columns, glued prefixes), with no digit
    and no word outside the lab vocabulary. Computed on demand, never stored."""
    known = known_words(vocab)
    lines = [ln for p in pages for ln in p.splitlines()]
    text = "\n".join(pages)
    masked = [mask_line(ln.rstrip(), known)[:FINGERPRINT_MAX_CHARS] for ln in lines]
    return {
        "lines": masked[:FINGERPRINT_MAX_LINES],
        "line_count": len(lines),
        "page_line_counts": [len(p.splitlines()) for p in pages],
        "truncated": len(lines) > FINGERPRINT_MAX_LINES,
        "separators": {
            "pipes": text.count("|"),
            "tabs": text.count("\t"),
            "semicolons": text.count(";"),
            "double_spaces": len(re.findall(r"\S {2,}\S", text)),
            "ellipses": text.count("..."),
        },
    }


def loads(text: str | None) -> dict:
    try:
        return json.loads(text or "{}")
    except ValueError:
        return {}

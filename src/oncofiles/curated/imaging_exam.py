"""The identity of one imaging examination (#1104): copy, never compute.

A CT / MR result usually reaches the record as quotes: every later visit
report repeats the findings blocks of earlier examinations ("CT restaging:
<date>"), a request (žiadanka) restates them in its epicrisis, and the
radiology report itself is often missing. The examination is the anchor that
ties those copies together.

An examination is identified per patient by

* its **modality**, read from the printed examination name through a small
  word list (``MODALITIES``: data, not layout; an unknown word gives no
  modality and so no identity, never a guess);
* its **body region as printed** (the remaining words of the printed name,
  folded; filler words such as "staging" / "vyšetrenie" are dropped); and
* its **date as printed**, at day or month precision (a year alone is too
  coarse and gives no identity).

``identity`` builds it on the write side (verifier, store). ``canonical_keys``
resolves, at read time, a less specific mention to the one more specific
examination it can only mean: a mention without a region to the single
examination of that modality and day with a region, a month-precision mention
to the single examination of that modality in that month. Two or more
candidates: the mention stays an examination of its own (never a pick).

Regions are compared as **normalised token sets** (#1147, read time only;
stored keys stay as written): contrast agents, dose units and
administration words are dropped (``CONTRAST_WORDS`` / ``CONTRAST_PREFIXES``),
size qualifiers too (``REGION_QUALIFIERS``), a body-region abbreviation is
expanded (``REGION_ABBREVIATIONS``: "hbp" = chest + abdomen + pelvis), and each
remaining word maps to a region concept by a known prefix
(``REGION_SYNONYMS``: "brucho" = "abdomen"), else to its first
``STEM_LETTERS`` letters, so inflections match. Mentions of the same modality
and date whose normalised sets are equal are one examination (its canonical
key is the plainest printed spelling); a mention whose set is a subset of
another's (same modality, same day or a day inside the month) resolves to it
when that is the ONE examination it can only mean (two non-nested
candidates: never a pick). Two different regions on one day ("USG krku" vs
"USG brucha") stay two. All of it is vocabulary data, no layout rules; the
write side (store, ``adopt_report_examination``) uses the same
``canonical_keys``.

``examination_id`` is a patient-scoped id of a canonical key. It changes when
a more specific mention of the same examination arrives (a region, a day for
a month-only mention), because the canonical key changes: never store it as
a permanent id.
Pure functions, no I/O.
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from collections.abc import Iterable

# printed modality word (folded) -> modality token. Vocabulary data: a new
# spelling is a new entry here, never a layout rule.
MODALITIES = {
    "ct": "CT", "cta": "CT", "hrct": "CT",
    "mr": "MR", "mri": "MR", "nmr": "MR", "mrt": "MR", "mrcp": "MR",
    "pet": "PET", "petct": "PET-CT", "petmr": "PET-MR",
    "usg": "USG", "us": "USG", "sono": "USG", "sonografia": "USG", "sonografie": "USG",
    "ultrazvuk": "USG",
    "rtg": "RTG", "rx": "RTG", "rentgen": "RTG",
    "scintigrafia": "SCINT", "scintigrafie": "SCINT", "scinti": "SCINT", "spect": "SCINT",
    "mamografia": "MMG", "mamografie": "MMG", "mmg": "MMG",
}  # fmt: skip
# words of a printed examination name that are not a body region
FILLER = frozenset({
    "staging", "restaging", "restage", "vysetrenie", "vysetrenia", "vysetreni", "zo", "dna",
    "dne", "kontrolne", "kontrolny", "kontrolni", "kontrola", "popis", "nalez", "vysledok",
    "vysledky", "nativne", "bez", "kl", "kontrastom", "kontrastnou", "kontrast", "iv",
    "postkontrastne", "cize", "and", "with", "without", "of", "the", "scan", "examination", "exam",
})  # fmt: skip
# #1147: words of a printed name that describe the contrast agent, its dose or
# how it was given, never the body region (vocabulary data)
CONTRAST_WORDS = frozenset({
    "iomeron", "imeron", "omnipaque", "ultravist", "visipaque", "optiray", "iopamiro",
    "xenetix", "telebrix", "accupaque", "gadovist", "dotarem", "multihance", "primovist",
    "prohance", "clariscan", "magnevist", "omniscan", "gadolinium", "gd", "jod", "jodova",
    "jodovou", "jodovym", "jodovej", "ml", "mg", "mmol", "po", "per", "os", "oral", "oralne",
    "oralnou", "peroralne", "intravenozne", "intravenous", "aplikacia", "aplikaciou",
    "aplikacii", "podanie", "podani", "podanim", "pouzitim", "pouziti", "so", "enhanced", "dose",
    "davka", "davkou", "latka", "latkou", "latky", "latke",
})  # fmt: skip
CONTRAST_PREFIXES = ("kontrast", "postkontrast", "contrast")
# size / extent qualifiers of a region, not a region of their own
REGION_QUALIFIERS = frozenset({
    "mala", "malej", "male", "maly", "malou", "malu", "cely", "celeho", "celej", "cele",
    "celkove", "oblast", "oblasti", "region", "regionu", "whole", "small",
})  # fmt: skip
# body-region abbreviation -> region concepts (vocabulary data)
REGION_ABBREVIATIONS = {
    "hbp": ("chest", "abdomen", "pelvis"),
    "cap": ("chest", "abdomen", "pelvis"),
    "bp": ("abdomen", "pelvis"),
}
# known word prefix (folded) -> region concept; the longest prefix wins
REGION_SYNONYMS = {
    "hrudn": "chest", "hrudi": "chest", "thora": "chest", "chest": "chest",
    "bruch": "abdomen", "brich": "abdomen", "abdom": "abdomen",
    "panv": "pelvis", "panev": "pelvis", "pelv": "pelvis",
    "krk": "neck", "neck": "neck",
    "hlav": "head", "head": "head",
    "mozg": "brain", "mozk": "brain", "brain": "brain",
}  # fmt: skip
_SYNONYM_PREFIXES = sorted(REGION_SYNONYMS, key=len, reverse=True)
# a word no prefix knows is compared by its first letters (inflections)
STEM_LETTERS = 5
PRECISIONS = ("day", "month")
# namespace of examination ids (never change: every cached id would change)
EXAMINATION_NAMESPACE = uuid.UUID("5d0b6a52-3c1e-4c2b-9b7e-1104a0e1a0e1")
_PET_COMBO = re.compile(r"\bpet\s*[/\-+]?\s*(ct|mr)\b")
_TOKEN = re.compile(r"[a-z]+")


def fold(text) -> str:
    """Lower case, no diacritics, single spaces."""
    nfkd = unicodedata.normalize("NFKD", str(text or ""))
    plain = "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower()
    return re.sub(r"\s+", " ", plain).strip()


def modality_of(printed: str | None) -> str | None:
    """The modality token of a printed examination name, or None."""
    text = _PET_COMBO.sub(lambda m: f" pet{m.group(1)} ", fold(printed))
    for word in _TOKEN.findall(text):
        if word in MODALITIES:
            return MODALITIES[word]
    return None


def region_of(printed: str | None) -> str:
    """The body-region words of a printed examination name, folded: every
    word but the modality, filler words and anything with a digit."""
    text = _PET_COMBO.sub(lambda m: f" pet{m.group(1)} ", fold(printed))
    words = [w for w in re.findall(r"[^\W\d_]+", text) if w not in MODALITIES]
    return " ".join(w for w in words if w not in FILLER and len(w) > 1)


def identity(printed: str | None, iso: str | None, precision: str | None) -> dict | None:
    """``{modality, region, date, precision, key}`` of one examination, or
    None when no modality is printed or the date is not a day or a month."""
    modality = modality_of(printed)
    if not modality or precision not in PRECISIONS or not iso:
        return None
    day = str(iso)[: 10 if precision == "day" else 7]
    region = region_of(printed)
    return {
        "modality": modality,
        "region": region,
        "date": day,
        "precision": precision,
        "key": f"{modality}|{day}|{region}",
    }


def parse_key(key: str | None) -> dict | None:
    """The identity a stored key stands for (``identity(...)["key"]``)."""
    parts = str(key or "").split("|")
    if len(parts) != 3 or not parts[0] or len(parts[1]) not in (7, 10):
        return None
    modality, day, region = parts
    return {
        "modality": modality,
        "region": region,
        "date": day,
        "precision": "day" if len(day) == 10 else "month",
        "key": key,
    }


def _region_word(word: str) -> tuple[tuple[str, ...], bool]:
    """(region concepts of one folded region word, whether the normalisation
    dropped or rewrote it)."""
    if word in CONTRAST_WORDS or word in REGION_QUALIFIERS or word.startswith(CONTRAST_PREFIXES):
        return (), True
    if word in REGION_ABBREVIATIONS:
        return REGION_ABBREVIATIONS[word], True
    for prefix in _SYNONYM_PREFIXES:
        if word.startswith(prefix):
            return (REGION_SYNONYMS[prefix],), False
    return (word[:STEM_LETTERS],), False


def region_set(region: str | None) -> frozenset[str]:
    """The normalised token set of a stored region (#1147): contrast, dose and
    qualifier words dropped, abbreviations expanded, synonyms and inflections
    mapped to one concept. Empty = no region."""
    out: set[str] = set()
    for word in fold(region).split():
        out.update(_region_word(word)[0])
    return frozenset(out)


def _noise(region: str | None) -> int:
    """How many words of a region the normalisation dropped or rewrote: the
    canonical key of one examination's spellings is the plainest one."""
    return sum(_region_word(w)[1] for w in fold(region).split())


def _specificity(i: dict, regions: frozenset[str]) -> tuple:
    return (i["precision"] != "day", not regions, -len(regions))


def _covers(general: tuple[dict, frozenset], specific: tuple[dict, frozenset]) -> bool:
    """``specific`` is one examination ``general`` may stand for: same
    modality, the same day (or a day inside the month), the normalised region
    of ``general`` a subset of ``specific``'s (no region = a subset of every
    one), and ``specific`` strictly more specific. Arguments are
    (identity, normalised region set) of two different spelling classes."""
    (g, rg), (s, rs) = general, specific
    if g["key"] == s["key"] or g["modality"] != s["modality"]:
        return False
    if not s["date"].startswith(g["date"]) or not rg <= rs:
        return False
    return _specificity(s, rs) < _specificity(g, rg)


def canonical_keys(identities: Iterable[dict]) -> dict[str, str]:
    """Key -> canonical key. Spellings of one examination (the same modality,
    date and normalised region set) form one class, keyed by its plainest
    spelling. Most specific class first: a class resolves to the canonical
    key of the classes covering it when they all resolve to one key, else it
    stays its own examination (never a pick)."""
    uniq = {i["key"]: i for i in identities if i and i.get("key")}
    groups: dict[tuple, list[dict]] = {}
    for ident in uniq.values():
        regions = region_set(ident["region"])
        groups.setdefault((ident["modality"], ident["date"], regions), []).append(ident)
    classes = []
    for (_, _, regions), members in groups.items():
        rep = min(members, key=lambda i: (_noise(i["region"]), i["key"]))
        classes.append(((rep, regions), members))
    classes.sort(key=lambda c: (_specificity(*c[0]), c[0][0]["key"]))
    resolved: dict[str, str] = {}
    out: dict[str, str] = {}
    for cls, members in classes:
        targets = {
            resolved[other[0]["key"]]
            for other, _ in classes
            if other[0]["key"] in resolved and _covers(cls, other)
        }
        resolved[cls[0]["key"]] = targets.pop() if len(targets) == 1 else cls[0]["key"]
        for ident in members:
            out[ident["key"]] = resolved[cls[0]["key"]]
    return out


def examination_id(patient_id: str, canonical_key: str) -> str:
    """A stable id of one examination of one patient."""
    return str(uuid.uuid5(EXAMINATION_NAMESPACE, f"{patient_id}|{canonical_key}"))

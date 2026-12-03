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


def _specificity(i: dict) -> tuple:
    return (i["precision"] != "day", not i["region"])


def _covers(general: dict, specific: dict) -> bool:
    """``specific`` is one examination ``general`` may stand for: same
    modality, the same day (or a day inside the month), and the same region
    or ``general`` names none; and ``specific`` is strictly more specific."""
    if general["key"] == specific["key"] or general["modality"] != specific["modality"]:
        return False
    if general["region"] and general["region"] != specific["region"]:
        return False
    if not specific["date"].startswith(general["date"]):
        return False
    return _specificity(specific) < _specificity(general)


def canonical_keys(identities: Iterable[dict]) -> dict[str, str]:
    """Key -> canonical key. Most specific first: a mention resolves to the
    canonical key of its candidates when they all resolve to one key, else
    it stays its own examination."""
    uniq = {i["key"]: i for i in identities if i and i.get("key")}
    out: dict[str, str] = {}
    for ident in sorted(uniq.values(), key=lambda i: (_specificity(i), i["key"])):
        targets = {out[j["key"]] for j in uniq.values() if j["key"] in out and _covers(ident, j)}
        out[ident["key"]] = targets.pop() if len(targets) == 1 else ident["key"]
    return out


def examination_id(patient_id: str, canonical_key: str) -> str:
    """A stable id of one examination of one patient."""
    return str(uuid.uuid5(EXAMINATION_NAMESPACE, f"{patient_id}|{canonical_key}"))

"""Exercise programs (rehab dosing, #1353): vocabularies, write checks, read side.

A physiotherapy or rehabilitation exercise program is structured, source-linked
data, like medication dosing: one ``exercise_prescriptions`` row per exercise
the therapist prescribed (migration 130), with the dose as spoken (sets,
repetitions, hold / transition / rest seconds, steps, frequency), verbatim
instructions and mistakes to avoid, and its source (the visit transcript at a
time offset, demo videos through ``exercise_sources``).

**Oncofiles reports what the therapist said; it never recommends exercises,
doses or frequencies.** Nothing here ranks, interprets or fills a gap.

This module is pure (stdlib only, no DB, no model): the closed vocabularies
(``vocab.py`` loads them from here), the checks the store runs before a write
(``check_prescription``, ``check_corrections``, ``check_source_link``), the
folded name matching against the shared ``exercise_codes`` vocabulary, the
grouping by body region and the deterministic ``speakable`` script a client
can read aloud. The store is ``database/_exercises.py``; the user tool is
``tools/exercises.py`` (``exercise_program``).

Verification (rule 7 of the data model conventions): an extractor writes
``machine`` or ``unverified``; a person verifies or corrects through
``set_exercise_verification``. An item whose source is a visit transcript
(speech to text) or a video (frame descriptions) is never ``machine``: the
store refuses it and records the reason (``spoken_transcript`` /
``video_frames``) in ``unverified_reasons``.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from datetime import date
from typing import Any

# ── closed vocabularies (vocab.py domains load these) ─────────────────────

# vocab domain ``body_region``
BODY_REGIONS: tuple[str, ...] = (
    "core",
    "scapula_shoulder_girdle",
    "cervical_spine",
    "thoracic_spine",
    "lumbar_spine",
    "pelvis",
    "hip",
    "knee",
    "ankle_foot",
    "shoulder",
    "elbow_wrist_hand",
    "whole_body",
)
# vocab domain ``exercise_side``
SIDES: tuple[str, ...] = ("left", "right", "both", "alternating")
# vocab domain ``exercise_source_role``: what a linked document is for an exercise
SOURCE_ROLES: tuple[str, ...] = ("transcript", "video")

# What a writer (extractor, import) may store; a person's states come only from
# ``set_exercise_verification``.
WRITE_VERIFICATIONS: tuple[str, ...] = ("machine", "unverified")
PERSON_VERIFICATIONS: tuple[str, ...] = ("verified", "corrected")
# The channel of an exercise review for its label (#1388): the only caller of
# ``set_exercise_verification`` is the person's own dashboard route
# (``agent_user = dashboard:<hash>``), so a reviewed exercise is "by a person".
# A future MCP review path must store and pass its own channel instead.
REVIEWED_BY = "dashboard:"
# set_exercise_verification targets
REVIEW_TARGETS: tuple[str, ...] = ("verified", "corrected", "unverified")

# Document categories whose content is never a printed record, and the reason
# code an item read from them carries (``spoken_transcript`` is the same code
# as ``curated.transcript.SOURCE_REASON``; a test keeps them equal).
SPOKEN_SOURCE_REASONS: dict[str, str] = {
    "transcript": "spoken_transcript",
    "video": "video_frames",
}
# The document category each link role needs.
ROLE_CATEGORY: dict[str, str] = {"transcript": "transcript", "video": "video"}

# ── bounds of a write ─────────────────────────────────────────────────────

MAX_TEXT = 200  # name_as_spoken, position, equipment, frequency_text
MAX_EVIDENCE = 2000
MAX_QUOTE = 500  # one instruction or mistake
MAX_QUOTES = 20
MAX_REASONS = 10
MAX_EXTRACTED_BY = 200
MAX_METADATA_BYTES = 4000
MAX_OFFSET_S = 24 * 3600.0
# integer dose fields → inclusive upper bound (lower bound is one)
INT_BOUNDS: dict[str, int] = {"sets": 50, "reps": 1000, "reps_per_side": 1000, "steps": 10000}
# seconds fields → inclusive upper bound (lower bound is zero)
SECONDS_BOUNDS: dict[str, float] = {"hold_s": 3600.0, "transition_s": 3600.0, "rest_s": 3600.0}
MAX_FREQUENCY_PER_WEEK = 70.0
TEXT_FIELDS = ("name_as_spoken", "position", "equipment", "frequency_text")
QUOTE_FIELDS = ("instructions", "mistakes")
# Fields a person may correct (set_exercise_verification(..., corrections=)).
CORRECTABLE_FIELDS: frozenset[str] = frozenset(
    {
        "name_as_spoken",
        "exercise_code",
        "body_region",
        "side",
        "position",
        "equipment",
        *INT_BOUNDS,
        *SECONDS_BOUNDS,
        "frequency_text",
        "frequency_per_week",
        *QUOTE_FIELDS,
        "prescribed_date",
    }
)
# The dose fields the dashboard card's "Edit" form may correct (#1353 card); the
# rest stays an MCP / later-phase correction.
DASHBOARD_CORRECTION_FIELDS: frozenset[str] = frozenset(
    {"sets", "reps", "reps_per_side", "hold_s", "frequency_per_week", "frequency_text"}
)
# Everything an insert may carry (a typo is refused, never silently dropped).
INSERT_FIELDS: frozenset[str] = CORRECTABLE_FIELDS | {
    "source_document_id",
    "page_number",
    "source_offset_s",
    "evidence",
    "extracted_by",
    "verification",
    "unverified_reasons",
    "metadata",
}
# metadata keys only the store writes
RESERVED_METADATA_KEYS = frozenset({"unverified_reasons", "corrected_from", "verified_from"})

_REASON_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class ExerciseError(ValueError):
    """A write was refused; ``code`` names the rule, ``field`` the field (never a value)."""

    def __init__(self, code: str, field: str | None = None):
        self.code = code
        self.field = field
        super().__init__(f"{code}: {field}" if field else code)


# ── write checks (the store calls these before any SQL) ────────────────────


def _text(name: str, value: Any, limit: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ExerciseError("not_text", name)
    value = " ".join(value.split())
    if _CONTROL.search(value):
        raise ExerciseError("control_character", name)
    if len(value) > limit:
        raise ExerciseError("too_long", name)
    return value or None


def _int_field(name: str, value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        else:
            raise ExerciseError("not_integer", name)
    if not 1 <= value <= INT_BOUNDS[name]:
        raise ExerciseError("out_of_range", name)
    return value


def _number(name: str, value: Any, low: float, high: float, *, low_open: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ExerciseError("not_number", name)
    value = float(value)
    if value != value or value > high or value < low or (low_open and value == low):
        raise ExerciseError("out_of_range", name)
    return value


def _seconds(name: str, value: Any, high: float) -> float | None:
    return None if value is None else _number(name, value, 0.0, high)


def _quotes(name: str, value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str | Mapping) or not isinstance(value, Iterable):
        raise ExerciseError("not_a_list", name)
    out = []
    for item in value:
        text = _text(name, item, MAX_QUOTE)
        if text:
            out.append(text)
    if len(out) > MAX_QUOTES:
        raise ExerciseError("too_many", name)
    return out


def _iso_day(name: str, value: Any) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, str):
        raise ExerciseError("not_a_date", name)
    try:
        return date.fromisoformat(value.strip()[:10]).isoformat()
    except ValueError as exc:
        raise ExerciseError("not_a_date", name) from exc


def _code(name: str, value: Any, allowed: tuple[str, ...]) -> str | None:
    if value is None or value == "":
        return None
    if value not in allowed:
        raise ExerciseError("unknown_code", name)
    return value


# #1353 v5: the exercise was shown or dosed but nobody said its name; the
# displayed name is the extractor's generic proposal (``metadata``).
NAME_NOT_SPOKEN = "name_not_spoken"


def display_name(row: Mapping[str, Any]) -> dict[str, str | None]:
    """{sk, en} name of a stored row: the exercise code's names, else the name
    as spoken, else the extractor's generic proposal (an unnamed exercise)."""
    meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
    proposed = meta.get("exercise_name_proposed") if isinstance(meta, Mapping) else None
    spoken = row.get("name_as_spoken") or proposed
    return {
        "sk": row.get("exercise_name_sk") or spoken,
        "en": row.get("exercise_name_en") or spoken,
    }


def reason_codes(value: Any) -> list[str]:
    """Validated, de-duplicated reason codes (snake_case, at most ``MAX_REASONS``)."""
    if value is None:
        return []
    if isinstance(value, str | Mapping) or not isinstance(value, Iterable):
        raise ExerciseError("not_a_list", "unverified_reasons")
    out: list[str] = []
    for code in value:
        if not isinstance(code, str) or not _REASON_CODE.match(code):
            raise ExerciseError("bad_reason_code", "unverified_reasons")
        if code not in out:
            out.append(code)
    if len(out) > MAX_REASONS:
        raise ExerciseError("too_many", "unverified_reasons")
    return out


def check_fields(values: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the exercise and dose fields present in ``values``; returns the
    normalised values (texts with collapsed whitespace, ISO days, floats)."""
    out: dict[str, Any] = {}
    for key, value in values.items():
        if key in TEXT_FIELDS:
            out[key] = _text(key, value, MAX_TEXT)
        elif key == "exercise_code":
            out[key] = _text(key, value, 64)
        elif key == "body_region":
            out[key] = _code(key, value, BODY_REGIONS)
        elif key == "side":
            out[key] = _code(key, value, SIDES)
        elif key in INT_BOUNDS:
            out[key] = _int_field(key, value)
        elif key in SECONDS_BOUNDS:
            out[key] = _seconds(key, value, SECONDS_BOUNDS[key])
        elif key == "frequency_per_week":
            out[key] = (
                None
                if value is None
                else _number(key, value, 0.0, MAX_FREQUENCY_PER_WEEK, low_open=True)
            )
        elif key in QUOTE_FIELDS:
            out[key] = _quotes(key, value)
        elif key == "prescribed_date":
            out[key] = _iso_day(key, value)
        else:
            raise ExerciseError("unknown_field", key)
    return out


def check_prescription(item: Mapping[str, Any], *, source_category: str | None) -> dict[str, Any]:
    """Everything a new row needs, checked and normalised; ``ExerciseError`` otherwise.

    ``source_category`` is the category of the (already ownership-checked)
    source document, None without one. A visit transcript or a video is never
    a printed record: such an item must be ``unverified`` and gets the source's
    reason code.
    """
    unknown = sorted(set(item) - INSERT_FIELDS)
    if unknown:
        raise ExerciseError("unknown_field", unknown[0])
    fields = {k: item.get(k) for k in CORRECTABLE_FIELDS}
    out = check_fields(fields)
    reasons_in = item.get("unverified_reasons")
    if not out.get("name_as_spoken") and not out.get("exercise_code"):
        # #1353 v5: an exercise shown or dosed but never named keeps the
        # model's generic name, only as unverified with NAME_NOT_SPOKEN
        meta_in = item.get("metadata")
        proposed = meta_in.get("exercise_name_proposed") if isinstance(meta_in, Mapping) else None
        if not (
            isinstance(proposed, str)
            and proposed.strip()
            and isinstance(reasons_in, list | tuple)
            and NAME_NOT_SPOKEN in reasons_in
        ):
            raise ExerciseError("name_or_code_required", "name_as_spoken")
    verification = item.get("verification") or "unverified"
    if verification not in WRITE_VERIFICATIONS:
        raise ExerciseError("verification_not_writable", "verification")
    reasons = reason_codes(item.get("unverified_reasons"))
    spoken = SPOKEN_SOURCE_REASONS.get(str(source_category or ""))
    if spoken:
        if verification != "unverified":
            raise ExerciseError("spoken_source_never_machine", "verification")
        if spoken not in reasons:
            reasons.append(spoken)
    if verification == "machine" and reasons:
        raise ExerciseError("machine_with_reasons", "unverified_reasons")
    out["verification"] = verification
    out["unverified_reasons"] = reasons
    out["evidence"] = _text("evidence", item.get("evidence"), MAX_EVIDENCE)
    out["extracted_by"] = _text("extracted_by", item.get("extracted_by"), MAX_EXTRACTED_BY)
    offset = item.get("source_offset_s")
    out["source_offset_s"] = (
        None if offset is None else _number("source_offset_s", offset, 0.0, MAX_OFFSET_S)
    )
    page = item.get("page_number")
    if page is not None and (isinstance(page, bool) or not isinstance(page, int) or page < 1):
        raise ExerciseError("bad_page_number", "page_number")
    out["page_number"] = page
    if item.get("source_document_id") is None and (
        out["source_offset_s"] is not None or page is not None
    ):
        raise ExerciseError("offset_without_source", "source_document_id")
    metadata = item.get("metadata") or {}
    if not isinstance(metadata, Mapping):
        raise ExerciseError("not_a_mapping", "metadata")
    if set(metadata) & RESERVED_METADATA_KEYS:
        raise ExerciseError("reserved_metadata_key", "metadata")
    out["metadata"] = dict(metadata)
    return out


def check_corrections(corrections: Any) -> dict[str, Any]:
    """A person's corrections: only ``CORRECTABLE_FIELDS``, at least one."""
    if not isinstance(corrections, Mapping) or not corrections:
        raise ExerciseError("corrections_required", "corrections")
    unknown = sorted(set(corrections) - CORRECTABLE_FIELDS)
    if unknown:
        raise ExerciseError("not_correctable", unknown[0])
    return check_fields(dict(corrections))


def check_dashboard_corrections(corrections: Any) -> dict[str, Any]:
    """The card's corrections: ``check_corrections`` limited to
    ``DASHBOARD_CORRECTION_FIELDS`` (another field = ``not_correctable``)."""
    if isinstance(corrections, Mapping):
        other = sorted(set(corrections) - DASHBOARD_CORRECTION_FIELDS)
        if other:
            raise ExerciseError("not_correctable", other[0])
    return check_corrections(corrections)


def check_source_link(
    role: Any, offset_start_s: Any, offset_end_s: Any
) -> tuple[str, float | None, float | None]:
    """A link's role and offsets (seconds into the transcript / video)."""
    if role not in SOURCE_ROLES:
        raise ExerciseError("unknown_code", "role")
    start = end = None
    if offset_start_s is not None:
        start = _number("offset_start_s", offset_start_s, 0.0, MAX_OFFSET_S)
    if offset_end_s is not None:
        end = _number("offset_end_s", offset_end_s, 0.0, MAX_OFFSET_S)
    if start is not None and end is not None and end < start:
        raise ExerciseError("end_before_start", "offset_end_s")
    return role, start, end


# ── names: folded matching against exercise_codes ──────────────────────────


def fold(text: Any) -> str:
    """Lower case, no diacritics, every non-alphanumeric run one space."""
    if not isinstance(text, str):
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    plain = "".join(c for c in decomposed if not unicodedata.combining(c)).lower()
    return " ".join(re.sub(r"[^0-9a-z]+", " ", plain).split())


def code_keys(row: Mapping[str, Any]) -> set[str]:
    """Every folded spelling of one ``exercise_codes`` row: the code, both names
    (with and without a bracketed part), every alias."""
    names = [str(row.get("code") or "").replace("_", " "), row.get("name_sk"), row.get("name_en")]
    names += list(row.get("aliases") or [])
    keys = set()
    for name in names:
        if not isinstance(name, str):
            continue
        keys.add(fold(name))
        keys.add(fold(re.sub(r"\([^)]*\)", " ", name)))
    keys.discard("")
    return keys


def match_code(name: Any, codes: Iterable[Mapping[str, Any]]) -> str | None:
    """The ONE code whose folded spellings contain the folded ``name``; None
    when nothing or more than one code matches (never a guess)."""
    key = fold(name)
    if not key:
        return None
    hits = {row["code"] for row in codes if key in code_keys(row)}
    return hits.pop() if len(hits) == 1 else None


# ── read side: grouping and the speakable script ───────────────────────────


def effective_region(row: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """(region, where it comes from): the stated ``body_region``, else the first
    default region of its exercise code; (None, None) when neither exists."""
    if row.get("body_region") in BODY_REGIONS:
        return row["body_region"], "stated"
    for region in row.get("exercise_default_body_regions") or ():
        if region in BODY_REGIONS:
            return region, "exercise_code"
    return None, None


def region_order(region: str | None) -> int:
    return BODY_REGIONS.index(region) if region in BODY_REGIONS else len(BODY_REGIONS)


def item_order(item: Mapping[str, Any]) -> tuple:
    """Newest prescription first (undated last), then the order spoken in the source."""
    day = item.get("prescribed_date")
    try:
        ordinal = date.fromisoformat(str(day)[:10]).toordinal() if day else None
    except ValueError:
        ordinal = None
    offset = item.get("source_offset_s")
    return (
        ordinal is None,
        -(ordinal or 0),
        offset is None,
        offset if offset is not None else 0.0,
        item.get("id") or 0,
    )


_FORMS: dict[str, dict[str, tuple[str, ...]]] = {
    "sets": {"sk": ("séria", "série", "sérií"), "en": ("set", "sets")},
    "reps": {"sk": ("opakovanie", "opakovania", "opakovaní"), "en": ("repetition", "repetitions")},
    "steps": {"sk": ("krok", "kroky", "krokov"), "en": ("step", "steps")},
    "seconds": {"sk": ("sekunda", "sekundy", "sekúnd"), "en": ("second", "seconds")},
}
_SIDE_TEXT = {
    "sk": {
        "left": "Na ľavej strane.",
        "right": "Na pravej strane.",
        "both": "Na oboch stranách.",
        "alternating": "Striedavo na oboch stranách.",
    },
    "en": {
        "left": "Left side.",
        "right": "Right side.",
        "both": "Both sides.",
        "alternating": "Alternate sides.",
    },
}
_WORDS = {
    "sk": {
        "position": "Poloha",
        "equipment": "Pomôcka",
        "per_side": "na každú stranu",
        "total": "spolu",
        "of": "po",
        "hold": "Výdrž",
        "transition": "Prechod",
        "rest": "Oddych",
        "how_often": "Ako často",
        "instructions": "Pokyny",
        "mistakes": "Chyby, ktorým sa vyhnúť",
        "unverified": "Tieto údaje zatiaľ nikto neoveril.",
    },
    "en": {
        "position": "Position",
        "equipment": "Equipment",
        "per_side": "per side",
        "total": "in total",
        "of": "of",
        "hold": "Hold",
        "transition": "Transition",
        "rest": "Rest",
        "how_often": "How often",
        "instructions": "Instructions",
        "mistakes": "Mistakes to avoid",
        "unverified": "Nobody has checked these details yet.",
    },
}


def _lang(lang: str) -> str:
    return "sk" if lang == "sk" else "en"


def format_number(value: float | int, lang: str) -> str:
    """``3`` / ``2.5`` (English) / ``2,5`` (Slovak)."""
    number = float(value)
    text = str(int(number)) if number.is_integer() else f"{number:g}"
    return text.replace(".", ",") if _lang(lang) == "sk" else text


def count_phrase(value: float | int, kind: str, lang: str) -> str:
    """``3 série`` / ``10 opakovaní`` / ``1 second`` / ``2.5 seconds``."""
    lang = _lang(lang)
    forms = _FORMS[kind][lang]
    number = float(value)
    if not number.is_integer():
        form = forms[1] if lang == "sk" else forms[-1]
    else:
        n = abs(int(number))
        if n == 1:
            form = forms[0]
        elif lang == "sk" and 2 <= n <= 4:
            form = forms[1]
        else:
            form = forms[-1]
    return f"{format_number(value, lang)} {form}"


def _sentence(text: str) -> str:
    text = text.strip()
    return text if not text or text[-1] in ".!?…" else f"{text}."


def _frequency(item: Mapping[str, Any], lang: str) -> str | None:
    per_week = item.get("frequency_per_week")
    if per_week is not None:
        number = float(per_week)
        if lang == "sk":
            return (
                "Raz týždenne." if number == 1 else f"{format_number(number, lang)}-krát týždenne."
            )
        if number == 1:
            return "Once a week."
        if number == 2:
            return "Twice a week."
        return f"{format_number(number, lang)} times a week."
    if item.get("frequency_text"):
        return f"{_WORDS[lang]['how_often']}: {_sentence(item['frequency_text'])}"
    return None


def _dose(item: Mapping[str, Any], lang: str) -> list[str]:
    words = _WORDS[lang]
    sets, reps, per_side, steps = (item.get(k) for k in ("sets", "reps", "reps_per_side", "steps"))
    if per_side:
        unit = f"{count_phrase(per_side, 'reps', lang)} {words['per_side']}"
        if reps and reps != per_side:
            unit += f", {words['total']} {count_phrase(reps, 'reps', lang)}"
    elif reps:
        unit = count_phrase(reps, "reps", lang)
    else:
        unit = None
    out = []
    if unit is None and steps:
        unit, steps = count_phrase(steps, "steps", lang), None
    if sets and unit:
        out.append(f"{count_phrase(sets, 'sets', lang)} {words['of']} {unit}.")
    elif sets:
        out.append(f"{count_phrase(sets, 'sets', lang)}.")
    elif unit:
        out.append(f"{unit[:1].upper()}{unit[1:]}.")
    if steps:
        out.append(f"{count_phrase(steps, 'steps', lang)}.")
    for key, word in (("hold_s", "hold"), ("transition_s", "transition"), ("rest_s", "rest")):
        if item.get(key) is not None:
            out.append(f"{words[word]} {count_phrase(item[key], 'seconds', lang)}.")
    return out


def speakable(item: Mapping[str, Any], lang: str) -> str:
    """A plain-sentence script of one exercise in ``lang`` (sk | en), built only
    from its stored fields (no model): name, side, position, equipment, dose,
    frequency, the therapist's instructions and mistakes (verbatim quotes, in
    the language they were spoken), and a closing sentence when nobody has
    checked the item. ``item`` carries ``name`` = {"sk", "en"} and
    ``unverified`` (bool) next to the row's fields."""
    lang = _lang(lang)
    words = _WORDS[lang]
    name = (item.get("name") or {}).get(lang) or item.get("name_as_spoken") or ""
    parts = [_sentence(name)] if name else []
    if item.get("side") in _SIDE_TEXT[lang]:
        parts.append(_SIDE_TEXT[lang][item["side"]])
    for key in ("position", "equipment"):
        if item.get(key):
            parts.append(f"{words[key]}: {_sentence(item[key])}")
    parts += _dose(item, lang)
    if frequency := _frequency(item, lang):
        parts.append(frequency)
    for key in ("instructions", "mistakes"):
        quotes = [_sentence(q) for q in item.get(key) or () if q]
        if quotes:
            parts.append(f"{words[key]}: {' '.join(quotes)}")
    if item.get("unverified"):
        parts.append(words["unverified"])
    return " ".join(p for p in parts if p)

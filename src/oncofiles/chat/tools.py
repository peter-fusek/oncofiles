"""The chat core's read-only tools (#1020): allowlist, argument checks, data wrapping.

``CHAT_TOOLS`` is a fixed allowlist. Every name in it is BOTH a user-surface
tool (``tool_surface.USER_TOOLS``) AND registered read-only
(``readOnlyHint=true``); ``tests/test_1020_chat_core.py`` verifies that against
the live registry and that no write tool, no operator tool and no ``query_db``
can ever be added. The tool functions are called in-process with
``patient_slug=None``: the patient is the one ``chat.scope.chat_scope`` fixed,
and the resolver refuses any other one.

Tool output reaches the model only through ``ToolResult.text``: compacted,
raw genotype content excluded by the ``curated.llm_input`` rules (when in
doubt, excluded) and cut to ``RESULT_MAX_BYTES``. ``ToolResult.data`` keeps
every provenance key (``PROVENANCE_KEYS``: ``flag_source``, notes, links,
``source`` SourceRefs, fact ids; #1052): only true noise is dropped
(``_DROP_KEYS``), and the model's text copy leaves out the links and notes
(``MODEL_TEXT_OMIT``; the citations carry the links, the prompts the rules).
Citations come only from these results (``citation_candidates``) and carry
the ``source_refs`` SourceRef of their row.
"""

from __future__ import annotations

import copy
import json
import logging
import re
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from oncofiles import source_refs
from oncofiles.curated.llm_input import extraction_exclusion
from oncofiles.fact_labels import FLAG_GENERIC, verification_label
from oncofiles.facts_timeline import GENERIC_RANGE_TEXT
from oncofiles.mcp_errors import ErrorCode, McpError

logger = logging.getLogger(__name__)

RESULT_MAX_BYTES = 4_000  # one tool result as the model sees it (JSON tools)
# #1020 full series: ``fact_series`` is rendered as compact rows (one point per
# line, header once), so ~60 points fit; a series is never cut in the middle.
SERIES_RESULT_MAX_BYTES = 5_000
SERIES_HARD_MAX_BYTES = 10_000  # an explicitly requested window may exceed the budget up to this
MAX_CODES = 8
MAX_LIST_LIMIT = 20
EXCLUDED = "raw_genotype_excluded"
_RSID = re.compile(r"\brs\d{3,}\b", re.I)
_ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


class _Ctx:
    """The minimal FastMCP-like context the tool functions read the DB from."""

    class _Req:
        def __init__(self, db) -> None:
            self.lifespan_context = {"db": db}

    def __init__(self, db) -> None:
        self.request_context = self._Req(db)


def _date(v) -> bool:
    return isinstance(v, str) and bool(_ISO_DAY.fullmatch(v))


@dataclass(frozen=True)
class Param:
    kind: str  # str | int | bool | list | date
    required: bool = False
    maximum: int | None = None


@dataclass(frozen=True)
class Spec:
    description: str
    params: dict[str, Param] = field(default_factory=dict)


SPECS: dict[str, Spec] = {
    "patient_overview": Spec(
        "Overview: diagnoses and markers, latest key values, recent visits, upcoming planned "
        "dates, documents by type. Start here for a general question."
    ),
    "fact_catalog": Spec("Every measured lab code of the patient with counts and first/last date."),
    "fact_series": Spec(
        "Values over time of lab codes (e.g. HGB, PLT, WBC, CEA) with source document, page, "
        "unit, reference range and verification; newest value in latest_any.",
        {
            "codes": Param("list", required=True),
            "date_from": Param("date"),
            "date_to": Param("date"),
            "include_unverified": Param("bool"),
        },
    ),
    "timeline": Spec(
        "What happened, newest first. kinds filters by: encounter, document, treatment, "
        "condition, procedure, medication, imaging, planned (next cycle, examination or "
        "visit), lab, tumor_marker. A row with source:calendar is an appointment from the "
        "caregiver's own calendar (title and place as typed there, not verified).",
        {
            "date_from": Param("date"),
            "date_to": Param("date"),
            "kinds": Param("list"),
            "limit": Param("int", maximum=MAX_LIST_LIMIT),
        },
    ),
    "search_documents": Spec(
        "Search the patient's documents by text, institution, category (labs, report, imaging, "
        "pathology, genetics, surgery, discharge, prescription, referral, other) and dates.",
        {
            "text": Param("str"),
            "institution": Param("str"),
            "category": Param("str"),
            "date_from": Param("date"),
            "date_to": Param("date"),
            "limit": Param("int", maximum=MAX_LIST_LIMIT),
        },
    ),
    "document_detail": Spec(
        "One document: metadata, institution, doctor and the facts extracted from it.",
        {"document_id": Param("int", required=True)},
    ),
    "encounter_detail": Spec(
        "One visit (or lab draw, procedure, chemo day): its documents and doctor.",
        {"encounter_id": Param("int", required=True)},
    ),
    "people_and_places": Spec("Doctors and institutions in this patient's records."),
    "exercise_program": Spec(
        "The exercise program (physiotherapy / rehabilitation) as the therapist said it: "
        "exercises by body region with sets, repetitions, hold seconds, frequency, "
        "instructions and mistakes to avoid. body_region filters by one of: core, "
        "scapula_shoulder_girdle, cervical_spine, thoracic_spine, lumbar_spine, pelvis, hip, "
        "knee, ankle_foot, shoulder, elbow_wrist_hand, whole_body.",
        {"body_region": Param("str")},
    ),
    "visit_brief": Spec(
        "What is new since the last visit (or since a date): new documents by type, lab "
        "values since then next to the previous value, imaging conclusions as printed, "
        "planned dates, documents waiting for review and the caregiver's open questions for "
        "the doctor. since is a day; institution anchors on the last visit of that place.",
        {"since": Param("date"), "institution": Param("str")},
    ),
}

CHAT_TOOLS: frozenset[str] = frozenset(SPECS)


def _functions() -> dict[str, Callable[..., Awaitable[str]]]:
    from oncofiles.tools import clinical_facts as cf
    from oncofiles.tools import documents, exercises
    from oncofiles.tools import visit_brief as vb

    return {
        "patient_overview": cf.patient_overview,
        "fact_catalog": cf.fact_catalog,
        "fact_series": cf.fact_series,
        "timeline": cf.timeline,
        "search_documents": documents.search_documents,
        "document_detail": cf.document_detail,
        "encounter_detail": cf.encounter_detail,
        "people_and_places": cf.people_and_places,
        "exercise_program": exercises.exercise_program,
        "visit_brief": vb.visit_brief,
    }


def tools_text() -> str:
    lines = []
    for name, spec in SPECS.items():
        args = ", ".join(
            f"{k}: {p.kind}{' (required)' if p.required else ''}" for k, p in spec.params.items()
        )
        lines.append(f"- {name}({args}): {spec.description}")
    return "\n".join(lines)


_ISO_PREFIX = re.compile(r"(\d{4}-\d{2}-\d{2})[T ][\d:.Z+\-]*")
EVENT_WINDOW_DAYS = 1  # a date moved out of ``text`` is searched ± this many days


INSTITUTION_MATCH_MIN = 3  # letters of the shorter side of a prefix / substring match


def _inst_key(value: str) -> str:
    from oncofiles.chat.grounding import fold

    return re.sub(r"[^a-z0-9]", "", fold(value or ""))


def map_institution(value: str, institutions: list[str] | None) -> str | None:
    """The patient's stored institution value the model meant, or None.

    ``search_documents(institution=…)`` filters on the exact stored value, so
    a model-chosen ``Nemocnica Lúčnica`` misses ``NemocnicaLucnica``. Matched
    after folding (lower case, no diacritics, letters and digits only): an
    equal key first, else a unique prefix or substring either way (the
    shorter side at least ``INSTITUTION_MATCH_MIN`` characters). Several
    candidates → None (never a guess between two institutions)."""
    if not isinstance(value, str) or not institutions or value in institutions:
        return None
    key = _inst_key(value)
    if len(key) < INSTITUTION_MATCH_MIN:
        return None
    stored = [(v, _inst_key(v)) for v in institutions if v and v.strip().lower() != "unknown"]
    equal = [v for v, k in stored if k == key]
    if equal:
        return equal[0] if len(equal) == 1 else None
    near = [
        v
        for v, k in stored
        if len(k) >= INSTITUTION_MATCH_MIN and (k.startswith(key) or key in k or k in key)
    ]
    return near[0] if len(near) == 1 else None


def normalize_args(name: str, args: Any, today: str | None = None,
                   data_days: list | None = None,
                   institutions: list[str] | None = None) -> tuple[Any, int]:  # fmt: skip
    """(arguments with dates normalised, count of normalised arguments), before
    ``clean_args`` (#1020 date questions): a date parameter given as
    ``dd.mm.yyyy``, ``d.m.yyyy``, ``d.m.`` (year inferred, ``chat.dates``) or an
    ISO timestamp becomes an ISO day; a date the model put into
    ``search_documents.text`` moves into ``date_from`` / ``date_to`` (± one
    day) and leaves ``text``. An ``institution`` argument that is not a stored
    value becomes the one stored value it names (``map_institution``;
    ``institutions`` = the patient's stored values). Anything unreadable stays
    as it was (and ``clean_args`` refuses it)."""
    from datetime import date, timedelta

    from oncofiles.chat import clock, dates

    spec = SPECS.get(name)
    if spec is None or not isinstance(args, dict):
        return args, 0
    day = date.fromisoformat(today or clock.today())
    out, count = dict(args), 0
    for key, param in spec.params.items():
        value = out.get(key)
        if param.kind != "date" or not isinstance(value, str) or _date(value):
            continue
        if m := _ISO_PREFIX.fullmatch(value.strip()):
            out[key], count = m[1], count + 1
            continue
        found = dates.parse(value, day, data_days)
        if len(found) == 1 and found[0].single:
            out[key], count = found[0].start.isoformat(), count + 1
    text = out.get("text")
    if name == "search_documents" and isinstance(text, str):
        found = dates.parse(text, day, data_days)
        if found and not out.get("date_from") and not out.get("date_to"):
            pad = timedelta(days=EVENT_WINDOW_DAYS)
            out["date_from"] = (min(w.start for w in found) - pad).isoformat()
            out["date_to"] = (max(w.end for w in found) + pad).isoformat()
            rest = dates.strip_dates(text)
            if rest:
                out["text"] = rest
            else:
                out.pop("text")
            count += 1
    region = out.get("body_region")
    if name == "exercise_program" and isinstance(region, str):
        from oncofiles.chat.router import body_region_of
        from oncofiles.exercises import BODY_REGIONS

        if region not in BODY_REGIONS:
            # #1353: a body part in words ("koleno", "lower back") → its code;
            # unknown → no filter (the whole program, never a guess)
            mapped_region = region.strip().lower().replace(" ", "_")
            if mapped_region not in BODY_REGIONS:
                mapped_region = body_region_of(region)
            if mapped_region is None:
                out.pop("body_region")
            else:
                out["body_region"] = mapped_region
            count += 1
    if "institution" in spec.params and (mapped := map_institution(out.get("institution"),
                                                                    institutions)):  # fmt: skip
        out["institution"], count = mapped, count + 1
    lo, hi = out.get("date_from"), out.get("date_to")
    if _date(lo) and _date(hi) and lo > hi:
        out["date_from"], out["date_to"] = hi, lo
    return out, count


def clean_args(name: str, args: Any, limit_max: int | None = None) -> tuple[dict, list[str]]:
    """(the arguments a call may pass, error codes). Unknown keys are dropped,
    ``patient_slug`` above all: the patient is never an argument.

    ``limit_max`` raises the cap of ``limit`` above ``MAX_LIST_LIMIT``; only
    the deterministic router passes it (#1063: a list route counts the rows
    it does not show from the tool result), never the model's JSON loop."""
    spec = SPECS.get(name)
    if spec is None:
        return {}, ["unknown_tool"]
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return {}, ["args_not_object"]
    out: dict[str, Any] = {}
    errors: list[str] = []
    for key, param in spec.params.items():
        value = args.get(key)
        if value is None:
            if param.required:
                errors.append(f"missing_{key}")
            continue
        if param.kind == "str":
            ok = isinstance(value, str) and 0 < len(value) <= 200
        elif param.kind == "date":
            ok = _date(value)
        elif param.kind == "bool":
            ok = isinstance(value, bool)
        elif param.kind == "int":
            ok = isinstance(value, int) and not isinstance(value, bool) and value >= 0
            if ok and param.maximum is not None:
                cap = param.maximum
                if key == "limit" and limit_max is not None:
                    cap = max(cap, limit_max)
                value = min(value, cap)
        else:  # list of short strings
            ok = (
                isinstance(value, list)
                and 0 < len(value) <= MAX_CODES
                and all(isinstance(v, str) and 0 < len(v) <= 40 for v in value)
            )
        if ok:
            out[key] = value
        else:
            errors.append(f"bad_{key}")
    if name in ("search_documents", "timeline") and "limit" not in out:
        out["limit"] = 10 if name == "search_documents" else MAX_LIST_LIMIT
    return out, errors


# ── output: compact, exclude, cut ──

# True noise only (#1052): never a provenance key (lock: PROVENANCE_KEYS ∩ _DROP_KEYS = ∅).
_DROP_KEYS = frozenset({"file_id", "local_codes", "ai_tags"})
# Provenance a tool result keeps in ``ToolResult.data`` (citations, grounding,
# channels): what a value is, where it was printed and how it was verified.
PROVENANCE_KEYS = frozenset({
    "flag_source", "note", "llm_note", "gdrive_url", "source_url", "url", "links",
    "source", "source_ref", "sources", "fact_id", "dashboard_url", "drive_url", "document_id",
    "source_document_id", "page", "page_number", "evidence", "verification",
    "verification_label", "method", "extracted_by", "unit_source", "ref_source",
    "ref_document_id", "unit_document_id", "duplicates", "date_source", "date_precision",
})  # fmt: skip
# Left out of the MODEL's text copy only (data keeps them for citations,
# grounding and channels): long links the answer never repeats (the citations
# carry them), notes the prompts state, and the #1052 SourceRef / stable fact
# ids, which only the renderers use. Production scorecard "eighth" showed the
# model prompt growing by about half on list questions when these reached it,
# so the model's copy is exactly what it saw before #1052 (pre-#1052
# ``_DROP_KEYS`` minus the true noise that ``_DROP_KEYS`` still drops).
MODEL_TEXT_OMIT = frozenset({
    "gdrive_url", "source_url", "url", "drive_url", "dashboard_url", "note", "llm_note", "links",
    "duplicates", "extracted_by", "flag_source", "source_ref", "fact_id",
})  # fmt: skip


def _doc_excluded(row: dict) -> bool:
    meta = row.get("structured_metadata")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except ValueError:
            meta = "unreadable"
    probe = {
        "filename": row.get("filename"),
        "mime_type": row.get("mime_type"),
        "category": row.get("category"),
        "structured_metadata": meta,
    }
    return extraction_exclusion(probe) is not None


def _compact(obj: Any) -> Any:
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in _DROP_KEYS or v is None or v == [] or v == {}:
                continue
            if k == "structured_metadata":
                summary = _summary(v)
                if summary:
                    out["summary"] = summary
                continue
            out[k] = _compact(v)
        return out
    if isinstance(obj, list):
        return [_compact(v) for v in obj]
    return obj


def model_data(obj: Any) -> Any:
    """A copy of ``obj`` without ``MODEL_TEXT_OMIT`` keys: what the model's
    text is rendered from. ``obj`` itself is never changed."""
    if isinstance(obj, dict):
        return {k: model_data(v) for k, v in obj.items() if k not in MODEL_TEXT_OMIT}
    if isinstance(obj, list):
        return [model_data(v) for v in obj]
    return obj


def _summary(meta: Any) -> str | None:
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except ValueError:
            return None
    if not isinstance(meta, dict):
        return None
    cur = meta.get("curated") if isinstance(meta.get("curated"), dict) else {}
    text = cur.get("summary") or meta.get("summary")
    return str(text)[:400] if text else None


def _exclude_documents(name: str, data: dict) -> dict:
    """Search hits that are raw genotype exports keep only id, date and category."""
    if name != "search_documents" or not isinstance(data.get("documents"), list):
        return data
    docs = []
    for row in data["documents"]:
        if isinstance(row, dict) and _doc_excluded(row):
            docs.append({"id": row.get("id"), "document_date": row.get("document_date"),
                         "category": row.get("category"), "excluded": EXCLUDED})  # fmt: skip
        else:
            docs.append(row)
    return {**data, "documents": docs}


def _exercise_document_ids(name: str, data: Any) -> Any:
    """#1353: every exercise also names its source document as
    ``source_document_id`` (the tool keeps it only inside ``source_ref``, which
    the model's text copy leaves out), so the rows show ``doc:<id>`` and the
    citations find it first."""
    if name != "exercise_program" or not isinstance(data, dict):
        return data
    for group in data.get("groups") or []:
        for item in (group or {}).get("exercises") or []:
            ref = item.get("source_ref") if isinstance(item, dict) else None
            if isinstance(ref, dict) and isinstance(ref.get("document_id"), int):
                item["source_document_id"] = ref["document_id"]
    return data


def _brief_document_ids(name: str, data: Any) -> Any:
    """#1258: every ``visit_brief`` item names its document only inside
    ``source_ref`` (which the model's text copy leaves out): it also gets
    ``source_document_id`` (rows show ``doc:<id>``), and a document row of the
    new / waiting-for-review lists its date as ``at``, so the citations find
    every item like any dated row."""
    if name != "visit_brief" or not isinstance(data, dict):
        return data

    def walk(obj: Any) -> None:
        if isinstance(obj, list):
            for v in obj:
                walk(v)
        elif isinstance(obj, dict):
            ref = obj.get("source_ref")
            if isinstance(ref, dict) and isinstance(ref.get("document_id"), int):
                obj.setdefault("source_document_id", ref["document_id"])
            if isinstance(obj.get("document_id"), int) and obj.get("date") and not obj.get("at"):
                obj["source_document_id"] = obj["document_id"]
                obj["at"] = obj["date"]
            for k, v in obj.items():
                if k != "source_ref":
                    walk(v)

    walk(data)
    return data


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


def _longest_list(obj: Any, best: list | None = None) -> list | None:
    if isinstance(obj, list):
        if len(obj) > 2 and (best is None or len(obj) > len(best)):
            best = obj
        for v in obj:
            best = _longest_list(v, best)
    elif isinstance(obj, dict):
        for v in obj.values():
            best = _longest_list(v, best)
    return best


def fit(obj: Any, budget: int = RESULT_MAX_BYTES) -> str:
    """Compact JSON within ``budget`` bytes: the longest list loses its middle
    (oldest and newest items stay, a marker says how many were left out), and
    as a last resort the text is cut. Works on its own copy: the caller's
    object (a ``ToolResult.data``, which citations and grounding read whole)
    is never changed (#1052)."""
    obj = copy.deepcopy(obj)
    for _ in range(64):
        text = _dumps(obj)
        if len(text.encode()) <= budget:
            return text
        lst = _longest_list(obj)
        if lst is None:
            break
        keep = max(1, (len(lst) - 1) // 4)
        omitted = len(lst) - 2 * keep
        lst[:] = [*lst[:keep], f"…({omitted} items omitted)", *lst[-keep:]]
    raw = _dumps(obj).encode()[: budget - 20]
    return raw.decode("utf-8", "ignore") + "…(truncated)"


# ── compact rows for series-like tools (#1020 full series) ──
#
# A JSON list of points repeats every key per point, so a 28-point series did
# not fit the per-tool cap and ``fit`` dropped its middle: the model saw the
# first and the last value and said the rest was "not available". Series-like
# results are rendered as rows instead (header once, one point per line).
# When a result still does not fit, metadata columns go first, then points
# OUTSIDE the requested window (else the oldest) are summarised; points are
# never dropped silently: every omission is written into the text with its
# count, its span and why.

SERIES_COLUMNS = "date | value unit | flag | ref | doc:<id> p:<n> | (unverified)"
_ALL_SERIES_COLS = ("unit", "flag", "ref", "doc", "page")
# column sets from the fullest to the leanest; the leanest keeps date + value + flag
_SERIES_LEVELS: tuple[frozenset[str], ...] = (
    frozenset(_ALL_SERIES_COLS),
    frozenset({"unit", "flag", "doc", "page"}),
    frozenset({"flag", "doc"}),
    frozenset({"flag"}),
)
OMITTED_MARK = "OMITTED:"
OMITTED_NOTE = (
    "These points exist in the records; when asked, say how many were omitted and why, "
    "never that they are unavailable."
)


def _num(v: Any) -> str:
    if isinstance(v, float) and v == int(v):
        return str(int(v))
    return str(v)


def _ref(ref: Any) -> str:
    if not isinstance(ref, list) or len(ref) != 2:
        return "-"
    low, high = ref
    if low is not None and high is not None:
        return f"{_num(low)}-{_num(high)}"
    if low is not None:
        return f">={_num(low)}"
    if high is not None:
        return f"<={_num(high)}"
    return "-"


def _point_date(p: dict) -> str:
    at = str(p.get("at") or "?")[:10]
    if p.get("date_precision") == "range":
        return f"{str(p.get('at_from') or '?')[:10]}..{at}"
    return at


def _doc_of(p: dict) -> tuple[Any, Any]:
    src = p.get("source") if isinstance(p.get("source"), dict) else {}
    did = p.get("source_document_id") or src.get("document_id")
    if did is None:
        did = _first_source_document(p.get("sources"))
    page = p.get("page") or p.get("page_number") or src.get("page")
    return did, page


def _flag_cell(row: dict) -> str:
    """The flag as the model sees it: a flag from a generic range (#929,
    ``flag_source = generic``: the lab printed no range of its own) is spelled
    out the way ``facts_timeline.summary_of`` writes it, so the chat never
    passes it off as the lab's own mark (#1249)."""
    flag = row.get("flag")
    if not flag:
        return "-"
    if row.get("flag_source") == FLAG_GENERIC:
        return f"{flag}, {GENERIC_RANGE_TEXT}"
    return str(flag)


def _point_row(p: dict, unit: str | None, cols: frozenset[str]) -> str:
    value = _num(p.get("value")) if p.get("value") is not None else "-"
    if "unit" in cols and (p.get("unit") or unit):
        value = f"{value} {p.get('unit') or unit}"
    cells = [_point_date(p), value]
    if "flag" in cols:
        cells.append(_flag_cell(p))
    if "ref" in cols:
        cells.append(_ref(p.get("ref")))
    if "doc" in cols:
        did, page = _doc_of(p)
        cell = f"doc:{did}" if did is not None else "doc:-"
        if "page" in cols and page is not None:
            cell += f" p:{page}"
        cells.append(cell)
    if p.get("verification") == "unverified":
        cells.append("(unverified)")
    return " | ".join(cells)


def _columns_text(cols: frozenset[str]) -> str:
    parts = ["date", "value unit" if "unit" in cols else "value"]
    parts += [c for c in ("flag", "ref") if c in cols]
    if "doc" in cols:
        parts.append("doc:<id> p:<n>" if "page" in cols else "doc:<id>")
    return " | ".join([*parts, "(unverified)"])


def _in_window(p: dict, window: tuple[str | None, str | None]) -> bool:
    day = str(p.get("at") or "")[:10]
    start, end = window
    return (not start or day >= start) and (not end or day <= end)


def _summary_line(code: str, points: list[dict], why: str) -> str:
    days = sorted(str(p.get("at") or "")[:10] for p in points)
    nums = [p["value"] for p in points if isinstance(p.get("value"), int | float)]
    span = f"{days[0]} .. {days[-1]}" if days else "?"
    rng = f", min {_num(min(nums))}, max {_num(max(nums))}" if nums else ""
    return f"{OMITTED_MARK} {len(points)} points of {code} ({why}), {span}{rng}. {OMITTED_NOTE}"


def _series_points(s: dict) -> list[dict]:
    every = (*(s.get("values") or []), *(s.get("unverified") or []))
    pts = [p for p in every if isinstance(p, dict)]
    return sorted(pts, key=lambda p: str(p.get("at") or ""))


def _series_head(code: str, s: dict, points: list[dict]) -> list[str]:
    names = " / ".join(str(n) for n in (s.get("name_sk"), s.get("name_en")) if n)
    unit = s.get("unit")
    head = code + (f" ({names})" if names else "") + (f", unit {unit}" if unit else "")
    head += f": {len(points)} points"
    unverified = sum(1 for p in points if p.get("verification") == "unverified")
    if unverified:
        head += f" ({unverified} unverified, marked, not in stats)"
    lines = [head]
    st = s.get("stats")
    if isinstance(st, dict):
        first, last = st.get("first") or {}, st.get("last") or {}
        lines.append(
            f"stats: n={st.get('n')} min={_num(st.get('min'))} max={_num(st.get('max'))} "
            f"first={str(first.get('at') or '')[:10]} {_num(first.get('value'))} "
            f"last={str(last.get('at') or '')[:10]} {_num(last.get('value'))} "
            f"out_of_range={st.get('out_of_range')}"
        )
    return lines


def _series_text(
    data: dict,
    series: dict[str, dict],
    full: dict[str, list[dict]],
    cols: frozenset[str],
    keep: dict[str, list[dict]],
    omitted: dict[str, str],
) -> str:
    lines = ["fact_series: one point per line, oldest first. Columns: " + _columns_text(cols)]
    dropped = [c for c in _ALL_SERIES_COLS if c not in cols]
    if dropped:
        lines.append(
            "Columns dropped to fit (not points): " + ", ".join(dropped) + "; the unit is in "
            "the header."
        )
    for code, s in series.items():
        lines += _series_head(code, s, full[code])
        if code in omitted:
            lines.append(omitted[code])
        lines += [_point_row(p, s.get("unit"), cols) for p in keep.get(code, full[code])]
    if not series:
        lines.append("(no values)")
    # #1588: what the requested names became (codes and the caller's own words)
    if isinstance(data.get("resolved"), dict) and data["resolved"]:
        lines.append(
            "Names read as codes: "
            + ", ".join(f"{name} = {code}" for name, code in data["resolved"].items())
        )
    for key, label in (
        ("unknown_codes", "No such code (fact_catalog lists the codes that exist)"),
        ("no_values", "Known code, no value for this patient"),
    ):
        if isinstance(data.get(key), list) and data[key]:
            lines.append(f"{label}: " + ", ".join(str(x) for x in data[key]))
    dup = data.get("duplicates_removed")
    if isinstance(dup, int) and dup:
        lines.append(
            f"Hidden duplicates: {dup} (the same measurement printed in another document)."
        )
    return "\n".join(lines)


def render_series(
    data: Any, args: dict | None = None, budget: int = SERIES_RESULT_MAX_BYTES
) -> str:
    """``fact_series`` as compact rows within ``budget`` (see the section comment).

    Order of shortening: metadata columns (ref, then page and the per-row unit,
    then document ids), then the points OUTSIDE the requested window
    (``date_from`` / ``date_to``) are summarised to one line with their count,
    span and min/max; the points of an explicitly requested window are all
    kept, up to ``SERIES_HARD_MAX_BYTES``. Only past that (or without a window)
    are the OLDEST points of the longest series summarised, never the middle."""
    if not isinstance(data, dict) or not isinstance(data.get("series"), dict):
        return fit(copy.deepcopy(data), budget)
    args = args or {}
    window = (args.get("date_from"), args.get("date_to"))
    explicit = bool(window[0] or window[1])
    series = {c: s for c, s in data["series"].items() if isinstance(s, dict)}
    full = {c: _series_points(s) for c, s in series.items()}

    def text(cols, keep, omitted) -> str:
        return _series_text(data, series, full, cols, keep, omitted)

    for cols in _SERIES_LEVELS:
        out = text(cols, full, {})
        if len(out.encode()) <= budget:
            return out
    cols = _SERIES_LEVELS[-1]
    keep = dict(full)
    omitted: dict[str, str] = {}
    limit = budget
    if explicit:  # everything outside the window goes first; the window stays whole
        limit = max(budget, SERIES_HARD_MAX_BYTES)
        for code, pts in full.items():
            keep[code] = [p for p in pts if _in_window(p, window)]
            outside = [p for p in pts if not _in_window(p, window)]
            if outside:
                omitted[code] = _summary_line(code, outside, "outside the requested window")
    for _ in range(1_000):
        out = text(cols, keep, omitted)
        if len(out.encode()) <= limit:
            return out
        code = max(keep, key=lambda c: len(keep[c]))
        if len(keep[code]) <= 1:
            break
        keep[code] = keep[code][max(1, len(keep[code]) // 10) :]
        kept = {id(p) for p in keep[code]}
        gone = [p for p in full[code] if id(p) not in kept]
        why = "older than the newest points listed; ask with date_from for them"
        omitted[code] = _summary_line(code, gone, why)
    return text(cols, keep, omitted)


TIMELINE_COLUMNS = (
    "date | kind | title | value unit | flag | doc:<id> p:<n> | detail | (unverified)"
)


def _timeline_row(r: dict, with_page: bool) -> str:
    title = r.get("title") or r.get("label") or r.get("code")
    value = r.get("value")
    at = str(r.get("at") or "?")
    calendar = r.get("source") == "calendar"  # #1317: a visit from a chosen calendar
    cells = [
        # a calendar visit keeps its time (the calendar's own clock), others the day
        at[:16].replace("T", " ") if calendar and "T" in at else at[:10],
        str(r.get("kind") or "-"),
        str(title)[:80] if title else "-",
        f"{_num(value)} {r.get('unit') or ''}".strip() if value is not None else "-",
        _flag_cell(r),
    ]
    did, page = _doc_of(r)
    cell = f"doc:{did}" if did is not None else "doc:-"
    if with_page and page is not None:
        cell += f" p:{page}"
    cells.append(cell)
    if r.get("detail"):
        cells.append(str(r["detail"])[:60])
    if calendar:
        cells.append("source:calendar")
        if r.get("location"):
            cells.append(f"at:{str(r['location'])[:60]}")
    if r.get("verification") == "unverified":
        cells.append("(unverified)")
    return " | ".join(cells)


def render_timeline(data: Any, args: dict | None = None, budget: int = RESULT_MAX_BYTES) -> str:
    """``timeline`` as compact rows (newest first, as the tool returns them).
    Over the budget the page column goes, then the OLDEST rows are summarised
    to one line with their count and span (never the middle)."""
    rows = data.get("rows") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return fit(copy.deepcopy(data), budget)
    rows = [r for r in rows if isinstance(r, dict)]
    dup = data.get("duplicates_removed")

    def text(shown: list[dict], with_page: bool) -> str:
        cols = TIMELINE_COLUMNS if with_page else TIMELINE_COLUMNS.replace(" p:<n>", "")
        lines = [f"timeline: {len(rows)} rows, newest first. Columns: {cols}"]
        lines += [_timeline_row(r, with_page) for r in shown]
        gone = rows[len(shown) :]
        if gone:
            days = sorted(str(r.get("at") or "")[:10] for r in gone)
            lines.append(
                f"{OMITTED_MARK} {len(gone)} older rows ({days[0]} .. {days[-1]}) to fit. "
                + OMITTED_NOTE
            )
        if not rows:
            lines.append("(no rows)")
        if isinstance(dup, int) and dup:
            lines.append(f"Hidden duplicates: {dup} (the same row from another document).")
        return "\n".join(lines)

    for with_page in (True, False):
        out = text(rows, with_page)
        if len(out.encode()) <= budget:
            return out
    keep = len(rows)
    while keep > 1:
        keep -= max(1, keep // 10)
        out = text(rows[:keep], False)
        if len(out.encode()) <= budget:
            return out
    return text(rows[:1], False)


# ── exercise program (#1353) ──

EXERCISE_COLUMNS = "name | body part | dose | frequency | since | doc:<id> | (unverified)"
QUOTE_MAX_CHARS = 120


def _dose_text(dose: Any) -> str:
    """The dose as listed, in plain English words (numbers copied, never computed)."""
    if not isinstance(dose, dict):
        return "-"
    parts = []
    if dose.get("sets") is not None:
        parts.append(f"{_num(dose['sets'])} sets")
    if dose.get("reps_per_side") is not None:
        parts.append(f"{_num(dose['reps_per_side'])} reps per side")
    if dose.get("reps") is not None:
        parts.append(f"{_num(dose['reps'])} reps")
    if dose.get("steps") is not None:
        parts.append(f"{_num(dose['steps'])} steps")
    for key, word in (("hold_s", "hold"), ("transition_s", "transition"), ("rest_s", "rest")):
        if dose.get(key) is not None:
            parts.append(f"{word} {_num(dose[key])} s")
    return ", ".join(parts) or "-"


def _frequency_text(freq: Any) -> str:
    if not isinstance(freq, dict):
        return "-"
    parts = []
    if freq.get("per_week") is not None:
        parts.append(f"{_num(freq['per_week'])}x per week")
    if freq.get("text"):
        parts.append(f'"{str(freq["text"])[:60]}"')
    return "; ".join(parts) or "-"


def _quotes(values: Any) -> str:
    quotes = [str(v)[:QUOTE_MAX_CHARS] for v in values or [] if isinstance(v, str) and v]
    return " / ".join(f'"{q}"' for q in quotes)


def _exercise_rows(item: dict, region: str, with_quotes: bool) -> list[str]:
    name = item.get("name") if isinstance(item.get("name"), dict) else {}
    names = [n for n in (name.get("sk"), name.get("en")) if n]
    shown = " / ".join(dict.fromkeys(names)) or str(item.get("name_as_spoken") or "-")
    if item.get("side"):
        shown += f" ({item['side']})"
    did = item.get("source_document_id")
    cells = [
        shown[:100],
        region,
        _dose_text(item.get("dose")),
        _frequency_text(item.get("frequency")),
        str(item.get("prescribed_date") or "-")[:10],
        f"doc:{did}" if did is not None else "doc:-",
    ]
    if item.get("unverified") or item.get("verification") == "unverified":
        cells.append("(unverified)")
    lines = [" | ".join(cells)]
    if with_quotes:
        if item.get("position") or item.get("equipment"):
            extra = [str(item[k])[:80] for k in ("position", "equipment") if item.get(k)]
            lines.append("  position/equipment: " + "; ".join(extra))
        if q := _quotes(item.get("instructions")):
            lines.append("  instructions: " + q)
        if q := _quotes(item.get("mistakes")):
            lines.append("  mistakes to avoid: " + q)
    return lines


def render_exercises(data: Any, args: dict | None = None, budget: int = RESULT_MAX_BYTES) -> str:
    """``exercise_program`` as compact rows, one exercise per line (grouped by
    body region, the tool's order), instructions and mistakes verbatim under
    it. Over the budget the quotes go first, then the LAST exercises are
    summarised to one line with their count (never silently)."""
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return fit(copy.deepcopy(data), budget)
    items: list[tuple[str, dict]] = []
    for g in groups:
        if not isinstance(g, dict):
            continue
        label = g.get("label") if isinstance(g.get("label"), dict) else {}
        region = " / ".join(dict.fromkeys(v for v in (label.get("en"), label.get("sk")) if v))
        for item in g.get("exercises") or []:
            if isinstance(item, dict):
                items.append((region or str(g.get("body_region") or "-"), item))
    unverified = sum(1 for _r, i in items if i.get("unverified"))

    def text(shown: list[tuple[str, dict]], with_quotes: bool) -> str:
        head = f"exercise_program: {len(items)} exercises"
        if unverified:
            head += f" ({unverified} unverified: from speech to text, nobody checked them yet)"
        lines = [head + ". Columns: " + EXERCISE_COLUMNS]
        for region, item in shown:
            lines += _exercise_rows(item, region, with_quotes)
        gone = len(items) - len(shown)
        if gone:
            lines.append(f"{OMITTED_MARK} {gone} more exercises to fit. {OMITTED_NOTE}")
        if not items:
            lines.append("(no exercises)")
        return "\n".join(lines)

    for with_quotes in (True, False):
        out = text(items, with_quotes)
        if len(out.encode()) <= budget:
            return out
    keep = len(items)
    while keep > 1:
        keep -= 1
        out = text(items[:keep], False)
        if len(out.encode()) <= budget:
            return out
    return text(items[:1], False)


BRIEF_VALUE = "value unit [flag] date doc:<id> (unverified)"


def _brief_ref_doc(item: dict) -> str:
    ref = item.get("source_ref") if isinstance(item.get("source_ref"), dict) else {}
    did = item.get("source_document_id") or ref.get("document_id")
    return f"doc:{did}" if isinstance(did, int) else "doc:-"


def _brief_value(p: dict) -> str:
    if not isinstance(p, dict):
        return "-"
    parts = [str(p.get("value")) if p.get("value") is not None else "-"]
    if p.get("unit"):
        parts.append(str(p["unit"]))
    if p.get("flag"):
        generic = ""
        if p.get("flag_source") == "generic":
            generic = ", generic range: the lab printed none"
        parts.append(f"[{p['flag']}{generic}]")
    parts.append(str(p.get("at") or "-")[:10])
    parts.append(_brief_ref_doc(p))
    if p.get("unverified"):
        parts.append("(unverified)")
    return " ".join(parts)


def _brief_label(obj: Any) -> str:
    if isinstance(obj, dict):
        return " / ".join(dict.fromkeys(v for v in (obj.get("en"), obj.get("sk")) if v)) or "-"
    return str(obj or "-")


def render_visit_brief(data: Any, args: dict | None = None, budget: int = RESULT_MAX_BYTES) -> str:
    """``visit_brief`` as compact sections, one item per line with its
    ``doc:<id>``. Over the budget the sections are cut from the end of each
    list (newest first stays), every cut said with its count."""
    if not isinstance(data, dict) or "window_start" not in data:
        return fit(copy.deepcopy(data), budget)

    def text(cap: int) -> str:
        visit = data.get("last_visit") or {}
        lines = [
            f"visit_brief: since {data.get('since') or '-'} ({data.get('since_source')}), "
            f"window from {data.get('window_start')}, today {data.get('today')}"
            + (f"; last visit {str(visit.get('at') or '-')[:10]} {visit.get('title') or ''} "
               f"{_brief_ref_doc(visit)}" if visit else "")
        ]  # fmt: skip
        cut = 0
        nd = data.get("new_documents") or {}
        lines.append(f"NEW DOCUMENTS: {nd.get('count', 0)}")
        for g in nd.get("by_category") or []:
            docs = g.get("documents") or []
            lines.append(f"- {_brief_label(g.get('label'))}: {g.get('count', len(docs))}")
            for d in docs[:cap]:
                lines.append(f"  {str(d.get('date') or '-')[:10]} {_brief_ref_doc(d)}")
            cut += max(0, len(docs) - cap) + int(g.get("omitted") or 0)
        lv = data.get("lab_values") or {}
        codes = lv.get("codes") or []
        lines.append(f"LAB VALUES since then ({len(codes)} tests). Per test: " + BRIEF_VALUE)
        for c in codes[: max(cap, 1) * 3]:
            vals = c.get("values") or []
            now = "; ".join(_brief_value(p) for p in vals[:cap])
            prev = _brief_value(c["previous"]) if c.get("previous") else "none"
            names = " / ".join(dict.fromkeys(v for v in (c.get("name_en"), c.get("name_sk")) if v))
            lines.append(f"- {c.get('code')} ({names}): {now} | previous: {prev}")
            cut += max(0, len(vals) - cap) + int(c.get("values_omitted") or 0)
        cut += max(0, len(codes) - max(cap, 1) * 3) + int(lv.get("omitted") or 0)
        ic = data.get("imaging_conclusions") or {}
        items = ic.get("items") or []
        lines.append(f"IMAGING CONCLUSIONS as printed: {len(items)}")
        for it in items[:cap]:
            mark = " (unverified)" if it.get("unverified") else ""
            lines.append(f"- {str(it.get('at') or '-')[:10]} {it.get('examination') or ''}: "
                         f'"{it.get("conclusion") or ""}" {_brief_ref_doc(it)}{mark}')  # fmt: skip
        cut += max(0, len(items) - cap) + int(ic.get("omitted") or 0)
        pl = data.get("planned") or {}
        items = pl.get("items") or []
        lines.append(f"PLANNED from today: {len(items)}")
        for it in items[:cap]:
            what = it.get("title") or it.get("value") or it.get("detail") or ""
            place = f" at {it['location']}" if it.get("location") else ""
            mark = " (unverified)" if it.get("unverified") else ""
            day = str(it.get("at") or "-")[:16]
            lines.append(f"- {day} {what}{place} {_brief_ref_doc(it)}{mark}")
        cut += max(0, len(items) - cap) + int(pl.get("omitted") or 0)
        nr = data.get("needs_review") or {}
        items = nr.get("items") or []
        lines.append(f"WAITING FOR REVIEW: {nr.get('count', 0)}")
        for it in items[:cap]:
            reasons = ", ".join(it.get("review_reasons") or []) or "-"
            lines.append(f"- {_brief_label(it.get('label'))} {str(it.get('date') or '-')[:10]} "
                         f"{_brief_ref_doc(it)} reasons: {reasons}")  # fmt: skip
        cut += max(0, len(items) - cap) + int(nr.get("omitted") or 0)
        qs = data.get("my_questions") or []
        lines.append(f"MY QUESTIONS (the caregiver's own notes, not facts): {len(qs)}")
        for q in qs[:cap]:
            topic = f"{q.get('topic')}: " if q.get("topic") else ""
            lines.append(f"- {topic}{q.get('question') or ''}")
        cut += max(0, len(qs) - cap)
        if cut:
            lines.append(f"{OMITTED_MARK} {cut} more items to fit. {OMITTED_NOTE}")
        return "\n".join(lines)

    for cap in (10, 5, 3, 2, 1):
        out = text(cap)
        if len(out.encode()) <= budget:
            return out
    return text(1)


_RENDERERS: dict[str, Callable[..., str]] = {
    "fact_series": render_series,
    "timeline": render_timeline,
    "exercise_program": render_exercises,
    "visit_brief": render_visit_brief,
}


def result_budget(name: str) -> int:
    """The byte budget of one tool result as the model sees it."""
    if name in ("fact_series", "visit_brief"):
        return SERIES_RESULT_MAX_BYTES
    return RESULT_MAX_BYTES


def has_renderer(name: str) -> bool:
    return name in _RENDERERS


def render(name: str, data: Any, args: dict | None = None, budget: int | None = None) -> str:
    """One tool result as the model sees it: compact rows for series-like tools,
    compact JSON (``fit``) otherwise. Works on a copy, so ``data`` stays whole
    for citations."""
    limit = result_budget(name) if budget is None else budget
    renderer = _RENDERERS.get(name)
    if renderer is not None:
        return renderer(data, args or {}, limit)
    return fit(copy.deepcopy(data), limit)


# ── execution ──


@dataclass
class ToolResult:
    name: str
    args: dict
    ok: bool
    data: Any
    text: str
    error: str | None = None
    normalized: int = 0  # date arguments ``normalize_args`` rewrote (a count)


def _error(name: str, args: dict, code: str) -> ToolResult:
    data = {"error": code}
    return ToolResult(name, args, False, data, _dumps(data), code)


# #1025: the chat scorecard re-checks a turn's grounding and citations against
# the very tool results the core saw. Inside ``record_results()`` every result
# of that context is appended to the yielded list (in memory, the scorecard's
# own job only); outside it nothing is kept.
_recorder: ContextVar[list | None] = ContextVar("oncofiles_chat_tool_recorder", default=None)


@contextmanager
def record_results() -> Iterator[list[ToolResult]]:
    results: list[ToolResult] = []
    token = _recorder.set(results)
    try:
        yield results
    finally:
        _recorder.reset(token)


RECORDED_SOURCE = "grounding_source"  # name of a recorded non-tool grounding source


def record_sources(texts: list[str]) -> None:
    """Inside ``record_results()``: also keep the deterministic texts the core
    grounds an answer against besides the tool results (the date plan's
    summary), so the scorecard's independent re-check sees the same pool."""
    recorded = _recorder.get()
    if recorded is not None:
        recorded.extend(ToolResult(RECORDED_SOURCE, {}, True, {}, t) for t in texts if t)


def record_result(result: ToolResult) -> None:
    """Inside ``record_results()``: also keep a result the core derived from a
    tool result and showed the model instead (the #1063 list preview). The full
    tool result's text may omit middle rows under the byte budget, so without
    this the scorecard's re-check would miss rows the model really saw."""
    recorded = _recorder.get()
    if recorded is not None:
        recorded.append(result)


async def run_tool(
    db,
    name: str,
    args: Any,
    *,
    today: str | None = None,
    data_days: list | None = None,
    limit_max: int | None = None,
    institutions: list[str] | None = None,
) -> ToolResult:
    """Run one allowlisted read tool for the scoped patient. Never raises.
    ``limit_max``: see ``clean_args`` (router only); ``institutions``: the
    patient's stored institution values (``normalize_args``)."""
    args, normalized = normalize_args(name, args, today, data_days, institutions)
    result = await _run_tool(db, name, args, limit_max)
    result.normalized = normalized
    recorded = _recorder.get()
    if recorded is not None:
        recorded.append(result)
    return result


async def _run_tool(db, name: str, args: Any, limit_max: int | None = None) -> ToolResult:
    clean, errors = clean_args(name, args, limit_max)
    if errors:
        return _error(name if name in SPECS else "unknown", clean, errors[0])
    fn = _functions()[name]
    ctx = _Ctx(db)
    try:
        if name == "document_detail":
            from oncofiles.chat.scope import chat_patient_id

            pid = chat_patient_id()
            row = await db.document_row(patient_id=pid, document_id=clean["document_id"])
            if row is None:
                return _error(name, clean, "not_found")
            if _doc_excluded(row):
                return _error(name, clean, EXCLUDED)
        extra = {}
        if name == "search_documents" and ("date_from" in clean or "date_to" in clean):
            extra["match_event_dates"] = True  # #1020: a sample / visit day counts too
        raw = await fn(ctx, **clean, **extra, patient_slug=None)
        data = json.loads(raw)
    except ValueError:  # the resolver's not-accessible text, a bad value
        return _error(name, clean, "not_found")
    except McpError as exc:  # #1391: a raised contract error
        missing = exc.code in (ErrorCode.NOT_FOUND, ErrorCode.PATIENT_NOT_ACCESSIBLE)
        return _error(name, clean, "not_found" if missing else "tool_error")
    except Exception as exc:  # noqa: BLE001 - one tool failing is data, not a crash
        logger.warning("chat: tool %s failed (%s)", name, type(exc).__name__)
        return _error(name, clean, "tool_failed")
    if isinstance(data, dict) and data.get("error"):
        err = data.get("error")
        if isinstance(err, dict):  # #1391: the MCP error envelope (reason, else code)
            err = err.get("reason") or err.get("code") or ""
        code = "not_found" if "not" in str(err).lower() else "tool_error"
        return _error(name, clean, code)
    data = _exclude_documents(name, data)
    data = _compact(_brief_document_ids(name, _exercise_document_ids(name, data)))
    if len(_RSID.findall(_dumps(data))) >= 3:  # genotype markers in any field: excluded
        return _error(name, clean, EXCLUDED)
    return ToolResult(name, clean, True, data, render(name, model_data(data), clean))


# ── citations (only from tool results) ──


@dataclass
class Candidate:
    document_id: int | None  # None only for a ``timeline`` row without a source document
    page: int | None
    label: str | None
    date: str | None
    verification: str | None
    verification_label: dict | None
    evidence: str | None
    values: list[str]
    kind: str = "document"  # document | timeline
    fact_id: str | None = None  # clinical_records.fhir_id of a fact row (#1052)
    date_kind: str | None = None  # document | sample | planned | event
    date_precision: str | None = None  # day | month | range
    drive_url: str | None = None  # the row's own Drive copy (none for holding:)
    dashboard_url: str | None = None  # /dashboard#doc=<id>[&page=<n>]
    match_text: str | None = None  # a search hit's page-text snippet (#1061)


def _first(d: dict, *keys):
    for k in keys:
        v = d.get(k)
        if v not in (None, ""):
            return v
    return None


def _first_source_document(sources: Any) -> int | None:
    """The first document id of a grouped row's ``sources`` (#1026: a model-read
    row merged from several documents keeps the FIRST row's
    ``source_document_id``, which may be empty while a later source names a
    document; such a row used to yield no citation at all)."""
    for s in sources if isinstance(sources, list) else []:
        did = s.get("document_id") if isinstance(s, dict) else None
        if isinstance(did, int) and not isinstance(did, bool):
            return did
    return None


def _candidate(d: dict, doc_id: int | None) -> Candidate | None:
    # #1051: the SourceRef (``source_ref``) first, else the legacy ``source``
    ref = d.get("source_ref") if isinstance(d.get("source_ref"), dict) else None
    src = ref or (d.get("source") if isinstance(d.get("source"), dict) else {})
    did = (
        _first(d, "source_document_id")
        or src.get("document_id")
        or _first_source_document(d.get("sources"))
        or doc_id
    )
    if not isinstance(did, int) or isinstance(did, bool):
        return None
    verification = d.get("verification")
    label = _first(d, "label", "code", "name", "title", "name_en", "category")
    if isinstance(label, dict):  # an {sk, en} name (an exercise, #1353)
        label = label.get("en") or label.get("sk")
    date = _first(d, "at", "effective_at", "document_date") or src.get("date")
    vlabel = d.get("verification_label")
    if not isinstance(vlabel, dict):
        vlabel = verification_label(verification, None)
    values = [str(v) for v in (d.get("value"), date) if v is not None and not isinstance(v, dict)]
    evidence = d.get("evidence") or src.get("evidence")
    page = _first(d, "page", "page_number") or src.get("page")
    drive = src.get("drive_url") or d.get("drive_url") or d.get("gdrive_url")
    dash = (
        src.get("dashboard_url")
        if src.get("document_id") == did and src.get("dashboard_url")
        else source_refs.dashboard_url(did, page)
    )
    return Candidate(
        document_id=did,
        page=page,
        label=str(label)[:80] if label is not None else None,
        date=str(date)[:25] if date is not None else None,
        verification=verification,
        verification_label=vlabel,
        evidence=str(evidence)[:160] if evidence else None,
        values=values,
        fact_id=_first(d, "fact_id") or src.get("fact_id"),
        date_kind=src.get("date_kind"),
        date_precision=src.get("date_precision") or d.get("date_precision"),
        drive_url=drive if isinstance(drive, str) and drive.startswith("https://") else None,
        dashboard_url=dash,
        match_text=d["match_snippet"] if isinstance(d.get("match_snippet"), str) else None,
    )


def citation_candidates(results: list[ToolResult]) -> list[Candidate]:
    """Every row of this turn's tool results that names a source document."""
    out: list[Candidate] = []

    def walk(obj: Any, doc_id: int | None) -> None:
        if isinstance(obj, list):
            for v in obj:
                walk(v, doc_id)
            return
        if not isinstance(obj, dict):
            return
        inner = doc_id
        if isinstance(obj.get("document"), dict) and isinstance(obj["document"].get("id"), int):
            inner = obj["document"]["id"]
            cand = _candidate(obj["document"], inner)
            if cand:
                out.append(cand)
        elif "filename" in obj and isinstance(obj.get("id"), int):  # a document row
            cand = _candidate(obj, obj["id"])
            if cand:
                out.append(cand)
        elif any(k in obj for k in ("value", "verification", "at")):
            cand = _candidate(obj, inner)
            if cand:
                out.append(cand)
        for k, v in obj.items():
            # a ``source`` is the row's own SourceRef, read by ``_candidate``,
            # never a row of its own
            if k not in ("document", "source", "source_ref"):
                walk(v, inner)

    for r in results:
        if r.ok:
            walk(r.data, None)
            if r.name == "timeline":
                out.extend(_timeline_rows_without_document(r.data))
    return out


def _timeline_rows_without_document(data: Any) -> list[Candidate]:
    """A timeline row (e.g. a planned date) whose source document is unknown is
    still a source: a ``timeline`` candidate with its date and label, no
    document id (#1020 tuning: an answered planned date always cites)."""
    rows = data.get("rows") if isinstance(data, dict) else None
    out: list[Candidate] = []
    for row in rows or []:
        if not isinstance(row, dict) or not row.get("at"):
            continue
        src = row.get("sources")
        has_doc = isinstance(row.get("source_document_id"), int) or any(
            isinstance(s, dict) and isinstance(s.get("document_id"), int) for s in src or []
        )
        if has_doc:
            continue
        label = _first(row, "title", "label", "value", "kind")
        verification = row.get("verification")
        vlabel = row.get("verification_label")
        out.append(
            Candidate(
                document_id=None,
                page=None,
                label=str(label)[:80] if label is not None else None,
                date=str(row["at"])[:25],
                verification=verification,
                verification_label=vlabel
                if isinstance(vlabel, dict)
                else verification_label(verification, None),
                evidence=None,
                values=[str(row["at"])],
                kind="timeline",
            )
        )
    return out

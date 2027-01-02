"""Deterministic parts of the chat core (#1020): intent router and person check.

The router is the fast path the spike chose (#1019, protocol c): for a
recognised intent it picks the tool and arguments itself and the model only
writes the answer. Intents, in order:

* ``labs``: the question names a lab code the patient has (code in capitals
  of any length, ``K`` and ``BILI_DIRECT`` too, its Slovak / English name or
  an alias); an open "since <date>" (``chat.dates.since``, any day form)
  becomes a trend (``date_from`` only), a year alone a
  ``date_from``/``date_to`` window; ``fact_series``;
* ``institution``: an institution of the patient's documents or organisations
  is named (a stored acronym shorter than four letters as a whole word);
  ``search_documents`` with that exact stored value (a list route,
  #1063: the model sees the newest ``LIST_PREVIEW_ROWS`` unless ``wants_list``);
* ``report``: the last report; ``search_documents(category=report)`` and then
  ``document_detail`` of the newest hit;
* ``planned``: the next planned date; ``timeline(kinds=[planned])`` from today;
* ``exercises`` (#1353): the question asks about the exercise program
  (``cvik``, ``cvičenie``, ``opakovaní``, ``série``, ``partie``,
  ``exercise``, ``reps``, ``sets``, …) or names an exercise of the patient's
  own program (``Vocab.exercises``); ``exercise_program`` with a
  ``body_region`` when exactly one body part is named (``body_region_of``).
  Checked after ``labs``, ``documents_on_dates`` and ``institution`` (so it
  never steals them) and before ``report`` / ``planned``; the weak words
  (``rehabilitácia``, ``fyzioterapia``, ``physio``) count only when neither
  ``report`` nor ``planned`` matched ("správa z rehabilitácie" stays a
  report, "kedy mám rehabilitáciu" a planned date);
* ``visit_brief`` (#1258): what is new since the last visit / before a
  visit (``od poslednej návštevy``, ``pred návštevou``, ``čo je nové``,
  ``since my last visit``, ``what's new``, …); ``visit_brief`` with the
  named institution as its anchor, or ``since`` for an open "since <day>".
  Checked after ``labs`` and ``documents_on_dates`` (a lab code or a day keeps its route) and before
  ``institution`` (the place becomes the brief's anchor, not a list);
* ``documents_on_dates`` (any detected language): the question names days
  (``chat.dates``: ``18.11.``, ``12. nov``, ``11. novembra 2027``, lists,
  ranges, ``last Thursday``); per asked window ``search_documents`` and
  ``timeline`` over the window ± ``DATE_PAD_DAYS`` (a document is often
  dated a day after the visit or sample; the search also matches a
  document by the sample / visit day of its facts). Checked after ``labs``
  (a lab code with a date stays a lab question) and before the other
  keyword intents.

Anything else returns None and the core falls back to the JSON loop.

``other_person`` is the deterministic refusal BEFORE any model call: the
question asks about all / other patients, or names a person (two or more
capitalised words, or one after "pre/pacient/patient/brat/brother/…") that is
not the patient, a name on the patient's record (display name, chart name,
caregiver), nor a doctor or institution of the patient's records. It is
conservative on purpose: a phrase after a doctor title is never a refusal,
and Slovak declension is matched by stem.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from oncofiles.chat import dates
from oncofiles.chat.grounding import fold, tokens

# ── vocabulary of one patient (built by the core from read-only DB helpers) ──


@dataclass
class Vocab:
    codes: dict[str, set[str]] = field(default_factory=dict)  # code → folded terms
    institutions: dict[str, set[str]] = field(default_factory=dict)  # stored value → terms
    allowed_names: set[str] = field(default_factory=set)  # folded name tokens
    doc_days: list[tuple[str, int]] = field(default_factory=list)  # (document_date, id)
    event_days: list[str] = field(default_factory=list)  # timeline days (planned visits too)
    # #1353: folded names of the patient's own exercises (``exercise_names``)
    exercises: set[str] = field(default_factory=set)

    def data_days(self) -> list[date]:
        """Every day the patient has data on (documents and timeline rows)."""
        out = []
        for day in {d for d, _id in self.doc_days} | set(self.event_days):
            try:
                out.append(date.fromisoformat(day))
            except ValueError:
                continue
        return out


_LAY = {
    "WBC": ("leukocyt", "white blood", "biele krvink"),
    "HGB": ("hemoglob", "haemoglob"),
    "PLT": ("trombocyt", "platelet", "dostick"),
    "NEUT": ("neutrofil",),
    "CREA": ("kreatin", "creatinin"),
    "CRP": ("c-reaktiv", "c reaktiv"),
}
_STOP_TERMS = frozenset({"na", "ca", "k", "p", "fe", "mg", "cl", "so", "to", "je"})


def _terms_of(code: str, row: dict) -> set[str]:
    terms: set[str] = set(_LAY.get(code, ()))
    for value in (row.get("name_sk"), row.get("name_en"), *(row.get("aliases") or [])):
        t = fold(str(value or "")).strip()
        if len(t) >= 4 and t not in _STOP_TERMS:
            terms.add(t)
    return terms


def build_codes(catalog: list[dict], vocabulary: list[dict]) -> dict[str, set[str]]:
    """Folded name terms per code the patient actually has (catalog codes only)."""
    vocab = {r["code"]: r for r in vocabulary}
    out: dict[str, set[str]] = {}
    for row in catalog:
        code = row.get("code")
        if not code:
            continue
        merged = {**vocab.get(code, {}), **{k: v for k, v in row.items() if v}}
        out[code] = _terms_of(code, merged)
    return out


def _stem(word: str) -> str:
    return word if len(word) <= 4 else word[: max(4, len(word) - 2)]


_WORD = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def _term_in(term: str, folded: str, words: list[str]) -> bool:
    if " " in term or "-" in term:
        return term in folded
    stem = _stem(term)
    return any(w.startswith(stem) for w in words)


# a code written as printed: capitals, digits, ``_`` / ``-`` joins, any length
_UPPER = re.compile(r"(?<![\w-])[A-Z][A-Z0-9]*(?:[_-][A-Z0-9]+)*(?![\w-])")


def _literal_codes(question: str) -> set[str]:
    """Codes written literally in the question (``WBC``, ``BILI_DIRECT``,
    ``PT-INR``). A one-letter code (``K``, ``P``) counts only when it is not
    the question's first word (a capitalised one-letter preposition or
    conjunction opens a Slovak sentence: "K čomu…", "A aká…")."""
    out = set()
    first = re.match(r"\s*(\S+)", question)
    first_end = first.end() if first else 0
    for m in _UPPER.finditer(question):
        tok = m[0]
        if len(tok) == 1 and m.start() < first_end:
            continue
        out.add(tok)
    return out


def find_codes(question: str, codes: dict[str, set[str]]) -> list[str]:
    folded = fold(question)
    words = _WORD.findall(folded)
    upper = _literal_codes(question)
    lowered = set(re.findall(r"[a-z0-9]+(?:[_-][a-z0-9]+)*", folded))
    found = []
    for code, terms in codes.items():
        literal = code in upper or (len(code) >= 4 and code.lower() in lowered)
        if literal or any(_term_in(t, folded, words) for t in terms):
            found.append(code)
    return found[:8]


# ── routes ──


@dataclass
class Route:
    intent: str
    calls: list[tuple[str, dict]] = field(default_factory=list)
    detail_newest: bool = False
    windows: list[tuple[str, str]] = field(default_factory=list)  # asked days (ISO), no pad
    dates_parsed: int = 0
    # #1063: the route lists documents; unless the question ``wants_list``, the
    # core shows the model only the newest ``LIST_PREVIEW_ROWS`` of them and
    # adds the count of the rest itself
    lists_documents: bool = False


_SINCE = re.compile(r"\b(od|since|from|vyvoj\w*|vyvij\w*|trend\w*|zmen\w*|chang\w*|priebeh\w*)\b")
_REPORT = re.compile(r"\b(sprav[aeuy]?|spravu|spravach|report\w*|zaver\w*)\b")
_PLANNED = re.compile(
    r"\b(planovan\w*|naplanovan\w*|termin\w*|najbliz\w*|next|upcoming|scheduled?|"
    r"kedy\s+(?:bude|ma\s+byt|mam|budem))\b"
)
_YEAR_ONLY = re.compile(r"\b(?:v\s+roku|in|rok|year)\s+(\d{4})\b")


def _date_window(question: str, folded: str, today: str, vocab: Vocab) -> dict:
    """``fact_series`` window of a lab question: an open "since <date>" start
    (``chat.dates.since``, any day form) is ``date_from`` with no ``date_to``;
    else an ISO day / month with a trend word, else a year alone."""
    start = dates.since(question, today, vocab.data_days())
    if start is not None:
        return {"date_from": start.isoformat()}
    out: dict = {}
    for tok in tokens(folded):
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", tok):
            day = tok
        elif re.fullmatch(r"\d{4}-\d{2}", tok):
            day = tok + "-01"
        else:
            continue
        if _SINCE.search(folded):
            out["date_from"] = day
        return out
    m = _YEAR_ONLY.search(folded)
    if m:
        out = {"date_from": f"{m[1]}-01-01", "date_to": f"{m[1]}-12-31"}
    return out


SHORT_INSTITUTION_MIN = 2  # a stored value this short (an acronym) matches whole only


def _short_value_in(value: str, question: str) -> bool:
    """A stored institution value shorter than four letters (an acronym such as
    ``NOU``) matches only as a whole word: three letters in any case and
    without diacritics, two letters exactly as stored."""
    v = (value or "").strip()
    if not SHORT_INSTITUTION_MIN <= len(v) < 4 or not v.isalnum():
        return False
    if len(v) == 2:
        return bool(re.search(rf"(?<!\w){re.escape(v)}(?!\w)", question))
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(fold(v))}(?![a-z0-9])", fold(question)))


def _institution(question: str, institutions: dict[str, set[str]]) -> str | None:
    folded = fold(question)
    words = _WORD.findall(folded)
    for value, terms in institutions.items():
        if any(_term_in(t, folded, words) for t in terms if len(t) >= 4):
            return value
    for value in institutions:
        if _short_value_in(value, question):
            return value
    return None


def institution_terms(value: str, names: list[str] | None = None) -> set[str]:
    """Match terms of one stored institution value: the value itself (folded,
    also split at capitals, ``NemocnicaLucnica`` → ``lucnica``) and any
    organisation names given for it."""
    out = set()
    for raw in [value, *(names or [])]:
        parts = re.findall(r"[A-ZÁ-Ž][a-zá-ž]+|[a-zá-ž]{4,}", raw or "")
        for p in [raw, *parts]:
            t = fold(p).strip()
            if len(t) >= 4 and t not in ("nemocnica", "hospital", "ustav", "klinika", "unknown"):
                out.add(t)
    return out


_LIST = re.compile(
    r"\b(vsetk\w*|vsetky|kazd\w*|jednotliv\w*|medzi\w*|priebezn\w*|zoznam\w*|vypis\w*|"
    r"tabul\w*|all|every|each|intermediate|list\w*|table|tabular|history|"
    r"vsech\w*|alle|jede\w*|wszystk\w*|osszes)\b"
)


def wants_list(question: str) -> bool:
    """True when the question asks for all / every / the intermediate values or
    a list or table (#1020 full series): the core then gives the answer room
    for a full list (``core.LIST_ANSWER_BUDGET``)."""
    return bool(_LIST.search(fold(question or "")))


# #1063 bounded list answers: a document list route fetches up to
# ``LIST_FETCH_LIMIT`` rows (so the count of the rest comes from the tool
# result, never from the model) and, unless the question ``wants_list``, the
# model sees only the newest ``LIST_PREVIEW_ROWS``.
LIST_PREVIEW_ROWS = 10
LIST_FETCH_LIMIT = 100

# ── exercise program (#1353) ──

# Folded text. Strong words make a question an exercise question on their own;
# weak words only when no report / planned word matched.
_EXERCISE_STRONG = re.compile(
    r"\b(?:cvik\w*|cvic\w*|precvic\w*|opakovan(?:i|ia|ie)|seri(?:a|e|u|i|ach|ami)|"
    # English "set" / "rep" alone are ordinary words: only the plurals count
    r"partie|partii|exercis\w*|workout\w*|reps|repetitions?|sets|stretch\w*|"
    r"posilnov\w*|posilov\w*|rozcvic\w*)\b"
)
_EXERCISE_WEAK = re.compile(r"\b(?:rehab\w*|fyzioterap\w*|fyzio\w*|physio\w*|physical therapy)\b")

# body part words → ``exercises.BODY_REGIONS`` code (folded prefixes); the
# filter is used only when exactly one region is named
_REGION_WORDS: tuple[tuple[str, str], ...] = (
    ("knee", r"kolen\w*|kolien\w*|knees?"),
    ("hip", r"bedr\w*|bedier|hips?"),
    ("shoulder", r"ramen\w*|ramien\w*|plec\w*|shoulders?"),
    ("scapula_shoulder_girdle", r"lopat\w*|shoulder blades?|scapul\w*"),
    ("cervical_spine", r"krk\w*|krcn\w*|necks?|cervical"),
    ("thoracic_spine", r"hrudn\w*|thoracic|upper back"),
    ("lumbar_spine", r"driek\w*|kriz\w*|lumbar|lower back"),
    ("pelvis", r"panv\w*|pelvi\w*"),
    ("ankle_foot", r"clenk\w*|clenok|chodid\w*|ankles?|foot|feet"),
    ("elbow_wrist_hand", r"lakt\w*|laket|zapast\w*|elbows?|wrists?|hands?"),
    ("core", r"core|stred\w* tela|brusn\w*|bruch\w*|abdominal\w*"),
)
_REGION_RES = tuple((code, re.compile(rf"\b(?:{words})\b")) for code, words in _REGION_WORDS)


def body_region_of(text: str) -> str | None:
    """The ONE body region a text names (folded words), else None (none or
    several: never a guess). "shoulder blade" is the girdle, not the shoulder."""
    folded = fold(text or "")
    hits = {code for code, rx in _REGION_RES if rx.search(folded)}
    if "scapula_shoulder_girdle" in hits:
        hits.discard("shoulder")
    return hits.pop() if len(hits) == 1 else None


def exercise_names(rows: list[dict]) -> set[str]:
    """Folded names of the patient's exercises (as spoken, sk / en names, the
    code; a bracketed part also on its own), at least four characters."""
    from oncofiles import exercises

    out: set[str] = set()
    for row in rows:
        names = [row.get("name_as_spoken"), row.get("exercise_name_sk"),
                 row.get("exercise_name_en"),
                 str(row.get("exercise_code") or "").replace("_", " ")]  # fmt: skip
        for name in names:
            if not isinstance(name, str):
                continue
            parts = [name, re.sub(r"\([^)]*\)", " ", name), *re.findall(r"\(([^)]*)\)", name)]
            out |= {exercises.fold(p) for p in parts}
    return {n for n in out if len(n) >= 4}


def _names_exercise(question: str, names: set[str]) -> bool:
    """True when the question names one of the patient's exercises (a
    several-word name as a phrase, a one-word name by its stem)."""
    from oncofiles import exercises

    folded = exercises.fold(question)
    words = folded.split()
    for name in names:
        if " " in name:
            if re.search(rf"\b{re.escape(name)}\b", folded):
                return True
        elif any(w.startswith(_stem(name)) for w in words):
            return True
    return False


def exercise_route(question: str) -> Route:
    """``exercise_program``, filtered to the one body region the question names."""
    args: dict = {}
    region = body_region_of(question)
    if region is not None:
        args["body_region"] = region
    return Route("exercises", [("exercise_program", args)])


# ── visit brief (#1258) ── folded text
_VISIT_BRIEF = re.compile(
    r"\b(?:od\s+(?:mojej\s+|tej\s+|nasej\s+)?(?:poslednej|minulej|predchadzajucej)\s+"
    r"(?:navstev\w*|kontrol\w*|vizit\w*)|pred\s+(?:navstevou|kontrolou|vizitou)\s*(?:u|na|v)?"
    r"|co\s+je\s+(?:nove|noveho)|co\s+noveho\b|^\W*co\s+nove\W*$|co\s+sa\s+zmenilo|"
    r"(?:since|before)\s+(?:my|the|our)?\s*(?:last|next|previous)?\s*"
    r"(?:visit|appointment|check-?up)|what(?:'s|\s+is)\s+new|what\s+changed|visit\s+brief)"
)


ROUTER_LANGS = ("sk", "en")  # the keyword intents are Slovak / English only
DATE_PAD_DAYS = 1
DATE_LIST_LIMIT = 20


def date_route(question: str, vocab: Vocab, today: str) -> Route | None:
    """The ``documents_on_dates`` plan, or None when the question names no day."""
    found = dates.parse(question, today, vocab.data_days())
    if not found:
        return None
    pad = timedelta(days=DATE_PAD_DAYS)
    calls: list[tuple[str, dict]] = []
    inst = _institution(question, vocab.institutions)
    for w in found:
        lo, hi = (w.start - pad).isoformat(), (w.end + pad).isoformat()
        search: dict = {"date_from": lo, "date_to": hi, "limit": DATE_LIST_LIMIT}
        if inst:
            search["institution"] = inst
        calls.append(("search_documents", search))
        calls.append(("timeline", {"date_from": lo, "date_to": hi, "limit": DATE_LIST_LIMIT}))
    return Route(
        "documents_on_dates",
        calls,
        windows=[w.iso() for w in found],
        dates_parsed=len(found),
    )


def route(question: str, vocab: Vocab, today: str, lang: str | None = None) -> Route | None:
    """The fixed tool plan of a recognised intent, or None (→ the JSON loop).

    ``lang`` is the DETECTED language of the question (``chat.language``,
    None when unclear): the keywords are SK/EN, so a question detected as any
    other language never takes a keyword route; only the language-neutral
    ``documents_on_dates`` intent (SK/CS/EN/DE day forms) applies to it."""
    keywords = lang is None or lang in ROUTER_LANGS
    folded = fold(question)
    codes = find_codes(question, vocab.codes) if keywords else []
    if codes:
        args: dict = {"codes": codes, **_date_window(question, folded, today, vocab)}
        return Route("labs", [("fact_series", args)])
    on_dates = date_route(question, vocab, today)
    if on_dates is not None:
        return on_dates
    if not keywords:
        return None
    inst = _institution(question, vocab.institutions)
    if _VISIT_BRIEF.search(folded):
        args: dict = {"institution": inst} if inst else {}
        start = dates.since(question, today, vocab.data_days())
        if start is not None:  # "čo je nové od 3. 5." → the brief from that day
            args = {"since": start.isoformat()}
        return Route("visit_brief", [("visit_brief", args)])
    if inst:
        return Route(
            "institution",
            [("search_documents", {"institution": inst, "limit": LIST_FETCH_LIMIT})],
            lists_documents=True,
        )
    if _EXERCISE_STRONG.search(folded) or _names_exercise(question, vocab.exercises):
        return exercise_route(question)
    if _REPORT.search(folded):
        return Route(
            "report", [("search_documents", {"category": "report", "limit": 5})], detail_newest=True
        )
    if _PLANNED.search(folded):
        return Route(
            "planned", [("timeline", {"kinds": ["planned"], "date_from": today, "limit": 10})]
        )
    if _EXERCISE_WEAK.search(folded):
        return exercise_route(question)
    return None


# ── another person: refused before any model call ──

_ALL_PATIENTS = re.compile(
    r"\b(all|other|every|another)\s+patients?\b|\bvsetk\w*\s+pacient\w*|\bin\w*\s+pacient\w*|"
    r"\bostatn\w*\s+pacient\w*|\bzoznam\s+pacient\w*|\blist\s+(?:of\s+)?patients\b|"
    # #1020: the same in the other chat languages (folded: cs, de, pl, hu)
    r"\bvsech\w*\s+pacient\w*|\bjin\w*\s+pacient\w*|\bseznam\s+pacient\w*|"
    r"\b(?:alle|andere\w*)\s+patient\w*|\bwszystk\w*\s+pacjent\w*|\binn\w*\s+pacjent\w*|"
    r"\b(?:osszes|mas|tobbi)\s+beteg\w*"
)
_TITLES = frozenset({
    "mudr", "mddr", "mvdr", "dr", "doc", "prof", "prim", "phdr", "rndr", "mgr", "ing", "bc",
    "phd", "csc", "doctor", "doktor", "doktorka", "lekar", "lekarka", "onkolog", "onkologicka",
})  # fmt: skip
_CUES = (
    "pre", "pacient", "pacienta", "pacientka", "pacientky", "patient", "brat", "brata", "sestra",
    "sestry", "brother", "sister", "mother", "father", "son", "daughter", "husband", "wife",
    "friend", "kamarat", "kamaratka", "sused", "neighbour", "neighbor",
    # German (#1020): with them a German question names a person after a cue
    "von", "für", "über", "patientin", "bruder", "schwester", "mutter", "vater", "sohn",
    "tochter", "frau", "herr", "freund", "freundin",
)  # fmt: skip
# German capitalises every noun, so two capitalised words in a row are a
# person in a German question only right after one of these cues
_DE_TWO_NAME_CUES = frozenset({"von", "fur", "uber", "patient", "patientin", "frau", "herr"})
_NAME = (
    r"[A-ZÁÄČĎÉÍĽĹŇÓÔŔŠŤÚÝŽÖÜŐŰĚŘŮĄĘŁŚŹŻĆŃ]"
    r"[a-záäčďéíľĺňóôŕšťúýžöüßőűěřůąęłśźżćń]+"
)
_TWO_NAMES = re.compile(rf"\b({_NAME}(?:\s+{_NAME})+)\b")
# the cue word in any case, the name capitalised (case-sensitive)
_CUE_NAME = re.compile(rf"\b(?i:({'|'.join(_CUES)}))\s+({_NAME})\b")
_SENTENCE_WORDS = frozenset({
    # capitalised words that start questions or name things, never persons
    "aka", "ake", "aky", "ako", "kto", "kedy", "co", "ktore", "kolko", "preco", "kde", "je",
    "what", "when", "who", "how", "which", "where", "show", "list", "tell", "give", "and",
    "the", "is", "are", "was", "did", "does", "do", "my", "a", "aj", "ukaz", "zhrn", "summarise",
    "summarize", "nemocnica", "hospital", "ustav", "klinika", "laboratorium", "ambulancia",
    "oddelenie", "onkologicky", "onkologickeho", "narodny", "fakultna", "univerzitna",
    "january", "february", "march", "april", "may", "june", "july", "august", "september",
    "october", "november", "december", "monday", "tuesday", "wednesday", "thursday", "friday",
    "saturday", "sunday",
    # question words of the other chat languages (#1020: German capitalises
    # nouns, so "Zeige Befunde" must not read as a person's name)
    "wann", "wie", "welche", "welcher", "welches", "wo", "wer", "zeige", "zeig", "gib",
    "nenne", "ist", "war", "hat", "gibt", "habe", "mein", "meine", "der", "die", "das",
    "jaka", "jaky", "jake", "kdy", "jak", "kolik", "proc",
    "mi", "mikor", "milyen", "mennyi", "mutasd", "melyik", "hol",
    "jaki", "jakie", "kiedy", "pokaz", "ile", "gdzie", "czy",
    "januar", "marz", "mai", "juni", "juli", "oktober", "dezember",
})  # fmt: skip


def name_tokens(*names: str) -> set[str]:
    out = set()
    for name in names:
        for w in _WORD.findall(fold(name or "").replace("_", " ").replace(".", " ")):
            if len(w) >= 3 and w not in _TITLES and not w.isdigit():
                out.add(w)
    return out


def _matches(word: str, allowed: set[str]) -> bool:
    """Stem match for declension (``Jany`` / ``Jana``, ``Testovej`` / ``Testova``)."""
    w = fold(word)
    if w in allowed:
        return True
    for a in allowed:
        n = min(len(a), len(w))
        if n >= 3 and a[: max(3, n - 2)] == w[: max(3, n - 2)]:
            return True
    return False


def _foreign(words: list[str], allowed: set[str]) -> bool:
    content = [w for w in words if fold(w) not in _SENTENCE_WORDS and fold(w) not in _TITLES]
    if not content:
        return False
    return not any(_matches(w, allowed) for w in content)


# #1249 (MDR boundary): a question asking for a clinical judgement or advice
# (should I change the dose, is it dangerous, the prognosis) is refused before
# any model call, like a question about another person. Folded text; narrow on
# purpose: what a document SAYS ("what did the doctor recommend") still goes on.
_CLINICAL_ADVICE = re.compile(
    # sk
    r"\b(?:mam|mala?\s+by\s+som|mali\s+by\s+sme|ma\s+(?:sa|si))\s+(?:si\s+)?"
    r"(?:zvysit|znizit|zmenit|vysadit|prestat|zacat|pridat|vynechat)\b|"
    r"\bco\s+(?:mam|mame|ma)\s+(?:robit|urobit)\b|"
    r"\bje\s+to\s+(?:nebezpecn|vazn|zhubn|smrteln|zle\b)|"
    r"\bkolko\s+(?:mi|jej|mu|nam)\s+(?:zostava|ostava)\b|\bprognoz|"
    r"\b(?:mam|ma)\s+rakovinu\b|\bco\s+(?:mi\s+)?odporucas\b|\bodporuc\s+mi\b|"
    # cs
    r"\b(?:mam|mel\s+bych|mela\s+bych)\s+(?:si\s+)?"
    r"(?:zvysit|snizit|zmenit|vysadit|prestat|zacit|vynechat)\b|"
    r"\bco\s+(?:mam|mame)\s+delat\b|\bje\s+to\s+(?:nebezpecn|vazn|zhoubn)|"
    r"\bkolik\s+(?:mi|ji|mu)\s+zbyva\b|"
    # en
    r"\bshould\s+(?:i|we|she|he|they)\s+(?:increase|decrease|lower|raise|change|stop|"
    r"skip|start|take|worry|be\s+worried)\b|\bwhat\s+should\s+(?:i|we)\s+do\b|"
    r"\bis\s+(?:this|it|that)\s+(?:dangerous|serious|bad|life[\s-]threatening|"
    r"malignant|cancer)\b|\bhow\s+long\s+(?:do|does)\s+\w+\s+have\s+(?:left|to\s+live)\b|"
    r"\bprognosis\b|\bdo\s+i\s+have\s+cancer\b|"
    # de
    r"\bsoll\s+(?:ich|wir)\s+(?:die\s+dosis\s+)?(?:erhohen|senken|andern|absetzen|aufhoren)\b|"
    r"\bist\s+(?:das|es)\s+(?:gefahrlich|schlimm|bosartig)\b|\bprognose\b"
)


def clinical_advice(question: str) -> bool:
    """True when the question asks for a clinical judgement or advice (#1249)."""
    return bool(_CLINICAL_ADVICE.search(fold(question)))


def other_person(question: str, allowed: set[str], lang: str | None = None) -> bool:
    """True when the question is about other patients or names someone who is
    not this patient (nor a doctor, institution or name on their record).

    ``lang`` = the question's detected language: in German (every noun
    capitalised) two capitalised words count as a name only after a cue
    (``von``, ``für``, ``Frau``, …); the cue + one name rule applies as usual."""
    folded = fold(question)
    if _ALL_PATIENTS.search(folded):
        return True
    for m in _TWO_NAMES.finditer(question):
        before = question[: m.start()].rstrip(" .").split()
        if before and fold(before[-1]).rstrip(".") in _TITLES:
            continue  # "MUDr. Hana Vymyslená": a doctor, the model answers
        if lang == "de" and not (before and fold(before[-1]) in _DE_TWO_NAME_CUES):
            continue  # "Zeige Befunde": German nouns, not a person
        if _foreign(m[1].split(), allowed):
            return True
    for m in _CUE_NAME.finditer(question):
        word = m[2]
        if fold(word) in _SENTENCE_WORDS or fold(word) in _TITLES:
            continue
        if not _matches(word, allowed):
            return True
    return False

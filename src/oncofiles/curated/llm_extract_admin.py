"""Administrative events printed in documents, read by the LOCAL model (#1674
step 4): a sick leave, a benefit decision, a disability assessment, insurance.

**Read only.** Nothing here stores anything: the operator dry run
(``tools.admin_extract``) counts what the model finds and how it compares with
the events the person already saved. A write path comes only after that dry run
was judged.

* The model lists each event with its kind, what happened, the dates exactly
  as printed and the printed passages they come from; it never computes a date
  and never copies a diagnosis.
* :func:`verify_item` is generic (no form knowledge): the evidence is printed
  on the page, and a date counts only when it is a full printed day standing in
  the evidence or in one of the date lines, which are printed too. A birth date
  never counts. A date that fails is left out and counted, never guessed; an
  item left without any date is dropped.
* The call path, parsing and diagnostics are the extractors' shared ones
  (``llm_extract_call``, ``llm_extract.parse_answer``).

Bump ``EXTRACTOR_VERSION`` on ANY change to the prompt or the schema.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable

from oncofiles import admin_events, cloud_guard
from oncofiles.curated import llm_extract as lx
from oncofiles.curated import llm_extract_call as xcall
from oncofiles.curated import verifier as vf
from oncofiles.curated.classify import _month_number
from oncofiles.curated.llm_extract import _text
from oncofiles.curated.llm_extract_call import AnswerError, PageResult
from oncofiles.curated.ocr_markers import strip_charts_pages

# v2: the page goes to the model without markdown emphasis; a date printed with
# a month name or slashes is checked like its dotted form; an answer that is no
# JSON is asked for once more; rule 7 and two worked examples (a decision that
# also states when the leave began, a form saying "fit for work from").
# v3: the second request says that the first answer was no JSON; masked shapes of
# a failed answer and of a dropped quote are reported (never a word of the page).
EXTRACTOR_VERSION = "llm-admin-v3"
CALLER = "extract_admin"
KIND = "events"
DATE_FIELDS = admin_events.DATE_FIELDS
FIELDS = ("kind", "action", *DATE_FIELDS, "issued_by", "evidence", "date_lines")
MAX_DATE_LINES = 4
MAX_MASKED = 5  # masked quotes per document in the report
ANSWER_ATTEMPTS = 2  # an answer that is no JSON is asked for once more


def _schema() -> dict:
    text = {"type": ["string", "null"]}
    props: dict = {f: text for f in (*DATE_FIELDS, "issued_by")}
    props |= {
        "kind": {"type": "string", "enum": list(admin_events.KINDS)},
        "action": {"type": "string", "enum": list(admin_events.ACTIONS)},
        "evidence": {"type": "string"},
        "date_lines": {"type": "array", "items": {"type": "string"}},
    }
    item = {"type": "object", "additionalProperties": False, "required": list(FIELDS),
            "properties": props}  # fmt: skip
    return {"type": "object", "additionalProperties": False, "required": [KIND],
            "properties": {KIND: {"type": "array", "items": item}}}  # fmt: skip


RESPONSE_FORMAT = {
    "type": "json_schema",
    "json_schema": {"name": "administrative_events", "strict": True, "schema": _schema()},
}


def _item(**values) -> dict:
    return {**dict.fromkeys(FIELDS), "date_lines": [], **values}


# ── worked examples: invented Slovak documents, dates 2027 and later ───────

EXAMPLES: tuple[tuple[str, dict], ...] = (
    (
        "Potvrdenie o dočasnej pracovnej neschopnosti\n"
        "Dátum narodenia: 02.01.2027\n"
        "Dočasná pracovná neschopnosť od: 05.04.2031\n"
        "Predpokladaný koniec: 19.04.2031\n"
        "Vystavil: MUDr. Vzorová",
        {KIND: [_item(
            kind="sick_leave", action="started", valid_from="05.04.2031",
            valid_until="19.04.2031", issued_by="MUDr. Vzorová",
            evidence="Dočasná pracovná neschopnosť od: 05.04.2031",
            date_lines=["Predpokladaný koniec: 19.04.2031"],
        )]},
    ),
    (
        "Kontrolné vyšetrenie 20.4.2031. Pacientka sa cíti lepšie.\n"
        "Odporúčanie: PN predĺžená do 14.5.2031, kontrola o mesiac.",
        {KIND: [_item(
            kind="sick_leave", action="extended", valid_until="14.5.2031",
            evidence="PN predĺžená do 14.5.2031",
        )]},
    ),
    (
        "Rozhodnutie o priznaní nemocenského\n"
        "V Lipovej dňa 2.5.2031\n"
        "Nemocenské sa priznáva od 15.4.2031.",
        {KIND: [_item(
            kind="benefit_decision", action="decided", event_date="2.5.2031",
            valid_from="15.4.2031", evidence="Nemocenské sa priznáva od 15.4.2031.",
            date_lines=["V Lipovej dňa 2.5.2031"],
        )]},
    ),
    (
        "Rozhodnutie č. 7\nLipová 9. mája 2031\n"
        "Pri dočasnej pracovnej neschopnosti vzniknutej 3. mája 2031 má poistenka nárok\n"
        "na nemocenské od 17. mája 2031.",
        {KIND: [
            _item(kind="benefit_decision", action="decided", event_date="9. mája 2031",
                  valid_from="17. mája 2031", evidence="nárok na nemocenské od 17. mája 2031",
                  date_lines=["Lipová 9. mája 2031"]),
            _item(kind="sick_leave", action="started", valid_from="3. mája 2031",
                  evidence="dočasnej pracovnej neschopnosti vzniknutej 3. mája 2031"),
        ]},
    ),
    (
        "Hlásenie o skončení dočasnej pracovnej neschopnosti\n"
        "Schopná práce od: 21.05.2031. Dôvod: choroba.",
        {KIND: [_item(
            kind="sick_leave", action="ended", event_date="21.05.2031",
            evidence="Schopná práce od: 21.05.2031",
        )]},
    ),
    (
        "Pacient poučený o liečbe, ďalšia kontrola 3.6.2031. PN netreba.",
        {KIND: []},
    ),
)  # fmt: skip

_INSTRUCTIONS = """You read one page of a Slovak or Czech document and list the administrative \
events it states about the patient. Answer with ONE JSON object {"events": [...]} and nothing else.

Kinds:
- sick_leave: temporary incapacity for work (PN, dočasná pracovná neschopnosť, ePN).
- benefit_decision: a decision about a benefit or allowance (nemocenské, dávka, príspevok).
- disability_assessment: an assessment or decision about disability (invalidita, ŤZP).
- insurance: an insurance policy or insurance decision.
- admin_other: another official decision or certificate with a validity period.
Actions: started (it begins), extended (it goes on, a new end), ended (it is over), decided (a \
decision was issued).

Rules:
1. Only what the page states as a fact about this patient. General information, a plan, a \
question or a negation ("PN netreba") is no event. No event on the page: {"events": []}.
2. event_date is the day the paper was issued or the thing was decided; valid_from and \
valid_until are the first and last day it holds. Copy each date exactly as printed. A date that \
is not printed is null: never compute, complete or guess one.
3. A visit date, a planned check-up or a date of birth is never one of these dates.
4. evidence is one passage copied word for word that states the event. date_lines are the \
printed lines, copied word for word, of dates that are not inside the evidence.
5. issued_by is the doctor or office printed as the issuer, else null.
6. Never copy a diagnosis, a personal number or an address into any field.
7. One page may state several events: a decision about a benefit that also says when the \
sick leave began gives both. "Fit for work from <day>" is sick_leave, ended, with that day as \
event_date. The expiry of an insurance card is no event.
"""


def _build_prompt() -> str:
    parts = [_INSTRUCTIONS]
    for n, (page, answer) in enumerate(EXAMPLES, 1):
        shown = json.dumps(answer, ensure_ascii=False)
        parts.append(f"\nExample {n}. Page:\n{page}\nAnswer:\n{shown}\n")
    return "".join(parts)


SYSTEM_PROMPT = _build_prompt()
MAX_SYSTEM_PROMPT_CHARS = 6_000


JSON_NOTE = (
    "\n\nYour last answer was not valid JSON. Answer with the JSON object only: every string "
    'in double quotes, and a double quote inside a copied text written as \\".'
)

# words that stay readable in a masked text: the answer's own keys and codes
_KNOWN_WORDS = frozenset(
    w
    for text in (KIND, *FIELDS, *admin_events.KINDS, *admin_events.ACTIONS, "null")
    for w in re.findall(r"[a-z]+", text)
)


def masked(text: str | None) -> str:
    """Digits as 9 and every word that is no key or code as a's (``lx.mask``)."""
    return lx.mask(text or "", _KNOWN_WORDS)


# ── answer → candidates → verified items ─────────────────────────────────


def parse_answer(text: str) -> dict:
    return {KIND: lx.parse_answer(text, key=KIND, whole_only=True)}


def parse_reasoning_channel(text: str) -> dict:
    """Never read: an answer only in the reasoning channel is not assessed."""
    raise AnswerError("reasoning_ambiguous", "reasoning channel is not read")


def normalize_item(raw) -> tuple[dict | None, str | None]:
    """(candidate, None) or (None, drop reason). Never invents a field."""
    if not isinstance(raw, dict):
        return None, "not_an_object"
    item: dict = {f: _text(raw.get(f)) for f in FIELDS if f != "date_lines"}
    lines = raw.get("date_lines")
    item["date_lines"] = [t for t in map(_text, lines if isinstance(lines, list) else []) if t][
        :MAX_DATE_LINES
    ]
    if item["kind"] not in admin_events.KINDS or item["action"] not in admin_events.ACTIONS:
        return None, "bad_code"
    if not item["evidence"]:
        return None, "no_evidence"
    return item, None


_EMPHASIS = re.compile(r"\*\*|__")
_NAMED_DAY = re.compile(r"(?<![\d.])(\d{1,2})\.\s*([^\W\d_]{3,12})\s+(\d{4})(?!\d)")
_SLASH_DAY = re.compile(r"(?<![\d/])(\d{1,2})/(\d{1,2})/(\d{4})(?![\d/])")


def plain(text: str | None) -> str:
    """``text`` without markdown emphasis (``**`` carries no printed text)."""
    return _EMPHASIS.sub("", text or "")


def dotted(text: str | None) -> str:
    """``plain`` with every full day in one spelling: "3. mája 2031" and
    "3/5/2031" read "3.5.2031". Used for checks only, on the page and on the
    quote alike; nothing is completed or guessed."""

    def named(m: re.Match) -> str:
        month = _month_number(m.group(2))
        return f"{m.group(1)}.{month}.{m.group(3)}" if month else m.group(0)

    return _SLASH_DAY.sub(r"\1.\2.\3", _NAMED_DAY.sub(named, plain(text)))


def verify_item(cand: dict, page_text: str, birth_dates=()) -> tuple[dict | None, Counter]:
    """(verified item or None, what was dropped and why). Dates come out as
    ISO days; ``None`` where nothing was printed or a check failed."""
    dropped: Counter = Counter()
    page_text = dotted(page_text)
    if not vf.evidence_match(dotted(cand["evidence"]), page_text, kv=True):
        dropped["item:evidence_not_on_page"] += 1
        return None, dropped
    printed = [dotted(cand["evidence"])]
    printed += [x for x in map(dotted, cand["date_lines"])
                if vf.evidence_match(x, page_text, kv=True)]  # fmt: skip
    births = vf._birth_isos(birth_dates)
    item = {**cand, "issued_by": None}
    for name in DATE_FIELDS:
        item[name] = None
        if not cand[name]:
            continue
        day = (vf.parse_printed_date(dotted(cand[name])) or "")[:10]
        if not day:
            why = "unparsed"
        elif day in births:
            why = "birth_date"
        elif not any(vf.date_exactly_printed(day, p) for p in printed):
            why = "not_in_evidence"
        else:
            item[name] = day
            continue
        dropped[f"{name}:{why}"] += 1
    if item["valid_from"] and item["valid_until"] and item["valid_from"] > item["valid_until"]:
        item["valid_from"] = item["valid_until"] = None
        dropped["valid_until:before_start"] += 1
    if cand["issued_by"]:
        if vf._bounded_in(vf.ws(cand["issued_by"]), vf.table_ws(page_text)):
            item["issued_by"] = cand["issued_by"]
        else:
            dropped["issued_by:not_on_page"] += 1
    if not any(item[f] for f in DATE_FIELDS):
        dropped["item:no_date"] += 1
        return None, dropped
    return item, dropped


# ── extraction ───────────────────────────────────────────────────────────


def extract_page(
    text: str,
    *,
    page_number: int,
    chat: Callable[..., str] | None = None,
    cfg: xcall.CallSettings | None = None,
) -> PageResult:
    """Blocking. Candidate events of one page (not yet verified)."""
    from oncofiles import config

    if not cloud_guard.local_only_job():
        raise cloud_guard.CloudForbiddenError("llm_extract_admin must run inside local_only()")
    res = PageResult(page_number=page_number)
    if not (text or "").strip():
        return res
    spent = 0.0
    answer = None
    for attempt in range(ANSWER_ATTEMPTS):  # sampling is not greedy: a second answer may be JSON
        res = PageResult(page_number=page_number)
        parts = xcall.call_page(
            res, text=plain(text), system=SYSTEM_PROMPT + (JSON_NOTE if attempt else ""),
            response_format=RESPONSE_FORMAT if config.LLM_CLINICAL_STRUCTURED_OUTPUT else None,
            parse_content=parse_answer, parse_reasoning=parse_reasoning_channel,
            cfg=cfg or xcall.settings(), chat=chat, label="admin extract", caller=CALLER,
            shape=lambda raw, used: lx.answer_shape(raw, _KNOWN_WORDS, field_used=used),
        )  # fmt: skip
        spent += res.seconds
        answer = res.answer if res.error_kind == "json_decode" else answer
        if res.error_kind != "json_decode":
            break
    res.seconds, res.answer = spent, answer  # the shape of the last answer that was no JSON
    for part in parts or []:
        for raw in part.parsed[KIND]:
            cand, why = normalize_item(raw)
            if cand is None:
                res.dropped[f"item:{why}"] += 1
                continue
            cand["page_number"] = page_number
            res.candidates.append(cand)
    return res


def extract_document(
    pages: list[tuple[int, str]],
    *,
    birth_dates=(),
    chat: Callable[..., str] | None = None,
    stop: Callable[[], bool] | None = None,
    cfg: xcall.CallSettings | None = None,
) -> dict:
    """Blocking. Extract + verify every page, one model call at a time.
    Returns the verified items and counts; nothing is stored."""
    cfg = cfg or xcall.settings()
    items: dict[tuple, dict] = {}
    dropped: Counter = Counter()
    errors: Counter = Counter()
    not_assessed: list[int] = []
    candidates = 0
    seconds = 0.0
    shapes: list[dict] = []
    quotes: list[str] = []
    pages = strip_charts_pages(pages)
    for number, text in pages:
        if stop and stop():
            not_assessed.append(number)
            continue
        res = extract_page(text, page_number=number, chat=chat, cfg=cfg)
        seconds += res.seconds
        dropped.update(res.dropped)
        if res.answer:
            shapes.append(res.answer)
        if not res.assessed:
            not_assessed.append(number)
            errors[res.error_kind or "other"] += 1
            continue
        candidates += len(res.candidates)
        for cand in res.candidates:
            item, why = verify_item(cand, text, birth_dates)
            dropped.update(why)
            if item is None:
                if why["item:evidence_not_on_page"]:
                    quotes.append(masked(cand["evidence"]))
                continue
            key = tuple(item[f] for f in ("kind", "action", *DATE_FIELDS))
            if key in items:  # the same event printed on two pages
                dropped["item:duplicate"] += 1
            items.setdefault(key, item)
    return {
        "items": list(items.values()), "pages": len(pages),
        "pages_not_assessed": not_assessed, "error_kinds": dict(sorted(errors.items())),
        "candidates": candidates, "kept": len(items), "dropped": dict(sorted(dropped.items())),
        "seconds": round(seconds, 1),
        "bad_answers_masked": shapes, "dropped_quotes_masked": quotes[:MAX_MASKED],
    }  # fmt: skip


def compare(item: dict, stored: list[dict]) -> str:
    """How a printed event relates to the stored ones of the record:
    ``matches`` (same event, no other date), ``adds_date`` (same event, a date
    the record does not know), ``differs`` (same event, another date) or
    ``new``. The same event = same kind and action with at least one date in
    common."""
    result = "new"
    for row in stored:
        if row["kind"] != item["kind"] or row["action"] != item["action"]:
            continue
        both = [f for f in DATE_FIELDS if item[f] and row[f]]
        if not any(item[f] == row[f] for f in both):
            continue
        if any(item[f] != row[f] for f in both):
            result = "differs"
        elif any(item[f] and not row[f] for f in DATE_FIELDS):
            return "adds_date"
        else:
            return "matches"
    return result

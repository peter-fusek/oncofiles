"""Day expressions in a chat question (#1020 date questions): SK / CS / EN / DE.

``parse(text, today, data_days)`` returns the asked days as ``Window`` s
(``start`` … ``end``, one day or a range), in the order they appear,
deduplicated, at most ``MAX_WINDOWS``. Recognised forms (matched on the
folded text: lower case, no diacritics):

* numeric: ``2027-11-18``, ``18.11.2027``, ``18. 11. 2027``, ``18/11/2027``,
  ``18.11.`` (no year), and ``18.11`` without the trailing dot only when the
  question holds another date or it follows a date preposition (``z``,
  ``dna``, ``on``, ``am`` …), because ``7.9`` alone is a decimal number;
* a month name in any case: ``18. novembra``, ``12. nov``, ``11. listopadu``,
  ``18. November 2027``, ``November 18``, ``18th of November``;
* lists and ranges: ``18.11. a 19.11``, ``11. či 12. nov``, ``17.–19. 11.``,
  ``medzi 10. a 20. novembrom``, ``od 10. do 20. 11.``, ``between 10 and 20
  November``, ``10.11.–20.11.2027`` (a bare day takes the month and year of
  the date after it);
* relative days: ``dnes`` / ``today`` / ``heute``, ``včera`` / ``yesterday``
  / ``gestern``, ``predvčerom``, and a past weekday (``minulý štvrtok``,
  ``last Thursday``, ``letzten Donnerstag``): its most recent occurrence
  before today. A weekday alone (``v piatok``, possibly a future visit) and a
  weekday next to a date (``v štvrtok 18.11.``) are not days of their own.

A month alone (``v novembri``, ``od marca 2027``) is not a day: no window.

A single day after a "since" word (``od 15. 5. 2031``, ``since 2031-05-15``,
``seit dem 15. Mai``, ``ab``, ``after``, ``po``) and joined to no other date
is the START of an open window, not an asked day: ``parse`` leaves it out and
``since`` returns it (a trend "since <date>" asks for everything after it,
never for documents of that one day). ``od 10. do 20. 11.`` stays a range.

Year of a day written without one: the explicit year of the date it is
joined to, else its most recent occurrence on or before ``today``; when the
patient has no document within ``DATA_NEAR_DAYS`` of that day but has one
near the same day of another year, the closest such year (``data_days``).

``strip_dates(text)`` removes the date expressions (the JSON loop moves a date the
model put into ``search_documents.text`` into the date filters).

Pure functions, no I/O, no logging.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

from oncofiles.chat.grounding import fold

MAX_WINDOWS = 4
MAX_RANGE_DAYS = 366
DATA_NEAR_DAYS = 3

# folded month words of SK, CS, EN and DE (every case form the chat sees)
_MONTH_WORDS: dict[int, tuple[str, ...]] = {
    1: ("januar", "januara", "januari", "januarom", "january", "janner", "jan", "leden",
        "ledna", "lednu", "lednem"),
    2: ("februar", "februara", "februari", "februarom", "february", "feb", "unor", "unora",
        "unoru", "unorem"),
    3: ("marec", "marca", "marci", "marcom", "march", "marz", "mar", "brezen", "brezna",
        "breznu", "breznem"),
    4: ("april", "aprila", "aprili", "aprilom", "apr", "duben", "dubna", "dubnu", "dubnem"),
    5: ("maj", "maja", "maji", "majom", "may", "mai", "kveten", "kvetna", "kvetnu", "kvetnem"),
    6: ("jun", "juna", "juni", "junom", "june", "cerven", "cervna", "cervnu", "cervnem"),
    7: ("jul", "jula", "juli", "julom", "july", "cervenec", "cervence", "cervenci",
        "cervencem"),
    8: ("august", "augusta", "auguste", "augustom", "aug", "srpen", "srpna", "srpnu",
        "srpnem"),
    9: ("september", "septembra", "septembri", "septembrom", "sept", "sep", "zari"),
    10: ("oktober", "oktobra", "oktobri", "oktobrom", "october", "okt", "oct", "rijen",
         "rijna", "rijnu", "rijnem"),
    11: ("november", "novembra", "novembri", "novembrom", "nov", "listopad", "listopadu",
         "listopadem"),
    12: ("december", "decembra", "decembri", "decembrom", "dezember", "dec", "dez",
         "prosinec", "prosince", "prosinci", "prosincem"),
}  # fmt: skip
MONTHS: dict[str, int] = {w: m for m, words in _MONTH_WORDS.items() for w in words}
_MONTH_RE = "|".join(sorted(MONTHS, key=len, reverse=True))

_WEEKDAYS: dict[str, int] = {}
for _i, _words in enumerate(
    (
        ("pondelok", "pondelka", "pondelky", "pondeli", "pondeli", "monday", "montag"),
        ("utorok", "utorka", "utery", "utere", "tuesday", "dienstag"),
        ("streda", "stredu", "stredy", "streda", "wednesday", "mittwoch"),
        ("stvrtok", "stvrtka", "ctvrtek", "ctvrtka", "thursday", "donnerstag"),
        ("piatok", "piatka", "patek", "patku", "friday", "freitag"),
        ("sobota", "sobotu", "soboty", "saturday", "samstag"),
        ("nedela", "nedelu", "nedele", "nedeli", "sunday", "sonntag"),
    )
):
    for _w in _words:
        _WEEKDAYS[_w] = _i
_WEEKDAY_RE = "|".join(sorted(_WEEKDAYS, key=len, reverse=True))

_RANGE_WORDS = ("do", "az", "to", "until", "till", "bis", "-", "–", "—")
_LIST_WORDS = ("a", "and", "und", "alebo", "or", "ci", "oder", "nebo", ",", "&")
_RANGE_LEADS = ("medzi", "mezi", "between", "zwischen", "od", "from", "vom", "von", "ab")
_CONNECTOR = r"(?:–|—|-|,|&|\ba\b|\band\b|\bund\b|\balebo\b|\bor\b|\bci\b|\boder\b|\bnebo\b|" \
    r"\bdo\b|\baz\b|\bto\b|\buntil\b|\btill\b|\bbis\b)"  # fmt: skip
_PREPOSITION = re.compile(r"(?:\b(?:z|zo|ze|dna|dnia|dne|on|am|vom|from|od|do|since)\s*)$")
# the folded words of a relative day
_RELATIVE = {
    "dnes": 0, "dneska": 0, "today": 0, "heute": 0,
    "vcera": 1, "yesterday": 1, "gestern": 1,
    "predvcerom": 2, "predevcirem": 2, "vorgestern": 2,
}  # fmt: skip
_LAST = r"(?:minul\w*|posledn\w*|last|letzt\w*|vergangen\w*)"
# a "since" word right before a lone date: the date opens a window (no end)
_OPEN_LEAD = re.compile(r"\b(?:od|odo|since|seit(?:\s+de[mn])?|ab|after|po)\s*$")


@dataclass(frozen=True)
class Window:
    start: date
    end: date
    explicit_year: bool = True

    @property
    def single(self) -> bool:
        return self.start == self.end

    def iso(self) -> tuple[str, str]:
        return self.start.isoformat(), self.end.isoformat()


@dataclass
class _Atom:
    start: int  # span in the folded text
    end: int
    day: int
    month: int
    year: int | None
    bare: bool = False  # a day number without its own month (takes the next atom's)


def _patterns() -> list[tuple[re.Pattern, str]]:
    m = _MONTH_RE
    return [
        (re.compile(r"(?<![\d.])(\d{4})-(\d{1,2})-(\d{1,2})(?![\d])"), "ymd"),
        (re.compile(r"(?<![\d.])(\d{1,2})\s?[./]\s?(\d{1,2})\s?[./]\s?(\d{4})(?!\d)"), "dmy"),
        (re.compile(r"(?<![\d.,])(\d{1,2})\.\s?(\d{1,2})\.(?!\s?\d)"), "dm"),
        (
            re.compile(
                rf"(?<![\d.,])(\d{{1,2}})(?:\.|st|nd|rd|th)?\s*(?:of\s+)?({m})\b\.?(?:,?\s*(\d{{4}})(?!\d))?"
            ),
            "d_month",
        ),
        (re.compile(rf"\b({m})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?(?!\d)(?:,?\s+(\d{{4}})(?!\d))?"),
         "month_d"),
    ]  # fmt: skip


_PATTERNS = _patterns()
_DM_LOOSE = re.compile(r"(?<![\d.,])(\d{1,2})\.(\d{1,2})(?![\d.,])")
_BARE_DAY = re.compile(r"(?<![\d.,])(\d{1,2})(?:\.|st|nd|rd|th)?\s*$")


def _valid(day: int, month: int) -> bool:
    return 1 <= month <= 12 and 1 <= day <= 31


def _atoms(folded: str) -> list[_Atom]:
    taken = [False] * len(folded)
    atoms: list[_Atom] = []

    def free(a: int, b: int) -> bool:
        return not any(taken[a:b])

    def add(a: int, b: int, day: int, month: int, year: int | None) -> None:
        if not _valid(day, month) or (year is not None and not 1900 <= year <= 2200):
            return
        for i in range(a, b):
            taken[i] = True
        atoms.append(_Atom(a, b, day, month, year))

    for pattern, kind in _PATTERNS:
        for mt in pattern.finditer(folded):
            if not free(mt.start(), mt.end()):
                continue
            if kind == "ymd":
                add(mt.start(), mt.end(), int(mt[3]), int(mt[2]), int(mt[1]))
            elif kind == "dmy":
                add(mt.start(), mt.end(), int(mt[1]), int(mt[2]), int(mt[3]))
            elif kind == "dm":
                add(mt.start(), mt.end(), int(mt[1]), int(mt[2]), None)
            elif kind == "d_month":
                add(mt.start(), mt.end(), int(mt[1]), MONTHS[mt[2]], int(mt[3]) if mt[3] else None)
            else:
                add(mt.start(), mt.end(), int(mt[2]), MONTHS[mt[1]], int(mt[3]) if mt[3] else None)
    # "18.11" without the trailing dot: only with another date or after a preposition
    for mt in _DM_LOOSE.finditer(folded):
        if not free(mt.start(), mt.end()):
            continue
        if atoms or _PREPOSITION.search(folded[: mt.start()]):
            add(mt.start(), mt.end(), int(mt[1]), int(mt[2]), None)
    atoms.sort(key=lambda a: a.start)
    # bare days before a dated atom: "11. a 12. nov", "17.–19. 11.", "between 10 and 20 nov"
    out: list[_Atom] = []
    for atom in atoms:
        out.extend(_bare_days_before(folded, atom, out[-1].end if out else 0))
        out.append(atom)
    return out


def _bare_days_before(folded: str, atom: _Atom, floor: int) -> list[_Atom]:
    found: list[_Atom] = []
    head_end = atom.start
    while True:
        head = folded[floor:head_end]
        conn = re.search(rf"{_CONNECTOR}\s*$", head)
        if not conn:
            break
        before = head[: conn.start()].rstrip()
        bare = _BARE_DAY.search(before)
        if not bare:
            break
        day = int(bare[1])
        if not 1 <= day <= 31:
            break
        pos = floor + bare.start()
        found.insert(0, _Atom(pos, floor + bare.end(), day, atom.month, atom.year, bare=True))
        head_end = pos
    return found


def _connector(folded: str, a: _Atom, b: _Atom) -> str | None:
    """``range`` | ``list`` for two neighbouring atoms, None when unrelated."""
    between = folded[a.end : b.start].strip(" .")
    if len(between) > 12:
        return None
    lead = folded[max(0, a.start - 12) : a.start]
    words = re.findall(r"[a-z]+|[–—\-,&]", between)
    if not words:
        return None
    if any(w in _RANGE_WORDS for w in words):
        return "range"
    if any(w in _LIST_WORDS for w in words):
        if any(re.search(rf"\b{x}\b", lead) for x in _RANGE_LEADS if x not in ("od", "from")):
            return "range"  # "medzi 10. a 20.", "between 10 and 20"
        return "list"
    return None


def _on_or_before(day: int, month: int, year: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def infer_year(day: int, month: int, today: date, data_days: list[date] | None = None) -> date:
    """The day without a year: its most recent occurrence on or before ``today``,
    or the year of the patient's data near that day (module docstring)."""
    recent = None
    for year in range(today.year, today.year - 8, -1):
        d = _on_or_before(day, month, year)
        if d is not None and d <= today:
            recent = d
            break
    if recent is None:  # 29 February without a leap year in reach
        recent = date(today.year, month, min(day, 28))
    if not data_days:
        return recent

    def near(d: date) -> bool:
        return any(abs((x - d).days) <= DATA_NEAR_DAYS for x in data_days)

    if near(recent):
        return recent
    years = sorted({x.year for x in data_days}, key=lambda y: (abs(y - recent.year), -y))
    for year in years:
        d = _on_or_before(day, month, year)
        if d is not None and near(d):
            return d
    return recent


def _relative(folded: str, today: date) -> list[tuple[int, date]]:
    out: list[tuple[int, date]] = []
    for word, back in _RELATIVE.items():
        for mt in re.finditer(rf"\b{word}\b", folded):
            out.append((mt.start(), today - timedelta(days=back)))
    for mt in re.finditer(rf"\b({_LAST})\s+({_WEEKDAY_RE})\b", folded):
        wd = _WEEKDAYS[mt[2]]
        back = (today.weekday() - wd) % 7
        if back == 0:
            back = 7  # "last Thursday" on a Thursday: a week ago
        out.append((mt.start(), today - timedelta(days=back)))
    return out


def parse(text: str, today: date | str, data_days: list[date] | None = None) -> list[Window]:
    """The asked days of ``text`` (see the module docstring)."""
    return _windows(text, today, data_days)[0]


def since(text: str, today: date | str, data_days: list[date] | None = None) -> date | None:
    """The start of an open "since <date>" window of ``text`` (the first one),
    or None. Such a day is never one of ``parse``'s asked days."""
    opens = _windows(text, today, data_days)[1]
    return opens[0] if opens else None


def _windows(
    text: str, today: date | str, data_days: list[date] | None
) -> tuple[list[Window], list[date]]:
    if isinstance(today, str):
        today = date.fromisoformat(today[:10])
    folded = fold(text or "")
    atoms = _atoms(folded)
    # groups of atoms joined by a connector (a list or a range)
    groups: list[tuple[str, list[_Atom]]] = []
    for atom in atoms:
        if groups:
            kind = _connector(folded, groups[-1][1][-1], atom)
            if kind is not None and (groups[-1][0] in ("one", kind)):
                groups[-1] = (kind, [*groups[-1][1], atom])
                continue
        groups.append(("one", [atom]))
    windows: list[Window] = []
    opens: list[date] = []
    for kind, members in groups:
        year = next((a.year for a in reversed(members) if a.year is not None), None)
        lone = kind == "one" and len(members) == 1
        is_open = lone and bool(_OPEN_LEAD.search(folded[: members[0].start]))
        days: list[tuple[date, bool]] = []
        for a in members:
            if a.year is not None or year is not None:
                d = _on_or_before(a.day, a.month, a.year or year)
                if d is not None:
                    days.append((d, True))
            else:
                days.append((infer_year(a.day, a.month, today, data_days), False))
        if not days:
            continue
        if is_open:
            opens.append(days[0][0])
            continue
        if kind == "range" and len(days) >= 2:
            start, end = days[0][0], days[-1][0]
            if start > end and not days[0][1]:
                start = _on_or_before(start.day, start.month, start.year - 1) or start
            if start > end:
                start, end = end, start
            if (end - start).days <= MAX_RANGE_DAYS:
                windows.append(Window(start, end, all(e for _d, e in days)))
            continue
        windows.extend(Window(d, d, explicit) for d, explicit in days)
    if not windows and not opens:  # a weekday next to a date is only its name
        for _pos, d in _relative(folded, today):
            windows.append(Window(d, d, False))
    out: list[Window] = []
    for w in windows:
        if w not in out and all((w.start, w.end) != (o.start, o.end) for o in out):
            out.append(w)
    return out[:MAX_WINDOWS], opens


_FILLER = re.compile(
    r"^(?:dokument\w*|document\w*|docs?|subor\w*|files?|z|zo|ze|from|on|am|vom|dna|dnia|dne|"
    r"a|and|und|ci|alebo|or|oder|nebo|od|do|az|to|bis|medzi|mezi|between|den|dni|day|days|"
    r"datum\w*|date|dates|tag|von|aus|of|the|v|vo|na)$"
)


def strip_dates(text: str) -> str:
    """``text`` without its date expressions; empty when only filler words
    (``dokumenty``, ``z``, ``a`` …) are left."""
    raw = text or ""
    folded = fold(raw)
    if len(folded) != len(raw):
        return raw  # folding changed the length: positions do not map; leave it
    atoms = _atoms(folded)
    if not atoms:
        return raw
    keep = list(raw)
    for a in atoms:
        for i in range(a.start, a.end):
            keep[i] = " "
    rest = re.sub(r"[–—,&]+", " ", "".join(keep))
    words = rest.split()
    if all(_FILLER.match(fold(w).strip(".?!:;")) for w in words):
        return ""
    return " ".join(words)


def window_text(start: date, end: date, lang: str) -> str:
    """One asked window for a person: ``18. 11. 2027`` or ``17.–19. 11. 2027``
    (English: ISO dates)."""
    if lang == "en":
        return start.isoformat() if start == end else f"{start.isoformat()} – {end.isoformat()}"
    if start == end:
        return f"{start.day}. {start.month}. {start.year}"
    if (start.year, start.month) == (end.year, end.month):
        return f"{start.day}.–{end.day}. {end.month}. {end.year}"
    return f"{start.day}. {start.month}. {start.year} – {end.day}. {end.month}. {end.year}"

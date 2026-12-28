"""The weekly operator summary as a mail a person can read (#709 digest).

Pure: :func:`digest_mail` turns the counts of ``adoption.week`` and the week's
release notes into (subject, text, html) with the blocks of ``mail_kit``, in
the look of every other Oncofiles mail. Slovak only (the operator's language),
Oncofiles brand (operator mails keep the default sender).

Order: the conclusion in one sentence, what waits for a person, four numbers
next to the week before (the change in words, never by colour alone), who used
it, what is new, one button. Rows and numbers without any activity are left
out or folded into one line. Never a document, a value, a file name or an
address; patients by display name only when ``names`` (maintainer decision
2026-12-04), else by slug.
"""

from __future__ import annotations

import re
from datetime import date

from oncofiles.mail_kit import (
    A,
    _button,
    _h,
    _p,
    _table,
    _tiles,
    _title,
    _ul,
    render_parts,
)
from oncofiles.mail_text import plural

BRAND = "Oncofiles"
LABEL_MAX = 60
ROWS_MAX = 10
NEWS_MAX = 3
NBSP = "\u00a0"

PEOPLE = ("človek", "ľudia", "ľudí")
USES = ("použitie", "použitia", "použití")
DOCS = ("dokument", "dokumenty", "dokumentov")
RECORDS = ("nový záznam", "nové záznamy", "nových záznamov")


def number(n: int) -> str:
    """``12760`` -> ``12 760`` (a no-break space between thousands)."""
    return f"{int(n):,}".replace(",", NBSP)


def counted(n: int, forms: tuple[str, str, str]) -> str:
    return f"{number(n)} {plural('sk', n, forms)}"


def period(first: date, last: date, *, year: bool = True) -> str:
    """``21. – 27. 12. 2026``; the month and year of the first day only when
    they differ."""
    start = f"{first.day}."
    if (first.month, first.year) != (last.month, last.year):
        start += f" {first.month}."
    if first.year != last.year:
        start += f" {first.year}"
    end = f"{last.day}. {last.month}."
    if year or first.year != last.year:
        end += f" {last.year}"
    # a line may break only after the dash
    return f"{start} –".replace(" ", NBSP) + " " + end.replace(" ", NBSP)


def change(now: int, before: int) -> str:
    if now == before:
        return "bez zmeny"
    word = "viac" if now > before else "menej"
    return f"o {number(abs(now - before))} {word}"


def label(patient: dict, names: bool) -> str:
    raw = patient.get("display_name") if names else patient.get("slug")
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(raw or patient.get("slug") or "-")).strip()
    return text[:LABEL_MAX] or "-"


def _people_sentence(data: dict) -> str:
    n, month = data["people"], data["people_30d"]
    if not n:
        out = "Minulý týždeň Oncofiles nikto nepoužil"
    else:
        verb = plural("sk", n, ("používal", "používali", "používalo"))
        out = f"Minulý týždeň Oncofiles {verb} {counted(n, PEOPLE)}"
    return f"{out}, za posledných 30 dní {counted(month, PEOPLE)}." if month else f"{out}."


def _errors(data: dict) -> list[str]:
    out = []
    if data["ai_errors"]:
        out.append(
            f"AI asistent dostal chybu pri {number(data['ai_errors'])} "
            f"z {number(data['ai_calls'])} {'použitia' if data['ai_calls'] == 1 else 'použití'}."
        )
    if data["chat_errors"]:
        out.append(
            f"Chat skončil chybou pri {number(data['chat_errors'])} "
            f"z {number(data['chat_turns'])} {'otázky' if data['chat_turns'] == 1 else 'otázok'}."
        )
    return out


def _waiting(rows: list[dict], names: bool) -> list[str]:
    held = [p for p in rows if p["review"]]
    if not held:
        return []
    total = sum(p["review"] for p in held)
    verb = plural("sk", total, ("čaká", "čakajú", "čaká"))
    if len(held) == 1:
        who = label(held[0], names)
    else:
        who = ", ".join(f"{label(p, names)} {number(p['review'])}" for p in held)
    return [f"Na kontrolu {verb} {counted(total, DOCS)}: {who}."]


def _cell(n: int) -> str:
    return number(n) if n else ""


def digest_mail(
    data: dict, *, names: bool, news: list[tuple[str, str]] = (), admin_url: str, logo_img=None
) -> tuple[str, str, str]:
    """(subject, text, html). ``news`` = (title, url) of the week's releases."""
    rows = data["patients"]
    errors = _errors(data)
    todo = errors + _waiting(rows, names)
    lead = _people_sentence(data)
    fine = data["ai_calls"] or data["chat_turns"]
    if fine and not errors:
        lead += " AI asistenti aj chat odpovedali bez chýb."

    blocks: list = [
        _title(f"Týždeň {period(data['first'], data['last'])}"),
        _p(lead),
        _h("Treba sa pozrieť"),
        _ul(*todo) if todo else _p("Nič nečaká."),
        _h("Čísla a zmena za týždeň"),
        _tiles(
            ("Ľudia", number(data["people"]), change(data["people"], data["people_before"])),
            (
                "Použitia cez AI asistenta",
                number(data["ai_calls"]),
                change(data["ai_calls"], data["ai_calls_before"]),
            ),
            (
                "Otázky v chate",
                number(data["chat_turns"]),
                change(data["chat_turns"], data["chat_turns_before"]),
            ),
            (
                "Nové dokumenty",
                number(data["documents"]),
                change(data["documents"], data["documents_before"]),
            ),
        ),
        _h("Kto Oncofiles používal"),
    ]

    used = sorted(
        (p for p in rows if p["active_days"]),
        key=lambda p: (-p["active_days"], -p["ai_calls"], label(p, names)),
    )
    if used:
        blocks.append(
            _table(
                ("Záznam", "Aktívne dni", "Cez AI asistenta", "Otázky v chate", "Návštevy webu"),
                *(
                    (
                        label(p, names) + (" (skúšobný účet)" if p["trial"] else ""),
                        _cell(p["active_days"]),
                        _cell(p["ai_calls"]),
                        _cell(p["chat_turns"]),
                        _cell(p["web_visits"]),
                    )
                    for p in used[:ROWS_MAX]
                ),
            )
        )
    if len(used) > ROWS_MAX:
        blocks.append(_p(f"A ďalšie aktívne záznamy: {number(len(used) - ROWS_MAX)}."))
    idle = [label(p, names) for p in rows if not p["active_days"]]
    if idle:
        shown = ", ".join(idle[:ROWS_MAX])
        more = f" a ďalšie ({number(len(idle) - ROWS_MAX)})" if len(idle) > ROWS_MAX else ""
        blocks.append(_p(f"Bez aktivity: {shown}{more}."))
    fresh = sum(1 for p in rows if p["is_new"])
    if fresh:
        verb = plural("sk", fresh, ("Pribudol", "Pribudli", "Pribudlo"))
        blocks.append(_p(f"{verb} {counted(fresh, RECORDS)}."))

    if news:
        blocks += [_h("Čo je nové v aplikácii"), _ul(*([A(t, u)] for t, u in news[:NEWS_MAX]))]
    blocks.append(_button("Otvoriť správu systému", admin_url))

    footer = [
        _p(
            "Prehľad chodí každý pondelok ráno. Sú v ňom len počty, "
            "žiadne dokumenty ani zdravotné údaje."
        ),
        _p(BRAND),
    ]
    days = period(data["first"], data["last"], year=False)
    fact = (
        f"{counted(data['people'], PEOPLE)}, {counted(data['ai_calls'], USES)} cez AI asistenta"
        if data["people"] or data["ai_calls"]
        else "bez aktivity"
    )
    subject = f"Oncofiles {days}: {fact}".replace(NBSP, " ")
    text, html = render_parts(
        "sk", subject, lead, blocks, footer, logo=BRAND.lower(), logo_img=logo_img
    )
    return subject, text.replace(NBSP, " "), html

"""Small text helpers of the plain-text e-mails (#1262 phase 0). Stdlib only.

One mail is written in ONE language: the language its sender was chosen by
(``mailer.sender_for(lang).lang``). The helpers here keep the builders short:

* :func:`mail_lang` — ``"sk"`` or ``"en"`` (anything else is English);
* :func:`plural` — the noun form for a count: Slovak 1 / 2-4 / 5+ (0 takes the
  5+ form), English 1 / other;
* :func:`count_phrase` — the count followed by that form;
* :func:`reason_lines` — the "not saved" sentence of a receipt: the reasons
  in plain words and their counts, never the internal code;
* :func:`format_day` — one day as people write it: ``20 January 2027`` /
  ``20. 1. 2027`` (unslop U-033: never an ISO date in a mail);
* :data:`BRAND` — the closing line of a mail in that language;
* :data:`SK_BRAND_NOTE` — the one parenthesis a Slovak mail adds at its first
  oncofiles.com address (unslop U-053, maintainer decision B5).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

BRAND = {"sk": "Zdravomat", "en": "Oncofiles"}
OTHER_REASON = {"sk": "iný dôvod", "en": "other reason"}
NOT_SAVED = {"sk": "Neuložené", "en": "Not saved"}
# shown only when some file was not saved for a reason without its own text
ASK_WHY = {
    "sk": "Ak chcete vedieť prečo, odpovedzte na tento e-mail a pozrieme sa na to.",
    "en": "To find out why, reply to this e-mail and we will check.",
}
# B5: a Slovak mail names an oncofiles.com address only with this note, once
SK_BRAND_NOTE = "(Oncofiles je anglický názov Zdravomatu)"
MONTHS_EN = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)  # fmt: skip

FILES = {"sk": ("súbor", "súbory", "súborov"), "en": ("file", "files")}
DOCUMENTS = {"sk": ("dokument", "dokumenty", "dokumentov"), "en": ("document", "documents")}


def mail_lang(value) -> str:
    """``"sk"`` for Slovak, ``"en"`` for anything else (also None)."""
    return "sk" if str(value or "").strip().lower() == "sk" else "en"


def plural(lang, n: int, forms) -> str:
    """The form of a noun for ``n`` things.

    ``forms`` is the forms of one language, or a mapping ``{"sk": …, "en": …}``.
    Slovak takes (one, two-to-four, five-and-more); zero and every number from
    five up (21 too) use the last form. English takes (one, other).
    """
    lang = mail_lang(lang)
    if isinstance(forms, Mapping):
        forms = forms[lang]
    if isinstance(forms, str) or not isinstance(forms, Sequence) or not forms:
        raise ValueError("plural forms must be a non-empty sequence of words")
    n = abs(int(n))
    if n == 1:
        return forms[0]
    if lang == "sk" and 2 <= n <= 4:
        return forms[min(1, len(forms) - 1)]
    return forms[-1]


def count_phrase(lang, n: int, forms) -> str:
    """``"3 súbory"`` / ``"1 file"``: the count and its noun form."""
    return f"{int(n)} {plural(lang, n, forms)}"


def reason_lines(lang, skipped, reason_text: Mapping[str, tuple[str, str]]) -> list[str]:
    """The "not saved" lines: one sentence with the total and the reasons in
    plain words (a count per reason only when there are two or more), then,
    when some file was not saved for a reason without its own text, how to
    find out why (unslop U-084).

    ``reason_text`` maps a code to its (Slovak, English) text. The code itself
    is never shown; codes without a text are summed into one "other reason".
    Empty when nothing was skipped.
    """
    lang = mail_lang(lang)
    if not skipped:
        return []
    column = 0 if lang == "sk" else 1
    reasons: list[tuple[str, int]] = []
    other = 0
    for code, n in sorted(skipped.items()):
        texts = reason_text.get(code)
        if texts is None:
            other += n
            continue
        reasons.append((texts[column], n))
    if other:
        reasons.append((OTHER_REASON[lang], other))
    total = sum(skipped.values())
    if len(reasons) == 1:
        detail = reasons[0][0]
    else:
        detail = ", ".join(f"{text}: {n}" for text, n in reasons)
    lines = [f"{NOT_SAVED[lang]}: {total} ({detail})."]
    if other:
        lines.append(ASK_WHY[lang])
    return lines


def format_day(lang, value) -> str:
    """One day as people write it: ``20 January 2027`` (English) or
    ``20. 1. 2027`` (Slovak). ``value`` is an ISO date or instant (only its
    first ten characters are read) or an object with ``year``, ``month`` and
    ``day``. Anything unreadable comes back unchanged as text."""
    lang = mail_lang(lang)
    if hasattr(value, "year") and hasattr(value, "month") and hasattr(value, "day"):
        year, month, day = int(value.year), int(value.month), int(value.day)
    else:
        text = str(value or "")[:10]
        parts = text.split("-")
        if len(parts) != 3 or not all(p.isdigit() for p in parts):
            return str(value or "")
        year, month, day = (int(p) for p in parts)
        if not (1 <= month <= 12 and 1 <= day <= 31):
            return str(value or "")
    if lang == "sk":
        return f"{day}. {month}. {year}"
    return f"{day} {MONTHS_EN[month - 1]} {year}"


def assemble(lang, lines: list[str]) -> str:
    """The body of a one-language mail: the lines, then the brand of ``lang``."""
    return "\n".join(lines) + "\n\n" + BRAND[mail_lang(lang)] + "\n"

"""Small text helpers of the plain-text e-mails (#1262 phase 0). Stdlib only.

One mail is written in ONE language: the language its sender was chosen by
(``mailer.sender_for(lang).lang``). The helpers here keep the builders short:

* :func:`mail_lang` — ``"sk"`` or ``"en"`` (anything else is English);
* :func:`plural` — the noun form for a count: Slovak 1 / 2-4 / 5+ (0 takes the
  5+ form), English 1 / other;
* :func:`count_phrase` — the count followed by that form;
* :func:`reason_lines` — the "skipped" lines of a receipt: the reason in plain
  words and its count, never the internal code;
* :data:`BRAND` — the closing line of a mail in that language.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

BRAND = {"sk": "Zdravomat", "en": "Oncofiles"}
OTHER_REASON = {"sk": "iný dôvod", "en": "other reason"}
SKIPPED = {"sk": "Preskočené", "en": "Skipped"}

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
    """The skipped block: a total, then one line per reason in plain words.

    ``reason_text`` maps a code to its (Slovak, English) text. The code itself
    is never shown; codes without a text are summed into one "other reason"
    line. Empty when nothing was skipped.
    """
    lang = mail_lang(lang)
    if not skipped:
        return []
    column = 0 if lang == "sk" else 1
    lines = [f"{SKIPPED[lang]}: {sum(skipped.values())}"]
    other = 0
    for code, n in sorted(skipped.items()):
        texts = reason_text.get(code)
        if texts is None:
            other += n
            continue
        lines.append(f"  - {texts[column]}: {n}")
    if other:
        lines.append(f"  - {OTHER_REASON[lang]}: {other}")
    return lines


def assemble(lang, lines: list[str]) -> str:
    """The body of a one-language mail: the lines, then the brand of ``lang``."""
    return "\n".join(lines) + "\n\n" + BRAND[mail_lang(lang)] + "\n"

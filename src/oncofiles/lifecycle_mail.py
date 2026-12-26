"""Lifecycle e-mails (#1136 phase 1): welcome, first documents ready, processing
digest, needs your attention, reconnect Google Drive.

Language and brand come from the recipient account's explicit language
(``account_prefs``), else ``patients.preferred_lang``: ``sk`` = Zdravomat
(sender ``mailer.sender_for("sk")``),
(Slovak pages on ``SK_SITE_URL`` while it is set), anything else = Oncofiles in
English. Every mail is multipart: a full plain-text part plus an HTML part in
the landing page's look (navy header with the text logo and the coral dot, one
coral button with navy text, slate body text). Inline CSS and table layout
only, no remote images, no web fonts needed (Outfit / DM Sans first, then
Arial), colours that stay legible when a mail client darkens the page.

**No patient data (#834):** no patient name, no document or file name, no
value, no diagnosis. Counts only, plus the recipient's own sign-in address and
the patient's private document address (welcome). No signed links, no tracking
parameters of ours (``?lang=sk`` is a language switch).

Gates (all must hold, else nothing is read, claimed or sent):

* ``LIFECYCLE_MAILS_ENABLED=true`` (runtime env, default off);
* ``LIFECYCLE_MAILS_SINCE`` (ISO instant): only patients created at or after it,
  so existing users are never mailed retroactively. Unset or unreadable while
  enabled = nothing is sent (fail closed, one warning);
* outgoing mail configured (``mailer.is_configured``); the patient exists
  (not erased) and is active (not archived); a first caregiver address.

Kinds and windows (state in ``lifecycle_mail_log``, so it survives a deploy):

* ``welcome``: once; after a curated Drive root is connected
  (``drive_folder_link.connect_folder``). Never for a welcome@ trial (it got
  the welcome reply; maintainer decision);
* ``first_ready``: once; at the end of a curated sequence that left the inbox
  drained while the patient has filed documents. Never for a trial that already
  got the trial "ready" mail (``trial_funnel``), and that mail is never sent
  after this one;
* ``digest``: a drained sequence end with documents filed since the last
  digest / first-ready mail, never within ``LIFECYCLE_DIGEST_HOURS`` (12) of
  either;
* ``attention``: at most once per 24 h, only when the count of documents
  waiting for review rose above the last observed count;
* ``reauth`` (functional): at most once per 72 h, when the Google grant is dead
  (``invalid_grant``) or the connected folder is not found.

At most one mail per sequence end (first_ready, then attention, then digest).
A send is claimed in the DB before it happens; a refused send releases the
claim and waits ``RETRY_S``. Every entry point is fail-safe: it never raises
into its caller. Logs carry kinds, codes and ``patient_id[:4]`` only.

``python -m oncofiles.lifecycle_mail --preview <dir>`` writes every kind in
both languages as ``.html`` and ``.txt`` with invented sample data.
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import logging
import os
import re
import sys
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from email.utils import parseaddr
from pathlib import Path

from oncofiles import mail_text
from oncofiles.mail_kit import (  # noqa: F401 - #1262: moved, names kept here
    _TABLE,
    CORAL,
    FONT_DISPLAY,
    FONT_MONO,
    FONT_NUM,
    FONT_TEXT,
    MUTED,
    NAVY,
    PAGE,
    RULE,
    SLATE,
    WHITE,
    A,
    Code,
    Step,
    _box,
    _button,
    _counts,
    _esc,
    _h,
    _html_block,
    _html_page,
    _html_step,
    _p,
    _seg_html,
    _seg_text,
    _steps,
    _tag,
    _text_block,
    _ul,
    render_parts,
)

logger = logging.getLogger(__name__)

KINDS = ("welcome", "first_ready", "digest", "attention", "reauth")
LANGS = ("sk", "en")
DEFAULT_LANG = "en"
ENABLED_ENV = "LIFECYCLE_MAILS_ENABLED"
SINCE_ENV = "LIFECYCLE_MAILS_SINCE"
DIGEST_HOURS_ENV = "LIFECYCLE_DIGEST_HOURS"
DEFAULT_DIGEST_HOURS = 12
ATTENTION_WINDOW_S = 24 * 3600
REAUTH_WINDOW_S = 72 * 3600
RETRY_S = 3600  # after a refused send, per patient and kind
MAILS_PER_HOUR = 60  # all lifecycle mails of this process
KICK_DEDUPE_S = 3600  # one reauth attempt per patient and reason per hour (in memory)
REAUTH_REASONS = ("needs_reauth", "folder_not_found")
REVIEW_RESULTS = ("review_needed", "review")  # curated run report results held for a person
TRIAL_DAYS = 30
# Migration 115's date: a patient without a consent row created before it is
# a legacy patient the sign-in backfill may verify (security review).
SIGN_IN_BACKFILL_CUTOFF = "2026-12-05T00:00:00Z"

# The landing's tokens (landing.html :root), as plain hex for mail clients.
BRAND = {"sk": "Zdravomat", "en": "Oncofiles"}
LOGO = {"sk": "zdravomat", "en": "oncofiles"}
# B5 / U-053: the one parenthesis at a Slovak mail's first oncofiles.com address
SK_BRAND_NOTE = mail_text.SK_BRAND_NOTE

_sent_times: list[float] = []  # monotonic instants of sends in the last hour
_kicked: dict[tuple[str, str], float] = {}
_warned: set[str] = set()
_counters: dict[str, int] = {}
_BACKGROUND: set = set()


def reset_state() -> None:
    """Tests only."""
    _sent_times.clear()
    _kicked.clear()
    _warned.clear()
    _counters.clear()


def counters() -> dict[str, int]:
    """In-memory outcome counters (codes only)."""
    return dict(_counters)


def _count(code: str) -> None:
    _counters[code] = _counters.get(code, 0) + 1


def _warn_once(code: str, message: str) -> None:
    if code not in _warned:
        _warned.add(code)
        logger.warning(message)


# ── configuration ────────────────────────────────────────────────────────────


def enabled() -> bool:
    """``LIFECYCLE_MAILS_ENABLED=true``; anything else is off."""
    return (os.environ.get(ENABLED_ENV) or "").strip().lower() == "true"


def _parse_instant(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    text = str(value).strip().replace(" ", "T")
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def since() -> datetime | None:
    """``LIFECYCLE_MAILS_SINCE`` as an aware instant, None when unset or unreadable."""
    return _parse_instant(os.environ.get(SINCE_ENV))


def digest_hours() -> int:
    raw = (os.environ.get(DIGEST_HOURS_ENV) or "").strip()
    if not raw:
        return DEFAULT_DIGEST_HOURS
    try:
        value = int(raw)
    except ValueError:
        _warn_once("digest_hours", f"lifecycle mail: ignoring non-integer {DIGEST_HOURS_ENV}")
        return DEFAULT_DIGEST_HOURS
    return value if value >= 1 else DEFAULT_DIGEST_HOURS


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── language ─────────────────────────────────────────────────────────────────


def normalise_lang(value) -> str | None:
    """``sk`` / ``en`` for a valid value (case and spaces ignored), else None."""
    if not isinstance(value, str):
        return None
    v = value.strip().lower()
    return v if v in LANGS else None


def creation_lang(body: dict, *, host: str = "") -> tuple[str, str | None]:
    """(language, error) for a new patient (POST /api/patients).

    The wizard's explicit ``preferred_lang`` wins, then the dashboard UI
    language ``lang``, then the request host (a Slovak site host = ``sk``),
    else ``en``. A given value that is not ``sk`` / ``en`` is an error (400).
    """
    for key in ("preferred_lang", "lang"):
        raw = body.get(key)
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            continue
        lang = normalise_lang(raw)
        if lang is None:
            return DEFAULT_LANG, f"{key} must be 'sk' or 'en'"
        return lang, None
    try:
        from oncofiles import site_lang

        if host and site_lang.site_for_host(host) == site_lang.SK:
            return "sk", None
    except Exception:  # noqa: BLE001 - a host check never blocks a creation
        pass
    return DEFAULT_LANG, None


def patient_lang(patient) -> str:
    return normalise_lang(getattr(patient, "preferred_lang", None)) or DEFAULT_LANG


async def _recipient_lang(db, to: str, patient) -> str:
    """The recipient account's explicit language, else the patient's
    ``preferred_lang`` (``account_prefs.mail_lang``)."""
    from oncofiles import account_prefs

    return await account_prefs.mail_lang(db, to, patient=patient, default=patient_lang(patient))


# ── links ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Links:
    dashboard: str
    # the step-by-step connector guide (the /ask page, #connect)
    setup: str
    demo: str
    privacy: str
    terms: str
    mcp: str
    # the dashboard filtered to the documents that need attention (U-072)
    attention: str = ""
    # the dashboard's e-mail switches (U-083)
    mail_pref: str = ""


# Mail step anchors → the subpage that holds the section (U-100: the home
# page keeps only teasers since the landing-v2 split).
_SECTION_PAGES = {
    "folder": "how_it_works",
    "provenance": "how_it_works",
    "ask": "ask",
    "connect": "ask",
}


def section_url(lang: str, anchor: str) -> str:
    """A section of the website in the mail's language: the subpage that holds
    it (``site_lang.mail_page_url``: the Slovak site while ``SK_SITE_URL`` is
    set, else the Slovak route on oncofiles.com); English on ``EN_SITE_URL``."""
    from oncofiles import site_lang

    return site_lang.mail_page_url(lang, _SECTION_PAGES.get(anchor, "landing"), anchor)


def links(lang: str) -> Links:
    """Plain links of one language (``site_lang.mail_dashboard_url`` /
    ``mail_page_url``, the one helper of every mail, U-012). Slovak: the
    Slovak site while ``SK_SITE_URL`` is set (its ``/dashboard`` forwards to
    the dashboard on the English host, where Google sign-in is registered),
    else the Slovak pages on oncofiles.com with ``?lang=sk``. The connector
    address is the one of the mail's brand (U-046)."""
    from oncofiles import site_lang

    lang = "sk" if lang == "sk" else "en"
    sk_site = site_lang.sk_base() if lang == "sk" else ""
    return Links(
        dashboard=site_lang.mail_dashboard_url(lang),
        setup=section_url(lang, "connect"),
        demo=site_lang.mail_page_url(lang, "demo"),
        privacy=site_lang.mail_page_url(lang, "privacy"),
        terms=site_lang.mail_page_url(lang, "terms"),
        mcp=(sk_site or site_lang.en_base()) + "/mcp",
        attention=site_lang.mail_dashboard_url(lang, "filter=attention"),
        mail_pref=site_lang.mail_dashboard_url(lang, "mail-pref"),
    )


# ── content model ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class MailContext:
    """Everything a mail may show: the recipient's own addresses and counts.
    Never a name, a file name or a value (#834)."""

    recipient: str = ""
    document_address: str | None = None
    chat: bool = False
    trial: bool = False
    filed: int = 0
    review: int = 0
    values: int = 0
    reason: str = "needs_reauth"
    # #1172: the patient's next undone onboarding step (``onboarding.STEPS``
    # code) or None. Since the unslop pass (U-010) the welcome lists the steps
    # in order itself and shows no separate "next step" line
    next_step: str | None = None
    # False for a welcome sent right after the patient was created, before any
    # Drive folder is linked: the mail then asks to connect one first (the
    # inbox, the upload and documents by e-mail all file into that folder)
    drive_connected: bool = True


@dataclass(frozen=True)
class Mail:
    kind: str
    lang: str
    subject: str
    text: str
    html: str


# Example questions of the dashboard chat (generic, no value of anyone). The
# welcome quotes the first one; the reader is often family, never "my" (U-144).
CHAT_EXAMPLES = {
    "sk": (
        "Aká je posledná hodnota hemoglobínu?",
        "Ako sa menili trombocyty v čase?",
        "Čo bolo v poslednej správe?",
    ),
    "en": (
        "What is the latest haemoglobin value?",
        "How have the platelets changed over time?",
        "What did the last report say?",
    ),
}
# the example of the "first documents ready" mail
READY_EXAMPLE = {
    "sk": "Aké boli posledné výsledky z odberu krvi?",
    "en": "What were the latest blood results?",
}


def _guide(lang: str, c: MailContext, ln: Links):
    """Two pictures of the invented demo patient under the action block of the
    welcome (#834: no real data; unslop U-010: at most two): every value with
    its source, then where to ask. When the dashboard chat is open to this
    recipient (``c.chat`` = ``chat_dashboard.available_to``) the second picture
    is the chat; otherwise a conversation in Claude, and the chat is never
    mentioned."""
    from oncofiles import mail_assets

    def img(step: str) -> str:
        return mail_assets.url(step, lang)

    if lang == "sk":
        values = Step(
            1,
            "Hodnoty so zdrojom",
            "Pri každej hodnote vidíte dátum odberu, dokument, stranu a riadok, aj či je overená.",
            img("step-values"),
            "Laboratórne hodnoty vymyslenej pacientky so stranou, riadkom a stavom overenia",
            "Odkiaľ je každá hodnota",
            section_url(lang, "provenance"),
        )
        if c.chat:
            ask = Step(
                2,
                "Pýtajte sa v chate v Zdravomate",
                "Chat odpovedá len z vašich dokumentov a pri každom údaji ukáže dokument a "
                "stranu. Iný účet nepotrebujete.",
                img("step-chat"),
                "Chat v Zdravomate: otázka na hemoglobín, odpoveď so zdrojmi a upozornením "
                "(vymyslená pacientka)",
                "Otvoriť chat",
                ln.dashboard,
            )
        else:
            ask = Step(
                2,
                "Pýtajte sa v Claude",
                "Keď k Claude pripojíte Zdravomat, odpoveď uvádza dokument a stranu, z ktorej je.",
                img("step-ask"),
                "Rozhovor v Claude, odpovede s odkazom na stranu a riadok (vymyslené údaje)",
                "Ukážky rozhovorov",
                section_url(lang, "ask"),
            )
        return _steps(values, ask)
    values = Step(
        1,
        "Every value with its source",
        "Each value shows its sample date, the document, the page and the line, and "
        "whether it is verified.",
        img("step-values"),
        "Lab values of an invented patient with page, line and verification state",
        "Where each value comes from",
        section_url(lang, "provenance"),
    )
    if c.chat:
        ask = Step(
            2,
            "Ask in the chat in the dashboard",
            "The chat answers only from your documents and names the document and page for "
            "every value. You need no other account.",
            img("step-chat"),
            "The Oncofiles dashboard chat: a question about haemoglobin, the answer with its "
            "sources and the disclaimer (invented patient)",
            "Open the chat",
            ln.dashboard,
        )
    else:
        ask = Step(
            2,
            "Ask in Claude",
            "Once Oncofiles is connected to Claude, every answer names the document and page "
            "it comes from.",
            img("step-ask"),
            "A conversation in Claude with answers that cite page and line (invented data)",
            "Example conversations",
            section_url(lang, "ask"),
        )
    return _steps(values, ask)


# ── copy (SK: Zdravomat landing tone, formal "vy"; EN: Oncofiles landing tone) ──
# Approved by the maintainer as the unslop copy table (issue #1645): every mail
# starts with its action, links to the page in the reader's language and says
# only what happens. Slovak mails name the dashboard by the brand (U-040).


def _documents_sk(c: MailContext) -> list:
    """How the first documents get in (welcome, Slovak). Without a Drive
    folder a non-trial patient's mail and uploads have nowhere to go, so the
    folder comes first (live-only rule)."""
    note = " " + SK_BRAND_NOTE
    mail = (
        ["z adresy ", Code(c.recipient), " na ", Code(c.document_address, mailto=True), note]
        if c.document_address
        else []
    )
    if c.trial:
        blocks = []
        if mail:
            blocks.append(
                _p(
                    "Ďalšie dokumenty pošlite ako prílohu ",
                    *mail,
                    ". Adresu dajte do poľa Komu alebo Kópia, nie do Skrytej kópie.",
                )
            )
        blocks.append(
            _p(
                "Keď si v Zdravomate pripojíte vlastný Google Drive, môžete súbory vkladať aj do "
                "jeho priečinka 00-inbox alebo ich nahrať priamo v Zdravomate. Dovtedy sú vaše "
                f"dokumenty šifrované na našom serveri. Po {TRIAL_DAYS} dňoch sa účet zmení len "
                "na čítanie, nič sa nezmaže."
            )
        )
        return blocks
    if not c.drive_connected:
        first = _p(
            "Pridajte prvé dokumenty: najprv si v Zdravomate pripojte priečinok na Google Drive. "
            "Zdravomat vám môže vytvoriť nový, alebo vyberte priečinok bez podpriečinkov."
        )
        if mail:
            return [
                first,
                _p(
                    "Potom dokumenty pošlite ako prílohu ",
                    *mail,
                    " a adresu dajte do poľa Komu alebo Kópia, nie do Skrytej kópie. Súbory "
                    "môžete aj vložiť do jeho priečinka 00-inbox alebo ich nahrať priamo v "
                    "Zdravomate.",
                ),
            ]
        return [
            first,
            _p(
                "Potom súbory vložte do jeho priečinka 00-inbox alebo ich nahrajte priamo v "
                "Zdravomate."
            ),
        ]
    if mail:
        return [
            _p(
                "Pridajte prvé dokumenty: pošlite ich ako prílohu ",
                *mail,
                ". Adresu dajte do poľa Komu alebo Kópia, nie do Skrytej kópie.",
            ),
            _p(
                "Alebo súbory vložte do priečinka 00-inbox vo vašom priečinku na Google Drive, "
                "prípadne ich nahrajte priamo v Zdravomate."
            ),
        ]
    return [
        _p(
            "Pridajte prvé dokumenty: súbory vložte do priečinka 00-inbox vo vašom priečinku na "
            "Google Drive alebo ich nahrajte priamo v Zdravomate."
        )
    ]


def _documents_en(c: MailContext) -> list:
    """How the first documents get in (welcome, English); see ``_documents_sk``."""
    mail = (
        ["from ", Code(c.recipient), " to ", Code(c.document_address, mailto=True)]
        if c.document_address
        else []
    )
    if c.trial:
        blocks = []
        if mail:
            blocks.append(
                _p(
                    "Send further documents as attachments ",
                    *mail,
                    ". Put this address in To or Cc, not in Bcc.",
                )
            )
        blocks.append(
            _p(
                "Once you connect your own Google Drive in the dashboard, you can also put files "
                "into its 00-inbox folder or upload them in the dashboard. Until then we keep "
                f"your documents encrypted on our server. After {TRIAL_DAYS} days the account "
                "becomes read-only; nothing is deleted."
            )
        )
        return blocks
    if not c.drive_connected:
        first = _p(
            "Add your first documents: first connect a Google Drive folder in the dashboard. "
            "Oncofiles can create a new one for you, or you pick a folder without subfolders."
        )
        if mail:
            return [
                first,
                _p(
                    "Then send documents as attachments ",
                    *mail,
                    " and put this address in To or Cc, not in Bcc. You can also put files into "
                    "its 00-inbox folder or upload them in the dashboard.",
                ),
            ]
        return [
            first,
            _p("Then put files into its 00-inbox folder, or upload them in the dashboard."),
        ]
    if mail:
        return [
            _p(
                "Add your first documents: send them as attachments ",
                *mail,
                ". Put this address in To or Cc, not in Bcc.",
            ),
            _p(
                "Or put files into the 00-inbox folder of your Google Drive folder, or upload "
                "them in the dashboard."
            ),
        ]
    return [
        _p(
            "Add your first documents: put files into the 00-inbox folder of your Google Drive "
            "folder, or upload them in the dashboard."
        )
    ]


def _welcome(lang: str, c: MailContext, ln: Links) -> tuple[str, str, list]:
    if lang == "sk":
        ready = (
            "Prijali sme vaše prvé dokumenty a váš účet v Zdravomate je pripravený."
            if c.trial
            else "Váš účet v Zdravomate je pripravený."
        )
        blocks = [
            _p(
                ready,
                " Prihláste sa cez Google účtom ",
                Code(c.recipient),
                ". Heslo nepotrebujete.",
            ),
            _button("Prihlásiť sa cez Google", ln.dashboard),
            *_documents_sk(c),
            _p(
                "Jedna strana sa číta niekoľko minút. Keď budú prvé dokumenty pripravené, "
                "napíšeme vám."
            ),
        ]
        if c.chat:
            blocks += [
                _p(
                    f"Potom sa pýtajte v chate, napríklad: „{CHAT_EXAMPLES['sk'][0]}“ Pri každej "
                    "odpovedi vidíte dokument a stranu."
                ),
                _p(
                    "Používate Claude? Pridajte k nemu Zdravomat ako konektor: ",
                    A("návod krok za krokom", ln.setup),
                    ".",
                ),
            ]
        else:
            blocks.append(
                _p(
                    "Potom sa pýtajte v Claude: pridajte k nemu Zdravomat ako konektor (",
                    A("návod krok za krokom", ln.setup),
                    "). Pri každej odpovedi vidíte dokument a stranu.",
                )
            )
        blocks += [
            _h("Ako to vyzerá"),
            _guide(lang, c, ln),
            _p(
                "Zdravomat číta vaše správy na našom vlastnom serveri v EÚ (na Slovensku). "
                "Nenahrádza lekára."
            ),
            _p(
                "Všetky údaje si stiahnete ako ZIP a o vymazanie môžete kedykoľvek požiadať "
                "odpoveďou na tento e-mail."
            ),
        ]
        return (
            "Váš účet v Zdravomate je pripravený",
            "Prihláste sa cez Google a pošlite prvé dokumenty.",
            blocks,
        )
    ready = (
        "We have received your first documents, and your Oncofiles account is ready."
        if c.trial
        else "Your Oncofiles account is ready."
    )
    blocks = [
        _p(ready, " Sign in with Google with ", Code(c.recipient), ". There is no password."),
        _button("Sign in with Google", ln.dashboard),
        *_documents_en(c),
        _p(
            "Reading takes a few minutes per page. We will e-mail you when the first documents "
            "are ready."
        ),
    ]
    if c.chat:
        blocks += [
            _p(
                f'Then ask in the chat, for example: "{CHAT_EXAMPLES["en"][0]}" Every answer '
                "names the document and the page."
            ),
            _p(
                "Already using Claude? Add Oncofiles as a connector: ",
                A("step by step", ln.setup),
                ".",
            ),
        ]
    else:
        blocks.append(
            _p(
                "Then ask in Claude: add Oncofiles as a connector (",
                A("step by step", ln.setup),
                "). Every answer names the document and the page.",
            )
        )
    blocks += [
        _h("What it looks like"),
        _guide(lang, c, ln),
        _p(
            "Oncofiles reads your reports on our own server in the EU (Slovakia). It does not "
            "replace your doctor."
        ),
        _p(
            "You can download all your data as a ZIP and ask for deletion at any time by "
            "replying to this e-mail."
        ),
    ]
    return (
        "Your Oncofiles account is ready",
        "Sign in with Google, then send your first documents.",
        blocks,
    )


# Whole phrase forms, so the verb agrees with the count (U-063): Slovak one /
# two to four / five and more (zero too), English one / other.
_READY = {
    "sk": ("dokument je pripravený", "dokumenty sú pripravené", "dokumentov je pripravených"),
    "en": ("document is ready", "documents are ready"),
}
_NEW_READY = {
    "sk": (
        "nový dokument je pripravený",
        "nové dokumenty sú pripravené",
        "nových dokumentov je pripravených",
    ),
    "en": ("new document is ready", "new documents are ready"),
}
_NEED_ATTENTION = {
    "sk": (
        "dokument vyžaduje vašu pozornosť",
        "dokumenty vyžadujú vašu pozornosť",
        "dokumentov vyžaduje vašu pozornosť",
    ),
    "en": ("document needs your attention", "documents need your attention"),
}
_NEW_VALUES = {
    "sk": ("nová hodnota so správou a stranou", "nové hodnoty, každá so správou a stranou",
           "nových hodnôt, každá so správou a stranou"),
    "en": ("new value, with its report and page", "new values, each with its report and page"),
}  # fmt: skip


def _phrase(lang: str, n: int, forms) -> str:
    """``"7 documents are ready"``: the count and its whole phrase form."""
    return mail_text.count_phrase(lang, n, forms)


def _first_ready(lang: str, c: MailContext, ln: Links) -> tuple[str, str, list]:
    if lang == "sk":
        blocks = [
            _p("Dobrý deň,"),
            _p("prečítali sme vaše prvé dokumenty."),
            _counts(("Pripravené dokumenty", c.filed), ("Vyžadujú pozornosť", c.review)),
            _button("Pozrieť dokumenty", ln.dashboard),
            _p(
                f"Skúste sa spýtať, napríklad: „{READY_EXAMPLE['sk']}“ Pri každej odpovedi "
                "uvidíte správu a stranu, z ktorej je."
            ),
            _p("Pýtať sa môžete v chate v Zdravomate alebo v Claude.")
            if c.chat
            else _p(
                "Pýtať sa môžete v Claude, keď si Zdravomat pripojíte ako konektor: ",
                A("ako ho pripojiť", ln.setup),
                ".",
            ),
        ]
        if c.review:
            blocks.append(
                _p("Dokumenty na kontrolu nájdete v Zdravomate pod „Vyžadujú pozornosť“.")
            )
        return (
            _phrase(lang, c.filed, _READY),
            "Pýtajte sa na ne v chate, pri každej odpovedi vidíte dokument a stranu."
            if c.chat
            else "Pri každej hodnote vidíte správu a stranu, z ktorej je.",
            blocks,
        )
    blocks = [
        _p("Hello,"),
        _p("We have read your first documents."),
        _counts(("Documents ready", c.filed), ("Need attention", c.review)),
        _button("See the documents", ln.dashboard),
        _p(
            f'Try asking, for example: "{READY_EXAMPLE["en"]}" Every answer shows the report '
            "and the page it comes from."
        ),
        _p("Ask in the chat in the dashboard or in Claude.")
        if c.chat
        else _p(
            "Ask in Claude once Oncofiles is connected as a connector: ",
            A("how to connect it", ln.setup),
            ".",
        ),
    ]
    if c.review:
        blocks.append(_p('Documents to check are under "Need attention" in the dashboard.'))
    return (
        _phrase(lang, c.filed, _READY),
        "Ask about them in the chat; every answer names the document and the page."
        if c.chat
        else "Every value shows the report and the page it comes from.",
        blocks,
    )


def _digest(lang: str, c: MailContext, ln: Links) -> tuple[str, str, list]:
    if lang == "sk":
        return (
            _phrase(lang, c.filed, _NEW_READY),
            _phrase(lang, c.values, _NEW_VALUES) + "."
            if c.values
            else "Pozrite si ich v Zdravomate.",
            [
                _p("Dobrý deň,"),
                _p("od posledného e-mailu sme prečítali a zaradili nové dokumenty."),
                _counts(
                    ("Nové prečítané a zaradené dokumenty", c.filed),
                    ("Nové prečítané hodnoty", c.values),
                    ("Vyžadujú pozornosť", c.review),
                ),
                _button("Pozrieť nové dokumenty", ln.dashboard),
            ],
        )
    return (
        _phrase(lang, c.filed, _NEW_READY),
        _phrase(lang, c.values, _NEW_VALUES) + "." if c.values else "See them in the dashboard.",
        [
            _p("Hello,"),
            _p("Since our last e-mail we have read and filed new documents."),
            _counts(
                ("New documents read and filed", c.filed),
                ("New values read", c.values),
                ("Need attention", c.review),
            ),
            _button("See the new documents", ln.dashboard),
        ],
    )


def _attention(lang: str, c: MailContext, ln: Links) -> tuple[str, str, list]:
    if lang == "sk":
        return (
            _phrase(lang, c.review, _NEED_ATTENTION),
            "Pri niektorých dokumentoch sme si neboli istí detailom, napríklad dátumom.",
            [
                _p("Dobrý deň,"),
                _p(
                    _phrase(lang, c.review, _NEED_ATTENTION)
                    + ": niečím sme si neboli istí, napríklad dátumom alebo druhom dokumentu."
                ),
                _p(
                    "V Zdravomate otvorte každý z nich pod „Vyžadujú pozornosť“. Ak sme ho "
                    "prečítali správne, kliknite na „Potvrdiť tak, ako je“. Ak tlačidlo nevidíte, "
                    "Zdravomat vám napíše, čo treba opraviť vo vašom priečinku na Google Drive."
                ),
                _button("Skontrolovať dokumenty", ln.attention),
            ],
        )
    return (
        _phrase(lang, c.review, _NEED_ATTENTION),
        "For some documents we were not sure about a detail, for example the date.",
        [
            _p("Hello,"),
            _p(
                _phrase(lang, c.review, _NEED_ATTENTION)
                + ": we were not sure about something, for example the date or the kind of "
                "document."
            ),
            _p(
                'In the dashboard, open each one under "Need attention". If we read it right, '
                'click "Confirm as is". If the button is not there, the dashboard says what to '
                "fix in your Google Drive folder."
            ),
            _button("Check the documents", ln.attention),
        ],
    )


def _reauth(lang: str, c: MailContext, ln: Links) -> tuple[str, str, list]:
    folder = c.reason == "folder_not_found"
    if lang == "sk":
        return (
            "Znova pripojte Google Drive: nové dokumenty čakajú",
            "Nové dokumenty nespracúvame, kým znova nepripojíte Google Drive.",
            [
                _p("Dobrý deň,"),
                _p(
                    "Zdravomat sa momentálne nedostane k vášmu priečinku na Google Drive, preto "
                    "nové dokumenty nespracúvame."
                ),
                _p(
                    "Pripojený priečinok sme nenašli: možno bol presunutý, vymazaný alebo už nie "
                    "je zdieľaný s vaším účtom."
                    if folder
                    else "Google už neprijíma náš prístup, napríklad po zmene hesla alebo keď bol "
                    "prístup odobratý vo vašom účte Google."
                ),
                _p(
                    "Prihláste sa cez Google účtom ",
                    Code(c.recipient),
                    " a znova pripojte Google Drive.",
                ),
                _button("Znova pripojiť Google Drive", ln.dashboard),
                _p("Vaše dokumenty na Google Drive sa nemenia a nič sa nemaže."),
            ],
        )
    return (
        "Reconnect Google Drive: new documents are on hold",
        "New documents are not processed until you reconnect Google Drive.",
        [
            _p("Hello,"),
            _p(
                "Oncofiles cannot reach your Google Drive folder at the moment, so new documents "
                "are not being processed."
            ),
            _p(
                "The connected folder was not found: it may have been moved or deleted, or it is "
                "no longer shared with your account."
                if folder
                else "Google no longer accepts our access, for example after a password change or "
                "when the access was removed in your Google account."
            ),
            _p(
                "Sign in with Google with your account ",
                Code(c.recipient),
                " and connect Google Drive again.",
            ),
            _button("Reconnect Google Drive", ln.dashboard),
            _p("Your documents in Google Drive are not changed, and nothing is deleted."),
        ],
    )


# ── "what's next" nudges (maintainer request 2026-12-15) ───────────────────
# One short mail per missing onboarding step, each at most once per patient;
# when to send which is ``lifecycle_nudges.choose`` (no mail while the step is
# done). The examples are generic questions, never this patient's data, and
# never assume the reader is the patient (U-144).

_ASK_EXAMPLES = {
    "sk": (
        "Aké boli výsledky z poslednej kontroly a z ktorej správy sú?",
        "Ktoré hodnoty boli mimo rozsahu?",
        "Kedy je ďalšia plánovaná návšteva?",
    ),
    "en": (
        "What were the results of the last check-up, and from which report?",
        "Which values were out of range?",
        "When is the next planned visit?",
    ),
}


def _nudge_drive(lang: str, c: MailContext, ln: Links) -> tuple[str, str, list]:
    if lang == "sk":
        return (
            "Ešte chýba priečinok na Google Drive",
            "Dokumenty ukladáme len do vášho priečinka na Google Drive.",
            [
                _p("Dobrý deň,"),
                _p(
                    "váš účet v Zdravomate je pripravený, ale ešte nemá priečinok na Google "
                    "Drive. Dokumenty ukladáme len doň, nikam inam, takže bez neho ich nemáme kam "
                    "dať."
                ),
                _p(
                    "Pripojenie trvá minútu: prihláste sa cez Google účtom ",
                    Code(c.recipient),
                    ", kliknite hore na Drive a nechajte si vytvoriť nový priečinok alebo "
                    "vyberte priečinok bez podpriečinkov.",
                ),
                _button("Pripojiť Google Drive", ln.dashboard),
                _p(
                    "Ak teraz nechcete, tento e-mail pokojne ignorujte. Ďalšiu pripomienku "
                    "k tomu už nepošleme."
                ),
            ],
        )
    return (
        "Your Google Drive folder is still missing",
        "Documents are stored only in your own Google Drive folder.",
        [
            _p("Hello,"),
            _p(
                "Your Oncofiles account is ready, but it has no Google Drive folder yet. "
                "Documents are stored only there, nowhere else, so without it there is nowhere "
                "to put them."
            ),
            _p(
                "Connecting takes a minute: sign in with Google with your account ",
                Code(c.recipient),
                ", click Drive at the top and let Oncofiles create a new folder, or pick a "
                "folder without subfolders.",
            ),
            _button("Connect Google Drive", ln.dashboard),
            _p("If not now, just ignore this e-mail. We will not remind you about it again."),
        ],
    )


def _nudge_documents(lang: str, c: MailContext, ln: Links) -> tuple[str, str, list]:
    if lang == "sk":
        ways: list = [
            ["Vložte súbory do priečinka 00-inbox vo vašom priečinku na Google Drive."],
            ["Nahrajte ich v Zdravomate tlačidlom Pridať dokumenty."],
        ]
        if c.document_address:
            ways.append(
                [
                    "Pošlite ich e-mailom ako prílohu na adresu ",
                    Code(c.document_address, mailto=True),
                    " " + SK_BRAND_NOTE + ".",
                ]
            )
        return (
            "Priečinok čaká na prvé dokumenty",
            "Stačí fotka alebo sken správy.",
            [
                _p("Dobrý deň,"),
                _p(
                    "priečinok na Google Drive je pripojený, ale zatiaľ v ňom nemáme žiadny "
                    "dokument. Prvé dokumenty môžete dať do Zdravomatu takto:"
                ),
                _ul(*ways),
                _p(
                    "Zdravomat ich prečíta, pomenuje a zaradí; jedna strana trvá niekoľko minút. "
                    "Keď budú dokumenty pripravené, napíšeme vám."
                ),
                _button("Pridať dokumenty", ln.dashboard),
            ],
        )
    ways = [
        ["Put files into the 00-inbox folder in your Google Drive folder."],
        ["Upload them in the dashboard with Add documents."],
    ]
    if c.document_address:
        ways.append(
            ["Send them by e-mail as attachments to ", Code(c.document_address, mailto=True), "."]
        )
    return (
        "Your folder is waiting for the first documents",
        "A photo or a scan of a report is enough.",
        [
            _p("Hello,"),
            _p(
                "Your Google Drive folder is connected, but it has no documents yet. You can "
                "add the first ones like this:"
            ),
            _ul(*ways),
            _p(
                "Oncofiles reads, names and files them; a page takes a few minutes. We will "
                "write to you when the documents are ready."
            ),
            _button("Add documents", ln.dashboard),
        ],
    )


def _nudge_ask(lang: str, c: MailContext, ln: Links) -> tuple[str, str, list]:
    examples = [[q] for q in _ASK_EXAMPLES["sk" if lang == "sk" else "en"]]
    if lang == "sk":
        where: list = []
        if c.chat:
            where.append(
                _p(
                    "Pýtajte sa priamo v Zdravomate v časti Chat. Odpovede sú len "
                    "z vašich dokumentov a pri každej vidíte zdroj."
                )
            )
        where.append(
            _p(
                "Alebo pripojte Zdravomat ku Claude ako konektor s adresou ",
                Code(ln.mcp),
                ". ",
                A("Návod krok za krokom", ln.setup),
                ".",
            )
        )
        return (
            "Vaše dokumenty sú pripravené, spýtajte sa na ne",
            "Pýtajte sa vlastnými slovami, odpoveď ukáže aj zdroj.",
            [
                _p("Dobrý deň,"),
                _p(
                    "vaše dokumenty sú spracované. Teraz sa na ne môžete pýtať vlastnými "
                    "slovami, napríklad:"
                ),
                _ul(*examples),
                *where,
                _button("Otvoriť Zdravomat", ln.dashboard),
                _p("Zdravomat nenahrádza lekára. Pomôže vám pripraviť sa na rozhovor s ním."),
            ],
        )
    where = []
    if c.chat:
        where.append(
            _p(
                "Ask right in the dashboard, in the Chat section. Answers come only from "
                "your documents, each with its source."
            )
        )
    where.append(
        _p(
            "Or connect Oncofiles to Claude as a connector with the address ",
            Code(ln.mcp),
            ". ",
            A("Step-by-step guide", ln.setup),
            ".",
        )
    )
    return (
        "Your documents are ready, ask about them",
        "Ask in your own words; every answer shows its source.",
        [
            _p("Hello,"),
            _p(
                "Your documents have been processed. You can now ask about them in your own "
                "words, for example:"
            ),
            _ul(*examples),
            *where,
            _button("Open Oncofiles", ln.dashboard),
            _p("Oncofiles does not replace a doctor. It helps you prepare for the conversation."),
        ],
    )


# ── the opt-in tips series (#1136 phase 2, copy approved 2026-12-20) ────────
# Five tips, at most one a week, only for an account that opted in (when and
# which: ``lifecycle_nudges.choose_tip``). Facts about the product only.
# Unslop pass (issue #1645): no brand prefix in the subject, the Slovak text
# names the dashboard by the brand, the folder is 00-inbox, no slogans.
TIP_KINDS = ("tip_chat", "tip_brief", "tip_email", "tip_verified", "tip_data")

_TIPS = {
    "tip_chat": {
        "sk": ("Tip: pýtajte sa priamo v Zdravomate",
               "Chat odpovedá len z vašich dokumentov, so zdrojom.",
               ["V Zdravomate je chat, ktorý odpovedá len z vašich dokumentov. Pri každej "
                "odpovedi sú zdroje, kliknutím otvoríte stranu, z ktorej je.",
                "Skúste: „Aká je posledná hodnota hemoglobínu?“"]),
        "en": ("Tip: ask right in Oncofiles",
               "The chat answers only from your documents, with sources.",
               ["The dashboard has a chat that answers only from your documents. Every "
                "answer lists its sources; a click opens the page it came from.",
                "Try: \"What is the latest haemoglobin value?\""]),
    },
    "tip_brief": {
        "sk": ("Tip: pred návštevou lekára na jednej strane",
               "Čo je nové od poslednej návštevy, na jednu stranu.",
               ["Karta „Pred návštevou lekára“ ukáže, čo je nové od poslednej návštevy, "
                "hodnoty vedľa predchádzajúcich a vaše otázky. Vytlačíte ju na jednu stranu."]),
        "en": ("Tip: before a doctor's visit, on one page",
               "What is new since the last visit, on one page.",
               ["The \"Before a doctor's visit\" card shows what is new since the last visit, "
                "values next to the previous ones, and your questions. It prints on one page."]),
    },
    "tip_email": {
        "sk": ("Tip: správy aj e-mailom",
               "Prepošlite výsledok zo svojej adresy.",
               ["Prepošlite výsledok zo svojej adresy na súkromnú adresu pacienta (nájdete ju "
                "v Zdravomate); dajte ju do poľa Komu alebo Kópia. Príloha príde do priečinka "
                "00-inbox a prečíta sa ako každý iný súbor."]),
        "en": ("Tip: documents by e-mail",
               "Forward a result from your own address.",
               ["Forward a result from your own address to the patient's private address "
                "(in the dashboard), in To or Cc. The attachment arrives in the 00-inbox folder "
                "and is read like any other file."]),
    },
    "tip_verified": {
        "sk": ("Tip: čo znamená „neoverené“",
               "Neoverenú hodnotu porovnáte so zdrojom.",
               ["Hodnota je overená strojom, keď sa jej číslo a jednotka našli vytlačené "
                "na jej riadku, dátum odberu na tej istej strane a prešla automatickými "
                "kontrolami. Neoverenú si porovnáte so zdrojom a potvrdíte "
                "alebo opravíte. Do štatistík a trendov sa nepočíta."]),
        "en": ("Tip: what \"unverified\" means",
               "Compare an unverified value with its source.",
               ["A value is machine-verified when its number and unit were found printed on "
                "its line, its sample date on the same page, and it passed the automatic "
                "checks. You can compare an unverified one with its source and "
                "confirm or correct it. It is left out of statistics and trends."]),
    },
    "tip_data": {
        "sk": ("Tip: všetky údaje si stiahnete ako jeden ZIP",
               "Originály zostávajú vo vašom Google Drive.",
               ["Originály a prepisy sú vo vašom Google Drive. Všetko ostatné si kedykoľvek "
                "stiahnete zo Zdravomatu ako jeden ZIP súbor."]),
        "en": ("Tip: download all your data as one ZIP",
               "The originals stay in your Google Drive.",
               ["Originals and transcripts are in your Google Drive. Everything else can be "
                "downloaded from the dashboard as one ZIP file at any time."]),
    },
}  # fmt: skip


def _tip_builder(kind: str):
    def build(lang: str, c: MailContext, ln: Links) -> tuple[str, str, list]:
        subject, preheader, paragraphs = _TIPS[kind]["sk" if lang == "sk" else "en"]
        greeting = "Dobrý deň," if lang == "sk" else "Hello,"
        button = "Otvoriť Zdravomat" if lang == "sk" else "Open Oncofiles"
        stop = (
            "Tipy si vypnete v Zdravomate (odkaz nižšie)."
            if lang == "sk"
            else "You can turn tips off in the dashboard (link below)."
        )
        return (
            subject,
            preheader,
            [_p(greeting), *(_p(t) for t in paragraphs), _button(button, ln.dashboard), _p(stop)],
        )

    return build


NUDGE_KINDS = ("nudge_drive", "nudge_documents", "nudge_ask")


_BUILDERS = {
    "nudge_drive": _nudge_drive,
    "nudge_documents": _nudge_documents,
    "nudge_ask": _nudge_ask,
    "welcome": _welcome,
    "first_ready": _first_ready,
    "digest": _digest,
    "attention": _attention,
    "reauth": _reauth,
    **{kind: _tip_builder(kind) for kind in TIP_KINDS},
}


def _footer(lang: str, kind: str, ln: Links) -> list:
    """Where it runs, the legal pages, then the e-mail switches with the reply
    as a fallback (U-083; #834: a reply always works, also without signing
    in). The reauth mail is functional and always sent."""
    if lang == "sk":
        if kind == "reauth":
            ask = [
                _p(
                    "Máte otázku? Odpovedzte na tento e-mail. Tento e-mail posielame vždy, lebo "
                    "sa týka prístupu k vášmu účtu."
                )
            ]
        else:
            ask = [
                _p("Vyberte si, ktoré e-maily chcete dostávať: ", A(ln.mail_pref, ln.mail_pref)),
                _p("Máte otázku alebo už nechcete e-maily? Odpovedzte na tento e-mail."),
            ]
        return [
            _p("Zdravomat beží na našom vlastnom serveri v EÚ (na Slovensku)."),
            _p(A("Ochrana súkromia", ln.privacy), ", ", A("Podmienky", ln.terms)),
            *ask,
        ]
    if kind == "reauth":
        ask = [
            _p(
                "Questions? Reply to this e-mail. We always send this e-mail, because it is about "
                "access to your account."
            )
        ]
    else:
        ask = [
            _p("Choose which e-mails you get: ", A(ln.mail_pref, ln.mail_pref)),
            _p("Questions, or no more e-mails? Reply to this e-mail."),
        ]
    return [
        _p("Oncofiles runs on our own server in the EU (Slovakia)."),
        _p(A("Privacy", ln.privacy), ", ", A("Terms", ln.terms)),
        *ask,
    ]


# ── rendering ────────────────────────────────────────────────────────────────


def render(kind: str, lang: str, ctx: MailContext) -> Mail:
    """The mail of one kind in one language (``sk`` = Zdravomat, else Oncofiles)."""
    if kind not in _BUILDERS:
        raise ValueError(f"unknown lifecycle mail kind: {kind!r}")
    lang = "sk" if lang == "sk" else "en"
    ln = links(lang)
    subject, preheader, blocks = _BUILDERS[kind](lang, ctx, ln)
    footer = _footer(lang, kind, ln)
    from oncofiles import mail_assets

    text, html = render_parts(
        lang, subject, preheader, blocks, footer, logo=LOGO[lang], logo_img=mail_assets.logo(lang)
    )
    return Mail(kind, lang, subject, text, html)


# ── state, gates and sending ─────────────────────────────────────────────────


@dataclass(frozen=True)
class _Target:
    patient_id: str
    to: str
    lang: str


async def _eligible(db, patient_id: str, *, functional: bool = False) -> _Target | None:
    """The patient and recipient when every gate holds, else None. Reads
    nothing while the feature is off. Unless ``functional`` (reauth), an
    account that turned lifecycle mails off in the dashboard (#1136 phase 2)
    gets nothing: code ``opted_out``."""
    if not enabled() or not patient_id:
        return None
    cutoff = since()
    if cutoff is None:
        _warn_once(
            "since",
            f"lifecycle mail: {ENABLED_ENV} is on but {SINCE_ENV} is unset or not an ISO "
            "instant; nothing is sent",
        )
        _count("since_missing")
        return None
    from oncofiles import mailer

    if not mailer.is_configured():
        _count("mail_not_configured")
        return None
    patient = await db.get_patient(patient_id)
    if patient is None:  # erased
        _count("no_patient")
        return None
    if not getattr(patient, "is_active", True):  # archived
        _count("inactive")
        return None
    created = _parse_instant(getattr(patient, "created_at", None))
    if created is None or created < cutoff:
        _count("before_since")
        return None
    from oncofiles.holding_sql import first_recipient

    to = first_recipient(getattr(patient, "caregiver_email", "") or "")
    if not to:
        _count("no_recipient")
        return None
    if strict_address(to) is None:  # never send to what the relay could parse otherwise
        _count("recipient_invalid")
        logger.info("lifecycle mail: recipient_invalid patient %s", patient_id[:4])
        return None
    # Security review: the caregiver address is typed freely at creation, so a
    # mail goes only to an address proven by a Google sign-in (or a
    # DKIM-verified welcome@ mail) as this patient's caregiver.
    stored = await db.get_lifecycle_recipient_hash(patient_id=patient_id)
    wanted = recipient_hash(to)
    if not stored or not wanted or not hmac.compare_digest(stored, wanted):
        _count("recipient_unverified")
        logger.info("lifecycle mail: recipient_unverified")  # a code only (CodeQL)
        return None
    if not functional:
        from oncofiles import account_prefs

        if await account_prefs.lifecycle_mails_off(db, to):
            _count("opted_out")
            return None
    return _Target(patient_id, to, await _recipient_lang(db, to, patient))


_ADDR_FORBIDDEN = frozenset("<>%!,;\"'()[]\\:")
_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$", re.IGNORECASE
)


def strict_address(value) -> str | None:
    """``value`` when it is a plain addr-spec we can send to as it is, else
    None (security review: no parser differential between the hash check and
    the relay). Exactly one ``@``, no whitespace or control character, none of
    ``<>%!,;"'()[]\\:``, ``parseaddr`` returns it unchanged, a dotted domain."""
    if not isinstance(value, str) or not value or len(value) > 254:
        return None
    if any(c.isspace() or not c.isprintable() or c in _ADDR_FORBIDDEN for c in value):
        return None
    if value.count("@") != 1 or parseaddr(value)[1] != value:
        return None
    local, _, domain = value.partition("@")
    if not local or len(local) > 64 or local.startswith(".") or local.endswith("."):
        return None
    if ".." in local or not _DOMAIN_RE.match(domain):
        return None
    return value


def caregiver_email_error(raw) -> str | None:
    """None when ``raw`` (one address or a comma-separated list) holds only
    strict addresses, else an error text for a 400 (patient creation/update)."""
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        return "caregiver_email must be an e-mail address"
    for entry in raw.split(","):
        if strict_address(entry.strip()) is None:
            return "caregiver_email holds an invalid e-mail address"
    return None


def recipient_hash(email: str | None) -> str | None:
    """Keyed hash of an address in its canonical form (Gmail dots / +tag /
    googlemail ignored, as ``persistent_oauth._email_matches_caregiver``)."""
    from oncofiles.email_identity import canonical_email
    from oncofiles.secrets_keys import caller_email_hash

    if strict_address(email) is None:
        return None
    canon = canonical_email(email)
    return caller_email_hash(canon) if strict_address(canon) else None


async def record_verified_recipient(db, patient_id: str, email: str | None) -> bool:
    """Record ``email`` as the patient's verified lifecycle recipient when it
    is one of the patient's caregiver addresses. Call only with an address
    whose owner proved it: a Google-signed-in dashboard session, or the
    DKIM-verified From of a welcome@ trial. Never raises; True when stored."""
    try:
        if not patient_id or not email:
            return False
        from oncofiles.persistent_oauth import _email_matches_caregiver

        patient = await db.get_patient(patient_id)
        if patient is None or not _email_matches_caregiver(
            email, getattr(patient, "caregiver_email", None)
        ):
            return False
        value = recipient_hash(email)
        if not value:
            return False
        await db.set_lifecycle_recipient_hash(patient_id=patient_id, value=value)
        return True
    except Exception as exc:  # noqa: BLE001 - never blocks the caller
        logger.warning("lifecycle mail: recipient not recorded (%s)", type(exc).__name__)
        return False


async def _created_by_signer(db, patient, email: str) -> bool:
    """Security review: the sign-in backfill trusts a patient only when the
    signed-in person created it (its consent row carries the keyed hash of
    this e-mail), or it is a legacy patient (no consent row, created before
    ``SIGN_IN_BACKFILL_CUTOFF``). An attacker-created patient that merely
    lists the victim as caregiver never qualifies."""
    from oncofiles.secrets_keys import caller_email_hash

    consents = await db.get_patient_consents(patient_id=patient.patient_id)
    if consents:
        mine = caller_email_hash(email)
        return bool(mine) and any(
            c.get("caller_email_hash") and hmac.compare_digest(c["caller_email_hash"], mine)
            for c in consents
        )
    created = _parse_instant(getattr(patient, "created_at", None))
    cutoff = _parse_instant(SIGN_IN_BACKFILL_CUTOFF)
    return created is not None and created < cutoff


async def note_sign_in(db, email: str | None) -> int:
    """A Google-verified dashboard sign-in: for every patient whose FIRST
    caregiver address canonically equals ``email``, that has no verified
    recipient yet and that this person created (``_created_by_signer``),
    record it. Runs whatever the switch says (it sends nothing). Never
    raises; returns how many patients were updated."""
    try:
        wanted = recipient_hash(email)
        if not wanted:
            return 0
        from oncofiles.holding_sql import first_recipient

        updated = 0
        for patient in await db.list_patients(active_only=False):
            first = first_recipient(getattr(patient, "caregiver_email", "") or "")
            if recipient_hash(first) != wanted:
                continue
            if await db.get_lifecycle_recipient_hash(patient_id=patient.patient_id):
                continue
            if not await _created_by_signer(db, patient, email):
                _count("sign_in_not_creator")
                continue
            await db.set_lifecycle_recipient_hash(patient_id=patient.patient_id, value=wanted)
            updated += 1
        if updated:
            logger.info("lifecycle mail: recipient verified at sign-in patients=%d", updated)
        return updated
    except Exception as exc:  # noqa: BLE001 - never blocks a sign-in
        logger.warning("lifecycle mail: sign-in not noted (%s)", type(exc).__name__)
        return 0


async def operator_send(
    db, patient_id: str, kind: str, *, dry_run: bool = True, resend: bool = False
) -> dict:
    """Operator one-off send (``lifecycle_send``): the ``welcome`` of ONE named
    patient, ignoring ``LIFECYCLE_MAILS_SINCE`` (a retroactive welcome with the
    maintainer's OK). Every other gate holds: the switch, mail configured,
    an active patient, the verified recipient, once per patient (the same DB
    claim). ``resend`` (maintainer decision 2026-12-05) skips only the
    ``already_sent`` refusal: exactly one send per call, the first ``sent_at``
    stays, the re-send is counted in ``resent_at`` / ``resend_count``.
    Codes only in the answer, never the address."""
    if kind != "welcome":
        return {"result": "refused", "code": "unsupported_kind", "kinds": ["welcome"]}
    if not enabled():
        return {"result": "refused", "code": "disabled"}
    from oncofiles import mailer

    if not mailer.is_configured():
        return {"result": "refused", "code": "mail_not_configured"}
    patient = await db.get_patient(patient_id)
    if patient is None or not getattr(patient, "is_active", True):
        return {"result": "refused", "code": "inactive"}
    if await db.get_trial(patient_id=patient_id) is not None:
        return {"result": "refused", "code": "trial"}  # trials got the welcome reply
    from oncofiles.holding_sql import first_recipient

    to = first_recipient(getattr(patient, "caregiver_email", "") or "")
    if strict_address(to) is None:
        return {"result": "refused", "code": "recipient_invalid"}
    stored = await db.get_lifecycle_recipient_hash(patient_id=patient_id)
    wanted = recipient_hash(to)
    if not stored or not wanted or not hmac.compare_digest(stored, wanted):
        return {"result": "refused", "code": "recipient_unverified"}
    from oncofiles import account_prefs

    if await account_prefs.lifecycle_mails_off(db, to):  # #1136: the person said no
        return {"result": "refused", "code": "opted_out"}
    state = await db.lifecycle_mail_state(patient_id=patient_id, kind="welcome")
    again = bool(state and state.get("sent_at"))
    if again and not resend:
        return {"result": "refused", "code": "already_sent"}
    if dry_run:
        return {
            "result": "would_resend" if again else "would_send",
            "kind": kind,
            "lang": await _recipient_lang(db, to, patient),
        }
    target = _Target(patient_id, to, await _recipient_lang(db, to, patient))
    from oncofiles import onboarding

    ctx = MailContext(
        recipient=to,
        document_address=await _document_address(db, patient_id),
        chat=_chat_for(to),
        next_step=await onboarding.next_step(  # #1172
            db, patient_id, chat_available=_chat_for(to)
        ),
    )
    if again:
        return {"result": await _resend(db, target, "welcome", ctx), "kind": kind, "resend": True}
    return {"result": await _send(db, target, "welcome", ctx, window_s=None), "kind": kind}


async def _resend(db, target: _Target, kind: str, ctx: MailContext) -> str:
    """One operator re-send: no claim on ``sent_at`` (the first send stays),
    counted in ``resent_at`` / ``resend_count`` once the relay accepted it."""
    from oncofiles import mailer

    mono = time.monotonic()
    if not _rate_ok(mono):
        _count("rate_limited")
        return "rate_limited"
    mail = render(kind, target.lang, replace(ctx, recipient=target.to))
    ok = await mailer.send_mail(
        [target.to],
        mail.subject,
        mail.text,
        html=mail.html,
        tags=[f"lifecycle_{kind}", "resend"],
        sender=mailer.sender_for(target.lang),
    )
    if not ok:
        _count(f"{kind}_resend_failed")
        return "failed"
    await db.note_lifecycle_resend(patient_id=target.patient_id, kind=kind, at=_iso(_now()))
    _sent_times.append(mono)
    _count(f"{kind}_resent")
    logger.info(
        "lifecycle mail: resent kind=%s lang=%s patient %s",
        kind,
        target.lang,
        target.patient_id[:4],
    )
    return "resent"


def _rate_ok(now: float) -> bool:
    while _sent_times and now - _sent_times[0] > 3600:
        _sent_times.pop(0)
    return len(_sent_times) < MAILS_PER_HOUR


async def _send(db, target: _Target, kind: str, ctx: MailContext, *, window_s: int | None) -> str:
    """Claim, send, confirm or release. Returns an outcome code."""
    from oncofiles import mailer

    mono = time.monotonic()
    if not _rate_ok(mono):
        _count("rate_limited")
        logger.info("lifecycle mail: rate-limited kind=%s patient %s", kind, target.patient_id[:4])
        return "rate_limited"
    now = _now()
    at = _iso(now)
    claimed = await db.claim_lifecycle_mail(
        patient_id=target.patient_id,
        kind=kind,
        at=at,
        sent_before=None if window_s is None else _iso(now - timedelta(seconds=window_s)),
        failed_before=_iso(now - timedelta(seconds=RETRY_S)),
    )
    if not claimed:
        _count(f"{kind}_throttled")
        return "throttled"
    mail = render(kind, target.lang, replace(ctx, recipient=target.to))
    headers = None if kind == "welcome" else {"Auto-Submitted": "auto-generated"}
    ok = await mailer.send_mail(
        [target.to],
        mail.subject,
        mail.text,
        html=mail.html,
        tags=[f"lifecycle_{kind}"],
        headers=headers,
        sender=mailer.sender_for(target.lang),
    )
    if not ok:
        await db.release_lifecycle_mail(
            patient_id=target.patient_id, kind=kind, at=at, failed_at=at
        )
        _count(f"{kind}_failed")
        logger.info(
            "lifecycle mail: kind=%s patient %s not sent, retried later",
            kind,
            target.patient_id[:4],
        )
        return "failed"
    await db.confirm_lifecycle_mail(patient_id=target.patient_id, kind=kind, at=at)
    _sent_times.append(mono)
    _count(f"{kind}_sent")
    logger.info(
        "lifecycle mail: sent kind=%s lang=%s patient %s", kind, target.lang, target.patient_id[:4]
    )
    return "sent"


async def _drive_connected(db, patient_id: str) -> bool:
    """True when a Drive folder is linked (unknown counts as linked: the
    mail then says what it always said)."""
    try:
        token = await db.get_oauth_token(patient_id)
    except Exception:  # noqa: BLE001
        return True
    return bool(token is not None and token.gdrive_folder_id)


async def _document_address(db, patient_id: str) -> str | None:
    """The patient's private document address (created v1 when missing, never
    rotated), or None while inbound mail is off."""
    from oncofiles import inbound_email

    if not inbound_email.is_enabled():
        return None
    try:
        payload = await inbound_email.ensure_address(db, patient_id)
    except Exception as exc:  # noqa: BLE001 - the welcome goes without the address
        logger.warning("lifecycle mail: document address unavailable (%s)", type(exc).__name__)
        return None
    address = payload.get("address") if isinstance(payload, dict) else None
    return address or None


def _chat_for(email: str) -> bool:
    try:
        from oncofiles import chat_dashboard

        return bool(chat_dashboard.available_to(email))
    except Exception:  # noqa: BLE001
        return False


async def send_welcome(db, patient_id: str) -> str:
    """The welcome e-mail, once per patient. Never raises; returns a code."""
    try:
        target = await _eligible(db, patient_id)
        if target is None:
            return "not_eligible"
        state = await db.lifecycle_mail_state(patient_id=patient_id, kind="welcome")
        if state and state.get("sent_at"):
            return "throttled"
        if await db.get_trial(patient_id=patient_id) is not None:
            # maintainer decision: a welcome@ trial already got the welcome reply
            _count("welcome_trial_skipped")
            return "trial_skipped"
        from oncofiles import onboarding

        ctx = MailContext(
            recipient=target.to,
            document_address=await _document_address(db, patient_id),
            chat=_chat_for(target.to),
            # #1172: the same next step as the dashboard's "First steps" card
            next_step=await onboarding.next_step(
                db, patient_id, chat_available=_chat_for(target.to)
            ),
            drive_connected=await _drive_connected(db, patient_id),
        )
        return await _send(db, target, "welcome", ctx, window_s=None)
    except Exception as exc:  # noqa: BLE001 - never into the caller
        _count("error")
        logger.warning("lifecycle mail: welcome failed (%s)", type(exc).__name__)
        return "error"


async def send_nudge(db, patient_id: str, kind: str) -> str:
    """One "what's next" mail (``NUDGE_KINDS``), once per patient and kind.
    The caller (``lifecycle_nudges``) decides which one is due. Never raises."""
    try:
        if kind not in NUDGE_KINDS:
            return "unknown_kind"
        target = await _eligible(db, patient_id)
        if target is None:
            return "not_eligible"
        if await db.get_trial(patient_id=patient_id) is not None:
            return "trial_skipped"  # trials get the welcome@ / trial mails
        ctx = MailContext(
            recipient=target.to,
            document_address=(
                await _document_address(db, patient_id) if kind == "nudge_documents" else None
            ),
            chat=_chat_for(target.to),
        )
        return await _send(db, target, kind, ctx, window_s=None)
    except Exception as exc:  # noqa: BLE001 - never into the caller
        _count("error")
        logger.warning("lifecycle mail: %s failed (%s)", kind, type(exc).__name__)
        return "error"


async def send_tip(db, patient_id: str, kind: str) -> str:
    """One tip of the opt-in series (``TIP_KINDS``), once per patient and kind.
    Every lifecycle gate holds (``_eligible``: verified recipient, not opted
    out of lifecycle mails) and the recipient's account must have opted in to
    tips. The caller (``lifecycle_nudges``) decides which one is due and
    enforces the weekly gap. Never raises."""
    try:
        if kind not in TIP_KINDS:
            return "unknown_kind"
        target = await _eligible(db, patient_id)
        if target is None:
            return "not_eligible"
        from oncofiles import account_prefs

        if not await account_prefs.tips_on(db, target.to):
            _count("tips_not_opted_in")
            return "not_opted_in"
        if await db.get_trial(patient_id=patient_id) is not None:
            return "trial_skipped"
        ctx = MailContext(recipient=target.to, chat=_chat_for(target.to))
        return await _send(db, target, kind, ctx, window_s=None)
    except Exception as exc:  # noqa: BLE001 - never into the caller
        _count("error")
        logger.warning("lifecycle mail: %s failed (%s)", kind, type(exc).__name__)
        return "error"


async def send_reauth(db, patient_id: str, reason: str) -> str:
    """The reconnect-Google-Drive e-mail, at most once per 72 h. Never raises."""
    try:
        if reason not in REAUTH_REASONS:
            reason = "needs_reauth"
        target = await _eligible(db, patient_id, functional=True)  # never opted out
        if target is None:
            return "not_eligible"
        ctx = MailContext(recipient=target.to, reason=reason)
        return await _send(db, target, "reauth", ctx, window_s=REAUTH_WINDOW_S)
    except Exception as exc:  # noqa: BLE001
        _count("error")
        logger.warning("lifecycle mail: reauth failed (%s)", type(exc).__name__)
        return "error"


def sequence_counts(reports) -> dict:
    """Counts of one curated sequence from its run reports (codes and counts):
    ``real`` (a real run happened), ``filed`` (documents filed by its real
    runs), ``drained`` (its last real run ended ok with nothing left) and
    ``inbox_review`` (inbox documents its last real run left for a person)."""
    real = [
        r
        for r in reports or []
        if isinstance(r, dict)
        and not r.get("dry_run")
        and not r.get("blocked")
        and not r.get("error")
    ]
    filed = sum(
        1
        for r in real
        for d in r.get("documents") or []
        if isinstance(d, dict) and d.get("result") == "filed"
    )
    last = real[-1] if real else None
    drained = bool(last and last.get("status") == "ok" and last.get("inbox_drained"))
    inbox_review = 0
    if last is not None:
        labels = {str(x) for x in last.get("awaiting_review") or []}
        labels |= {
            str(d.get("source"))
            for d in last.get("documents") or []
            if isinstance(d, dict) and d.get("result") in REVIEW_RESULTS
        }
        inbox_review = len(labels)
    return {"real": bool(real), "filed": filed, "drained": drained, "inbox_review": inbox_review}


async def after_sequence(db, patient_id: str, reports) -> str:
    """A curated sequence of this patient ended: at most ONE of first_ready,
    attention, digest. Only at a sequence end that left the inbox drained.
    Never raises; returns a code."""
    try:
        if not enabled():
            return "disabled"
        counts = sequence_counts(reports)
        if not counts["real"] or not counts["drained"]:
            return "not_settled"
        target = await _eligible(db, patient_id)
        if target is None:
            return "not_eligible"
        review = await db.count_curated_review_rows(patient_id=patient_id)
        review += counts["inbox_review"]
        chat = _chat_for(target.to)
        attention = await db.lifecycle_mail_state(patient_id=patient_id, kind="attention")
        base = int((attention or {}).get("review_count") or 0)
        first = await db.lifecycle_mail_state(patient_id=patient_id, kind="first_ready")

        async def _baseline() -> None:
            await db.set_lifecycle_review_count(patient_id=patient_id, review_count=review)

        if not (first and first.get("sent_at")):
            trial = await db.get_trial(patient_id=patient_id)
            if not (trial and trial.get("ready_mail_sent_at")):
                filed_total = await db.count_filed_since(patient_id=patient_id)
                if filed_total > 0:
                    ctx = MailContext(filed=filed_total, review=review, chat=chat)
                    out = await _send(db, target, "first_ready", ctx, window_s=None)
                    if out == "sent":
                        await _baseline()
                    return f"first_ready_{out}"
        if review > base:
            ctx = MailContext(review=review, chat=chat)
            out = await _send(db, target, "attention", ctx, window_s=ATTENTION_WINDOW_S)
            if out == "sent":
                await _baseline()
                return "attention_sent"
            # throttled / failed: the baseline stays, so the rise is not lost
        # The digest counts from the last digest or first-ready mail, and its
        # window runs from either of them (no digest right after first_ready).
        digest = await db.lifecycle_mail_state(patient_id=patient_id, kind="digest")
        marks = [s.get("sent_at") for s in (digest, first) if s and s.get("sent_at")]
        since_at = max(marks) if marks else ""
        window_s = digest_hours() * 3600
        window_open = not since_at or since_at <= _iso(_now() - timedelta(seconds=window_s))
        filed = await db.count_filed_since(patient_id=patient_id, since=since_at)
        if filed > 0 and window_open:
            values = await db.count_new_values_since(patient_id=patient_id, since=since_at)
            ctx = MailContext(filed=filed, values=values, review=review, chat=chat)
            out = await _send(db, target, "digest", ctx, window_s=window_s)
            if out == "sent":
                await _baseline()
                return "digest_sent"
        if review < base:
            await _baseline()  # a fall lowers the bar (a rise waits for its mail)
        return "nothing_due"
    except Exception as exc:  # noqa: BLE001 - never into the curated loop
        _count("error")
        logger.warning("lifecycle mail: after_sequence failed (%s)", type(exc).__name__)
        return "error"


async def first_ready_sent(db, patient_id: str) -> bool:
    """True when this patient's first-ready lifecycle mail is out (or claimed):
    the trial "ready" mail must then not follow (never raises; False on error)."""
    try:
        state = await db.lifecycle_mail_state(patient_id=patient_id, kind="first_ready")
        return bool(state and state.get("sent_at"))
    except Exception:  # noqa: BLE001
        return False


# ── background kicks (from request handlers and hot paths) ──────────────────


def _spawn(make_coro) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(make_coro())
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


def kick_welcome(db, patient_id: str) -> None:
    """Send the welcome in the background (no-op while the feature is off)."""
    try:
        if enabled() and patient_id:
            _spawn(lambda: send_welcome(db, patient_id))
    except Exception as exc:  # noqa: BLE001
        logger.warning("lifecycle mail: welcome kick failed (%s)", type(exc).__name__)


def kick_reauth(db, patient_id: str, reason: str) -> None:
    """Send the reconnect mail in the background, at most one attempt per
    patient and reason per ``KICK_DEDUPE_S`` (the DB window is 72 h)."""
    try:
        if not enabled() or not patient_id:
            return
        key = (patient_id, reason)
        now = time.monotonic()
        last = _kicked.get(key)
        if last is not None and now - last < KICK_DEDUPE_S:
            return
        _kicked[key] = now
        _spawn(lambda: send_reauth(db, patient_id, reason))
    except Exception as exc:  # noqa: BLE001
        logger.warning("lifecycle mail: reauth kick failed (%s)", type(exc).__name__)


# ── preview ──────────────────────────────────────────────────────────────────

PREVIEW_CONTEXT = MailContext(
    recipient="jana.priklad@example.com",
    document_address="jana.priklad-k7m2qd@docs.oncofiles.com",
    chat=True,
    trial=False,
    filed=7,
    review=2,
    values=41,
    reason="needs_reauth",
    next_step="documents_in",
)


def write_preview(outdir: str | Path) -> list[Path]:
    """Every kind in both languages as ``<kind>_<lang>.html`` / ``.txt``,
    with invented sample data. Returns the written paths."""
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for kind in KINDS:
        for lang in LANGS:
            mail = render(kind, lang, PREVIEW_CONTEXT)
            html_path = out / f"{kind}_{lang}.html"
            text_path = out / f"{kind}_{lang}.txt"
            html_path.write_text(mail.html, encoding="utf-8")
            text_path.write_text(f"Subject: {mail.subject}\n\n{mail.text}", encoding="utf-8")
            written += [html_path, text_path]
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m oncofiles.lifecycle_mail")
    parser.add_argument("--preview", metavar="DIR", required=True, help="write previews here")
    args = parser.parse_args(argv)
    for path in write_preview(args.preview):
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())

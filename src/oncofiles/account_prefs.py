"""Language preference per user account (maintainer request 2026-12-05).

The language a person picks (the dashboard SK/EN switch, or the site switch
while signed in) is stored server-side for their ACCOUNT in
``account_preferences`` (migration 119), keyed by a keyed hash of the
canonical e-mail (:func:`oncofiles.email_identity.canonical_email` +
:func:`oncofiles.secrets_keys.account_pref_hash`); never the address itself.

It decides:

* the language AND the sender of every mail to that person
  (:func:`mail_lang` → :func:`oncofiles.mailer.sender_for`): ``sk`` mails come
  from the Zdravomat sender (``MAIL_FROM_SK`` / ``MAIL_REPLY_TO_SK``);
* the dashboard language on return (``/dashboard/verify`` and
  ``GET /api/patients`` answer ``ui_lang`` + ``ui_lang_source``);
* ``patients.preferred_lang`` of every patient whose FIRST caregiver is this
  account (:func:`follow_patients`, after an explicit choice; at creation via
  :func:`creation_lang`).

A new account (no row yet) gets an initial guess at its first sign-in or
patient creation (:func:`initial_lang`, ``only_if_missing``):

1. an explicit choice already made on this site (the first-party
   ``oncofiles_lang_choice`` cookie) → ``explicit``;
2. the domain it came in on: the Slovak site host → ``sk``; the dashboard
   reached with ``?lang=sk|en`` (from zdravomat.sk, or the site switch) →
   that language; the English host while the Slovak site is on → ``en``
   (source ``domain``);
3. else ``Accept-Language``: ``sk`` or ``cs`` first → ``sk``, otherwise ``en``
   (source ``accept_language``).

An explicit choice always overrides a guess. Everything here never raises
(a failed lookup = no preference). Logs: codes only, never an address.
"""

from __future__ import annotations

import logging

from oncofiles.database._account_prefs import ACCOUNT_LANGS, LANG_SOURCES

logger = logging.getLogger(__name__)

LANGS = ACCOUNT_LANGS
SOURCES = LANG_SOURCES
EXPLICIT = "explicit"
DOMAIN = "domain"
ACCEPT_LANGUAGE = "accept_language"

# First-party cookie of an explicit language choice on THIS site (set by
# POST /api/preferences/lang and by site-lang.js). Not a secret, not HttpOnly:
# the page script reads it so a returning visitor is never redirected against
# the choice. Values: "sk" | "en".
CHOICE_COOKIE = "oncofiles_lang_choice"
CHOICE_COOKIE_MAX_AGE = 365 * 24 * 3600


def normalise(value) -> str | None:
    if not isinstance(value, str):
        return None
    v = value.strip().lower()
    return v if v in LANGS else None


def account_hash(email: str | None) -> str | None:
    from oncofiles.email_identity import canonical_email
    from oncofiles.secrets_keys import account_pref_hash

    return account_pref_hash(canonical_email(email))


def accept_language_lang(header: str | None) -> str:
    """``sk`` when the highest-ranked language of ``Accept-Language`` is
    Slovak or Czech, else ``en`` (also for an empty or unreadable header)."""
    best: tuple[float, int, str] | None = None
    for pos, part in enumerate((header or "").split(",")):
        piece = part.strip()
        if not piece:
            continue
        tag, _, params = piece.partition(";")
        q = 1.0
        for p in params.split(";"):
            name, _, val = p.strip().partition("=")
            if name.strip().lower() == "q":
                try:
                    q = float(val)
                except ValueError:
                    q = 0.0
        primary = tag.strip().lower().split("-", 1)[0]
        if q <= 0 or not primary or primary == "*":
            continue
        key = (-q, pos, primary)
        if best is None or key < best:
            best = key
    return "sk" if best is not None and best[2] in ("sk", "cs") else "en"


def initial_lang(
    *, host: str = "", accept_language: str | None = None, cookie_choice=None, entry_lang=None
) -> tuple[str, str]:
    """(language, source) of a new account; see the module docstring."""
    choice = normalise(cookie_choice)
    if choice:
        return choice, EXPLICIT
    from oncofiles import site_lang

    try:
        if host and site_lang.site_for_host(host) == site_lang.SK:
            return "sk", DOMAIN
    except Exception:  # noqa: BLE001 - a host check never blocks a sign-in
        pass
    entry = normalise(entry_lang)
    if entry:
        return entry, DOMAIN
    try:
        if host and site_lang.enabled():
            return "en", DOMAIN
    except Exception:  # noqa: BLE001
        pass
    return accept_language_lang(accept_language), ACCEPT_LANGUAGE


def initial_lang_of_request(request, entry_lang=None) -> tuple[str, str]:
    headers = getattr(request, "headers", {}) or {}
    cookies = getattr(request, "cookies", None)
    cookie = cookies.get(CHOICE_COOKIE) if isinstance(cookies, dict) else None
    return initial_lang(
        host=headers.get("host", "") or "",
        accept_language=headers.get("accept-language"),
        cookie_choice=cookie,
        entry_lang=entry_lang,
    )


async def get_pref(db, email: str | None) -> dict | None:
    """``{lang, lang_source}`` of an account, or None (never raises)."""
    h = account_hash(email)
    if not h:
        return None
    try:
        row = await db.get_account_pref(h)
    except Exception:  # noqa: BLE001 - a lookup never breaks a mail or a sign-in
        logger.warning("account prefs: lookup failed")
        return None
    if not row or normalise(row.get("lang")) is None:
        return None
    return {"lang": row["lang"], "lang_source": row.get("lang_source") or ""}


async def ensure_initial(db, email: str | None, request, entry_lang=None) -> dict | None:
    """Store the initial guess when the account has no preference yet (an
    explicit cookie choice counts as explicit); returns the stored pref."""
    h = account_hash(email)
    if not h:
        return None
    lang, source = initial_lang_of_request(request, entry_lang)
    try:
        if await db.set_account_pref(h, lang, source, only_if_missing=True):
            logger.info("account prefs: initial lang=%s source=%s", lang, source)
            if source == EXPLICIT:
                await follow_patients(db, email, lang)
    except Exception:  # noqa: BLE001
        logger.warning("account prefs: initial store failed")
    return await get_pref(db, email)


async def set_explicit(db, email: str | None, lang: str) -> bool:
    """An explicit choice: stored (overrides any guess) and followed by the
    ``preferred_lang`` of every patient whose first caregiver this is."""
    lang = normalise(lang) or ""
    h = account_hash(email)
    if not lang or not h:
        return False
    await db.set_account_pref(h, lang, EXPLICIT)
    await follow_patients(db, email, lang)
    logger.info("account prefs: explicit lang=%s", lang)
    return True


async def set_lifecycle_mails(db, email: str | None, request, on: bool) -> bool:
    """#1136 phase 2: the account's lifecycle mails on / off (the dashboard
    toggle). An account without a row first gets its initial language guess
    (the column lives on that row). True when stored. Logs the code only."""
    h = account_hash(email)
    if not h:
        return False
    await ensure_initial(db, email, request)
    stored = await db.set_lifecycle_mail_opt_out(h, not on)
    logger.info("account prefs: lifecycle_mails=%s stored=%s", "on" if on else "off", stored)
    return stored


async def lifecycle_mails_state(db, email: str | None) -> bool | None:
    """The dashboard toggle's state: True (mails on), False (off), None (the
    account has no row yet). Never raises (a failed lookup = None)."""
    h = account_hash(email)
    if not h:
        return None
    try:
        row = await db.get_account_pref(h)
    except Exception:  # noqa: BLE001
        return None
    return None if not row else not bool(row.get("is_lifecycle_mail_opted_out"))


async def lifecycle_mails_off(db, email: str | None) -> bool:
    """True when the account turned lifecycle mails off, or when that cannot
    be read (a failed lookup never mails someone who may have said no)."""
    h = account_hash(email)
    if not h:
        return False
    try:
        row = await db.get_account_pref(h)
    except Exception:  # noqa: BLE001
        logger.warning("account prefs: opt-out lookup failed")
        return True
    return bool(row and row.get("is_lifecycle_mail_opted_out"))


async def set_tips(db, email: str | None, request, on: bool) -> bool:
    """#1136 tips series: the account's opt-in (the dashboard toggle). An
    account without a row first gets its initial language guess."""
    h = account_hash(email)
    if not h:
        return False
    await ensure_initial(db, email, request)
    stored = await db.set_tips_opt_in(h, on)
    logger.info("account prefs: tips=%s stored=%s", "on" if on else "off", stored)
    return stored


async def tips_state(db, email: str | None) -> bool | None:
    """The tips toggle: True (opted in), False, None (no row yet). Never raises."""
    h = account_hash(email)
    if not h:
        return None
    try:
        row = await db.get_account_pref(h)
    except Exception:  # noqa: BLE001
        return None
    return None if not row else bool(row.get("is_tips_opted_in"))


async def tips_on(db, email: str | None) -> bool:
    """True only when the account opted in AND did not turn lifecycle mails
    off; a failed lookup is False (never mail someone who did not ask)."""
    return bool(await tips_state(db, email)) and not await lifecycle_mails_off(db, email)


async def follow_patients(db, email: str | None, lang: str) -> int:
    """Set ``preferred_lang`` of the patients whose FIRST caregiver address is
    canonically this account; returns how many changed (never raises)."""
    from oncofiles.email_identity import canonical_email
    from oncofiles.holding_sql import first_recipient

    me = canonical_email(email)
    if not me or normalise(lang) is None:
        return 0
    changed = 0
    try:
        for p in await db.list_patients(active_only=False):
            first = first_recipient(getattr(p, "caregiver_email", "") or "")
            if canonical_email(first) != me or getattr(p, "preferred_lang", None) == lang:
                continue
            await db.update_patient(p.patient_id, preferred_lang=lang)
            changed += 1
    except Exception:  # noqa: BLE001
        logger.warning("account prefs: following patients failed")
    return changed


async def creation_lang(
    db, body: dict, host: str, first_caregiver: str | None
) -> tuple[str, str | None]:
    """``preferred_lang`` of a new patient (POST /api/patients): an EXPLICIT
    preference of its first caregiver's account wins; then the wizard / UI
    language (``lifecycle_mail.creation_lang``, which also validates); then
    the Slovak site host; then a guessed account preference; else ``en``."""
    from oncofiles import lifecycle_mail

    lang, error = lifecycle_mail.creation_lang(body, host="")
    if error:
        return lang, error
    pref = await get_pref(db, first_caregiver)
    if pref and pref["lang_source"] == EXPLICIT:
        return pref["lang"], None
    if any(
        isinstance(body.get(k), str) and body.get(k).strip() for k in ("preferred_lang", "lang")
    ):
        return lang, None
    by_host, _ = lifecycle_mail.creation_lang({}, host=host)
    if by_host == "sk":  # the Slovak site host
        return "sk", None
    if pref:
        return pref["lang"], None
    return by_host, None


async def mail_lang(db, to: str | None, *, patient=None, default: str = "en") -> str:
    """The language (and so the sender) of a mail to ``to``: the account's
    EXPLICIT preference, then the patient's ``preferred_lang`` (which follows
    its first caregiver's account), then a guessed account preference, then
    ``default``."""
    pref = await get_pref(db, to)
    if pref and pref["lang_source"] == EXPLICIT:
        return pref["lang"]
    if patient is not None:
        lang = normalise(getattr(patient, "preferred_lang", None))
        if lang:
            return lang
    if pref:
        return pref["lang"]
    return normalise(default) or "en"

"""Public read-only links (#1173 slice B, stacked on the invitations of slice A).

The owner of a patient (an address in ``patients.caregiver_email``) creates a
link ``/s/<token>`` that shows ONE patient's records read-only to anyone who
has it, without an account (e.g. an oncologist). Rules:

* the token is ``secrets.token_urlsafe(32)`` (256 bits), shown once at
  creation; only a keyed HMAC is stored (``secrets_keys.public_link_token_key``,
  derived from the mandatory ``HOLDING_STORE_SECRET``), so the DB never holds
  a usable link. The token is never logged: ``app_log.mask_request_path``
  masks ``/s/<token>`` in uvicorn's access log, our own logs carry only the
  link id and the patient id prefix;
* expiry 7 days by default, 30 or 90 days; never more and never "no expiry"
  (#1220). The owner renews a LIVE link (``renew``: expiry from now, again at
  most 90 days). A row written before the cap with no ``expires_at`` counts
  as expiring ``MAX_EXPIRY_DAYS`` after its ``created_at``
  (``effective_expires_at``, and the same rule in the SQL of
  ``live_public_link``): nothing is rewritten, and such an old link stopped
  at once if it is older than that;
* revocation takes effect at once (every view reads the row); every view
  updates ``last_used_at`` and ``view_count`` (after the page is sent);
* the page is minimal server-rendered HTML (no script, no form, no link out):
  the document list, the timeline and the latest facts with their source
  (document label, date, page). No chat, export, upload, MCP, Drive link,
  dashboard link or file name. Raw genotype data never shows (#1220): a
  document the extraction exclusion refuses (``llm_input.extraction_exclusion``,
  checked on its stored page text too when it is a raw export) is left out
  together with every fact and timeline row it is the source of, and any row
  whose shown text holds an rsID is left out. ``Cache-Control: no-store``,
  ``X-Robots-Tag: noindex, nofollow``, ``Referrer-Policy: no-referrer`` and a
  CSP of its own (nothing allowed but inline style);
* off by default: ``PUBLIC_LINKS_ENABLED=true`` (runtime env) AND
  ``HOLDING_STORE_SECRET``, else no link is created.

``/s/<token>`` always answers **200**, never 404 (Traefik keeps an access-log
row, with the full path and so the token, for every 4xx/5xx and for every
request of five seconds or more): a live link gets its page; a bad, revoked
or expired token, an archived patient, another method, a failed render, a
render over the cap (#1216, ``server._CAPABILITY_RENDER_TIMEOUT_S``) and the
feature switched off all get one identical neutral page (``gone_page``). A
refusal of the rate limiter gets its own neutral "try again in a minute" page
(``busy_page`` + ``Retry-After``, #1220), so a flood of random tokens never
makes a doctor think a valid link was revoked; it is 200 too, for the same
reason (a 429 would put the token into the access log).
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
from datetime import UTC, datetime, timedelta

logger = logging.getLogger(__name__)

ENABLED_ENV = "PUBLIC_LINKS_ENABLED"
PATH_PREFIX = "/s/"
BASE_URL = "https://oncofiles.com"

EXPIRY_DAYS = (7, 30, 90)
DEFAULT_EXPIRY_DAYS = 7
MAX_EXPIRY_DAYS = max(EXPIRY_DAYS)  # #1220: no link lives longer, no "never"
LABEL_MAX = 40
MAX_LIVE_LINKS_PER_PATIENT = 10
MAX_CREATES_PER_DAY = 10

DOCS_MAX = 300
TIMELINE_MAX = 150
FACTS_MAX = 200

# urlsafe base64 of 32 bytes is 43 characters; accept nothing else
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")

STATUS_BY_CODE = {
    "public_links_unavailable": 503,
    "invalid_expiry": 400,
    "not_renewable": 409,
    "invalid_label": 400,
    "too_many_links": 409,
    "daily_limit": 429,
    "not_found": 404,
}

_counters: dict[str, int] = {}


def _count(name: str) -> None:
    _counters[name] = _counters.get(name, 0) + 1


def counters() -> dict[str, int]:
    return dict(_counters)


def enabled() -> bool:
    return os.environ.get(ENABLED_ENV, "").strip().lower() == "true"


def available() -> bool:
    if not enabled():
        return False
    from oncofiles.secrets_keys import holding_store_secret_set

    return holding_store_secret_set()


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def token_hash(token: str) -> str | None:
    """Keyed hash of a well-formed token, else None (never raises)."""
    if not isinstance(token, str) or not _TOKEN_RE.match(token):
        return None
    try:
        from oncofiles.secrets_keys import public_link_token_key

        key = public_link_token_key()
    except Exception:  # noqa: BLE001 - no key = no link
        return None
    return hmac.new(key, token.encode(), hashlib.sha256).hexdigest()


def link_url(token: str) -> str:
    return f"{BASE_URL}{PATH_PREFIX}{token}"


def _parse_iso(value) -> datetime | None:
    try:
        return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return None


def legacy_cutoff(now: datetime | None = None) -> str:
    """A row without ``expires_at`` created at or before this instant is expired."""
    return _iso((now or _now()) - timedelta(days=MAX_EXPIRY_DAYS))


def effective_expires_at(row: dict) -> str | None:
    """``expires_at``, or for a row written before the #1220 cap (no expiry)
    ``created_at`` + ``MAX_EXPIRY_DAYS``. None only when such a row has an
    unreadable ``created_at``; ``display_status`` treats that as expired."""
    if row.get("expires_at"):
        return str(row["expires_at"])
    created = _parse_iso(row.get("created_at"))
    return _iso(created + timedelta(days=MAX_EXPIRY_DAYS)) if created else None


def display_status(row: dict, now: datetime | None = None) -> str:
    """active | expired | revoked."""
    if row.get("revoked_at"):
        return "revoked"
    exp = effective_expires_at(row)
    if exp is None or exp <= _iso(now or _now()):
        return "expired"
    return "active"


def _valid_expiry(expiry_days) -> bool:
    return (
        isinstance(expiry_days, int)
        and not isinstance(expiry_days, bool)
        and expiry_days in EXPIRY_DAYS
    )


def _refusal(code: str) -> dict:
    return {"ok": False, "code": code}


def _owner_hash(owner_email: str | None) -> str | None:
    from oncofiles.secrets_keys import caller_email_hash

    return caller_email_hash(owner_email or "")


def _clean_label(raw) -> str | None:
    """A short plain label ('' / None = none). Control characters refused."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        return None
    label = " ".join(raw.split())
    if len(label) > LABEL_MAX or any(not c.isprintable() for c in label):
        return None
    return label


async def _audit(db, patient_id: str, action: str, owner_email: str | None, data: dict) -> None:
    from oncofiles.models import ActivityLogEntry

    try:
        await db.insert_activity_log(
            ActivityLogEntry(
                patient_id=patient_id,
                session_id="public_links",
                agent_id="dashboard",
                tool_name=f"public_link_{action}",
                input_summary=json.dumps(
                    {"caller_email_hash": _owner_hash(owner_email), **data}, sort_keys=True
                ),
                output_summary=json.dumps({"result": "ok"}),
                status="ok",
                tags=json.dumps(["public_links", action]),
            )
        )
    except Exception as exc:  # noqa: BLE001 - the action stands without the audit row
        logger.warning("public_links: audit write failed (%s)", type(exc).__name__)


async def create(
    db,
    *,
    patient,
    owner_email: str | None,
    expiry_days=DEFAULT_EXPIRY_DAYS,
    label=None,
) -> dict:
    """Create a link; the ONLY place the token exists in clear is the answer.

    ``expiry_days`` must be one of ``EXPIRY_DAYS``; None ("no expiry") is
    ``invalid_expiry`` since #1220."""
    if not available():
        return _refusal("public_links_unavailable")
    if not _valid_expiry(expiry_days):
        return _refusal("invalid_expiry")
    clean = _clean_label(label)
    if clean is None:
        return _refusal("invalid_label")
    pid = patient.patient_id
    now = _now()
    if (
        await db.count_public_links(
            patient_id=pid, live_at=_iso(now), legacy_cutoff=legacy_cutoff(now)
        )
        >= MAX_LIVE_LINKS_PER_PATIENT
    ):
        return _refusal("too_many_links")
    if (
        await db.count_public_links(patient_id=pid, created_since=_iso(now - timedelta(days=1)))
        >= MAX_CREATES_PER_DAY
    ):
        return _refusal("daily_limit")
    expires_at = _iso(now + timedelta(days=int(expiry_days)))
    token = secrets.token_urlsafe(32)
    digest = token_hash(token)
    if digest is None:
        return _refusal("public_links_unavailable")
    link_id = await db.insert_public_link(
        patient_id=pid,
        token_hash=digest,
        label=clean or None,
        created_by_hash=_owner_hash(owner_email),
        created_at=_iso(now),
        expires_at=expires_at,
    )
    _count("created")
    await _audit(db, pid, "create", owner_email, {"link_id": link_id, "expiry_days": expiry_days})
    logger.info("public_links: link %d created patient=%s", link_id, pid[:4])
    return {
        "ok": True,
        "link_id": link_id,
        "url": link_url(token),
        "expires_at": expires_at,
    }


async def list_links(db, patient_id: str) -> list[dict]:
    """The owner's view: never the token or its hash."""
    now = _now()
    out = []
    for r in await db.list_public_links(patient_id=patient_id):
        out.append(
            {
                "id": int(r["id"]),
                "label": r["label"] or "",
                "status": display_status(r, now),
                "created_at": r["created_at"],
                "expires_at": effective_expires_at(r),
                "revoked_at": r["revoked_at"],
                "last_used_at": r["last_used_at"],
                "view_count": int(r["view_count"] or 0),
            }
        )
    return out


async def revoke(db, *, patient, owner_email: str | None, link_id) -> dict:
    if not available():
        return _refusal("public_links_unavailable")
    if not isinstance(link_id, int) or isinstance(link_id, bool):
        return _refusal("not_found")
    pid = patient.patient_id
    row = await db.get_public_link(link_id, patient_id=pid)
    if row is None:
        return _refusal("not_found")
    if row.get("revoked_at"):
        return {"ok": True, "link_id": link_id, "already": True}
    await db.revoke_public_link(link_id, patient_id=pid, revoked_at=_iso(_now()))
    _count("revoked")
    await _audit(db, pid, "revoke", owner_email, {"link_id": link_id})
    return {"ok": True, "link_id": link_id}


async def renew(db, *, patient, owner_email: str | None, link_id, expiry_days) -> dict:
    """The owner extends a LIVE link: ``expires_at`` = now + ``expiry_days``
    (one of ``EXPIRY_DAYS``, so never more than ``MAX_EXPIRY_DAYS`` from now).

    A revoked or already expired link is ``not_renewable`` (409): an old token
    the owner may have forgotten they shared is never brought back to life;
    they create a new link instead."""
    if not available():
        return _refusal("public_links_unavailable")
    if not isinstance(link_id, int) or isinstance(link_id, bool):
        return _refusal("not_found")
    if not _valid_expiry(expiry_days):
        return _refusal("invalid_expiry")
    pid = patient.patient_id
    row = await db.get_public_link(link_id, patient_id=pid)
    if row is None:
        return _refusal("not_found")
    now = _now()
    if display_status(row, now) != "active":
        return _refusal("not_renewable")
    expires_at = _iso(now + timedelta(days=int(expiry_days)))
    renewed = await db.renew_public_link(
        link_id,
        patient_id=pid,
        expires_at=expires_at,
        now=_iso(now),
        legacy_cutoff=legacy_cutoff(now),
    )
    if not renewed:
        return _refusal("not_renewable")  # revoked or expired in between
    _count("renewed")
    await _audit(db, pid, "renew", owner_email, {"link_id": link_id, "expiry_days": expiry_days})
    return {"ok": True, "link_id": link_id, "expires_at": expires_at}


async def lookup(db, token: str) -> dict | None:
    """The live row of a token (not revoked, not expired, ACTIVE patient), or
    None. READ-ONLY (one SELECT): the page route runs it under its render cap
    (#1216), and cancelling a read never leaves a transaction open."""
    if not available():
        return None
    digest = token_hash(token)
    if digest is None:
        _count("bad_token")
        return None
    now = _now()
    row = await db.live_public_link(
        token_hash=digest, now=_iso(now), legacy_cutoff=legacy_cutoff(now)
    )
    if row is None:
        _count("bad_token")
        return None
    return row


async def count_view(db, link: dict) -> None:
    """``view_count`` + 1 and ``last_used_at`` of a shown link. Never raises.
    The page route runs it AFTER the page is sent (a background task), so this
    one write is never under the render cap and never delays the answer."""
    try:
        await db.count_public_link_view(int(link["id"]), now=_iso(_now()))
    except Exception as exc:  # noqa: BLE001 - a view never fails on its counter
        logger.warning("public_links: view count failed (%s)", type(exc).__name__)
    _count("views")


async def resolve(db, token: str) -> dict | None:
    """``lookup`` then ``count_view`` in one call (for callers outside the page)."""
    row = await lookup(db, token)
    if row is not None:
        await count_view(db, row)
    return row


# ── the page ─────────────────────────────────────────────────────────────

# font-src 'self': the page's look (brand_page) uses our own font files
PAGE_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; font-src 'self'; img-src 'none'; "
    "form-action 'none'; frame-ancestors 'none'; base-uri 'none'"
)
PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "X-Robots-Tag": "noindex, nofollow, noarchive",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": PAGE_CSP,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}

# the look of the site and the mails (#1262): the navy band with the wordmark,
# our own fonts, navy headings; the wide table layout and the dark scheme stay
_STYLE = (
    "body{font:15px/1.5 'DM Sans',system-ui,-apple-system,Segoe UI,Arial,sans-serif;"
    "color:#0f172a;background:#f8fafc;margin:0;padding:0 16px 16px}"
    "main{max-width:960px;margin:0 auto}"
    ".bp-head{background:#000059;margin:0 -16px 16px;padding:18px 16px}"
    ".bp-head div{max-width:960px;margin:0 auto}"
    ".bp-logo{font:700 26px/1 Outfit,'DM Sans',Arial,Helvetica,sans-serif;"
    "letter-spacing:-.5px;color:#fff}.bp-logo span{color:#ff4646}"
    "h1,h2{font-family:Outfit,'DM Sans',Arial,Helvetica,sans-serif;color:#000059}"
    "h1{font-size:1.4rem;margin:.2rem 0}h2{font-size:1.1rem;margin:1.4rem 0 .4rem}"
    ".note{background:#e0f2fe;border-radius:8px;padding:.5rem .75rem;font-size:.9rem}"
    "table{border-collapse:collapse;width:100%;font-size:.9rem;background:#fff}"
    "th,td{border-bottom:1px solid #e2e8f0;padding:.35rem .5rem;text-align:left;"
    "vertical-align:top}th{color:#475569;font-weight:600}.wrap{overflow-x:auto}"
    ".muted{color:#64748b;font-size:.85rem}.nw{white-space:nowrap}"
    # U-074: on a phone each row is one block (date + item, value, source)
    "@media (max-width:600px){table,tbody,tr,td{display:block;width:auto}"
    "thead{display:none}tr{border-bottom:1px solid #e2e8f0;padding:.4rem 0}"
    "td{border:0;padding:.05rem .25rem}"
    'td[data-label]::before{content:attr(data-label) ": ";color:#64748b}}'
    "@media (prefers-color-scheme:dark){body{background:#0b1220;color:#e2e8f0}"
    "h1,h2{color:inherit}"
    "table{background:#111a2e}th,td,tr{border-color:#1e293b}.note{background:#0c2a43}}"
)

# the brand of each language (the page carries no link, only this name)
_BRAND = {"sk": "Zdravomat", "en": "Oncofiles"}

_T = {
    "title": ("Zdieľané zdravotné záznamy", "Shared health records"),
    "note": (
        "Len na čítanie. Odkaz vytvoril človek, ktorý tieto záznamy spravuje, a môže ho "
        "kedykoľvek zrušiť. Informatívny prehľad, nenahrádza ošetrujúceho lekára.",
        "Read-only. The person who manages these records created this link and can revoke "
        "it at any time. An informational overview; it does not replace the treating "
        "physician.",
    ),
    "as_of": ("Stav k {day}, zobrazuje {brand}.", "As of {day}, shown by {brand}."),
    "valid": ("Platí do", "Valid until"),
    "no_expiry": ("Bez dátumu skončenia platnosti", "No expiry date"),
    "facts": ("Posledné hodnoty", "Latest values"),
    "timeline": ("Časová os", "Timeline"),
    "documents": ("Dokumenty", "Documents"),
    "date": ("Dátum", "Date"),
    "name": ("Údaj", "Item"),
    "value": ("Hodnota", "Value"),
    "source": ("Zdroj", "Source"),
    "kind": ("Druh", "Kind"),
    "event": ("Udalosť", "Event"),
    "category": ("Kategória", "Category"),
    "institution": ("Zariadenie", "Institution"),
    "page": ("s.", "p."),
    "unverified": ("neoverené", "unverified"),
    "generic": ("všeobecný rozsah", "generic range"),
    "outside": ("mimo vytlačeného rozsahu", "outside the printed range"),
    "empty": ("Žiadne záznamy.", "No entries."),
    "og_title": (
        "Zdieľané zdravotné záznamy (len na čítanie)",
        "Shared health records (read-only)",
    ),
    "og_description": (
        "Záznamy uvidíte po otvorení odkazu. Len na čítanie.",
        "Open the link to see the records. Read-only.",
    ),
    "busy_title": ("Priveľa požiadaviek", "Too many requests"),
    "busy": (
        "Na tento server prišlo práve priveľa požiadaviek. Skúste to znova o minútu; "
        "váš odkaz tým nie je dotknutý.",
        "This server received too many requests just now. Try again in a minute; this "
        "does not affect your link.",
    ),
    "gone_title": ("Neplatný odkaz", "This link is not valid"),
    "gone": (
        "Odkaz neexistuje, vypršal alebo bol zrušený. Požiadajte toho, kto vám ho poslal, o nový.",
        "The link does not exist, has expired or was revoked. Ask the person who sent it "
        "for a new one.",
    ),
}

# U-023: the kind of a timeline row in words (codes of ``timeline_v.kind``);
# a fact category not listed here takes its ``clinical_record_type`` label
_KIND = {
    "planned": ("Plánovaný termín", "Planned date"),
    "encounter": ("Návšteva", "Visit"),
    "lab": ("Laboratórna hodnota", "Lab value"),
    "imaging": ("Zobrazovanie", "Imaging"),
    "procedure": ("Výkon", "Procedure"),
    "treatment": ("Liečba", "Treatment"),
    "medication": ("Liek", "Medicine"),
    "condition": ("Diagnóza", "Diagnosis"),
}

_MONTHS_EN = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_DAY_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
_MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")
_NUMBER_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_ALIAS_RE = re.compile(r"\s*\([^)]*alias[^)]*\)\s*$", re.I)

# U-029: link-preview fetchers of chat apps and social sites. They get one
# neutral page with only og tags (no lookup, no records, not counted as an
# open). Lower-case substrings of the User-Agent, only names a fetcher alone
# sends. A bare app name is not one (#1651): the app's in-app browser may carry
# it too, and there a real reader must get the records.
PREVIEW_AGENTS = (
    "slackbot",
    "slack-imgproxy",
    "facebookexternalhit",
    "facebot",
    "meta-externalagent",
    "twitterbot",
    "linkedinbot",
    "telegrambot",
    "discordbot",
    "skypeuripreview",
    "microsoftpreview",
    "redditbot",
    "pinterestbot",
    "embedly",
    "iframely",
    "mastodon",
    "cardyb",
    "snap url preview service",
    "vkshare",
    "applebot",
    "googlebot",
    "bingbot",
    "bingpreview",
)
# Fetchers known only by the app's name: the whole User-Agent starts with it
# ("WhatsApp/2.23.20.0 A", "Pinterest/0.2 (+https://…)"), while an in-app browser
# starts with "Mozilla/5.0". A Viber fetch that looks like a browser gets the
# records page, whose og tags are the same neutral ones.
_PREVIEW_START_RE = re.compile(r"(?:whatsapp|viber|viberbot|pinterest)/\d", re.I)


def is_preview_agent(user_agent: str | None) -> bool:
    """True for a known link-preview fetcher (``PREVIEW_AGENTS``, or an app's
    fetcher named at the start), never for an app's in-app browser (#1651)."""
    ua = (user_agent or "").strip().lower()
    return bool(_PREVIEW_START_RE.match(ua)) or any(a in ua for a in PREVIEW_AGENTS)


def page_lang(accept_language: str | None) -> str:
    """sk when the browser prefers Slovak or Czech, else en."""
    first = (accept_language or "").split(",")[0].strip().lower()
    return "sk" if first.startswith(("sk", "cs")) else "en"


def _t(key: str, lang: str) -> str:
    sk, en = _T[key]
    return sk if lang == "sk" else en


def _e(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _shell(lang: str, title: str, body: str, *, og: bool = False) -> str:
    from oncofiles import brand_page

    # U-029: neutral og tags (no image, no URL: the URL carries the token) on
    # the records page and the preview page, so a preview never shows a name
    meta = ""
    if og:
        meta = (
            '<meta property="og:type" content="website">'
            f'<meta property="og:title" content="{_e(_t("og_title", lang))}">'
            f'<meta property="og:description" content="{_e(_t("og_description", lang))}">'
            f'<meta property="og:site_name" content="{_e(_BRAND[lang])}">'
        )
    return (
        f'<!doctype html><html lang="{lang}"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="robots" content="noindex,nofollow,noarchive">'
        '<meta name="referrer" content="no-referrer">'
        f"{meta}<title>{_e(title)}</title>"
        f"<style>{brand_page.FONT_FACES}{_STYLE}</style></head>"
        f'<body><div class="bp-head"><div>{brand_page.wordmark(_BRAND[lang])}</div></div>'
        f"<main>{body}</main></body></html>"
    )


def gone_page(lang: str) -> str:
    """The one neutral answer for a bad, revoked or expired token."""
    return _shell(
        lang,
        _t("gone_title", lang),
        f"<h1>{_e(_t('gone_title', lang))}</h1><p>{_e(_t('gone', lang))}</p>",
    )


def preview_page(lang: str) -> str:
    """U-029: what a link-preview fetcher gets (``is_preview_agent``): only the
    neutral og tags and the same two sentences, for every token alike. The
    route answers it without a lookup, so it says nothing about the link and
    is never counted as an open."""
    return _shell(
        lang,
        _t("og_title", lang),
        f"<h1>{_e(_t('og_title', lang))}</h1><p>{_e(_t('og_description', lang))}</p>",
        og=True,
    )


def busy_page(lang: str) -> str:
    """The rate limiter's neutral answer (#1220): says nothing about the link
    (same for a live, unknown or revoked token), only "try again in a minute",
    so a flood of random tokens never looks like a revocation to a doctor."""
    return _shell(
        lang,
        _t("busy_title", lang),
        f"<h1>{_e(_t('busy_title', lang))}</h1><p>{_e(_t('busy', lang))}</p>",
    )


def _table(headers: list[str], rows: list[list[str]], lang: str) -> str:
    if not rows:
        return f'<p class="muted">{_e(_t("empty", lang))}</p>'
    head = "".join(f"<th>{_e(h)}</th>" for h in headers)
    labels = [_e(h) for h in headers]
    body = "".join(
        "<tr>"
        + "".join(
            f'<td data-label="{labels[i]}">{c}</td>' if i else f"<td>{c}</td>"
            for i, c in enumerate(r)
        )
        + "</tr>"
        for r in rows
    )
    return (
        f'<div class="wrap"><table><thead><tr>{head}</tr></thead>'
        f"<tbody>{body}</tbody></table></div>"
    )


def fmt_date(value, lang: str) -> str:
    """A day as ``20. 2. 2027`` (sk) or ``20 Feb 2027`` (en); a month as
    ``2. 2027`` / ``Feb 2027``; anything else as given."""
    text = "" if value is None else str(value)
    m = _DAY_RE.match(text)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12:
            return f"{d}. {mo}. {y}" if lang == "sk" else f"{d} {_MONTHS_EN[mo - 1]} {y}"
    m = _MONTH_RE.match(text)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            return f"{mo}. {y}" if lang == "sk" else f"{_MONTHS_EN[mo - 1]} {y}"
    return text


def fmt_number(value, lang: str) -> str:
    """A plain number without a trailing ``.0``, with a decimal comma in sk;
    any other text as given."""
    from decimal import Decimal, InvalidOperation

    text = "" if value is None else str(value).strip()
    if not _NUMBER_RE.match(text):
        return text
    try:
        out = format(Decimal(text).normalize(), "f")
    except InvalidOperation:
        return text
    if out in ("-0", ""):
        out = "0"
    return out.replace(".", ",") if lang == "sk" else out


def _date_cell(value, lang: str) -> str:
    text = fmt_date(value, lang)
    return f'<span class="nw">{_e(text)}</span>' if text else ""


def _no_alias(label: str | None) -> str:
    """A vocabulary label without an internal note such as "(starý alias)"."""
    return _ALIAS_RE.sub("", label or "")


def _kind_label(kind, lang: str) -> str:
    from oncofiles import vocab

    code = str(kind or "")
    if code in _KIND:
        sk, en = _KIND[code]
        return sk if lang == "sk" else en
    return vocab.label("clinical_record_type", code, lang) or code


def _source_cell(doc: dict | None, page, tokens, lang: str) -> str:
    from oncofiles import source_refs

    if not doc:
        return ""
    sk, en = source_refs.doc_label(doc, tokens)
    day, _ = source_refs.document_date(doc)
    parts = [_e(_no_alias(sk if lang == "sk" else en))]
    if day:
        parts.append(_date_cell(day, lang))
    pg = source_refs._positive_int(page)
    if pg:
        parts.append(f'<span class="nw">{_e(_t("page", lang))} {pg}</span>')
    return ", ".join(parts)


def _value(row: dict, lang: str, *, timeline: bool = False, numeric: bool = False) -> str:
    """The shown value: a number (``value_num``) in the page's format, a text
    value as printed (#1651: "1.50" stays "1.50"), unit, the flag with
    where it comes from (#929, U-022: a generic flag always says so) and the
    unverified mark. In the timeline a lab's own flag is spelled out as
    outside its printed range (U-023). A timeline row has one ``value`` column
    for both kinds: *numeric* says that it holds the fact's ``value_num``."""
    from oncofiles.fact_labels import FLAG_GENERIC, flag_source

    value = row.get("value_text")
    if value in (None, ""):
        value = row.get("value_num")
        numeric = numeric or value is not None
    if value in (None, ""):
        value = row.get("value")
    text = fmt_number(value, lang) if numeric else str("" if value is None else value).strip()
    if row.get("unit"):
        text = f"{text} {row['unit']}"
    flag = row.get("flag")
    if flag:
        source = row.get("flag_source")
        if source is None:
            source = flag_source(flag, row.get("metadata_json") or row.get("metadata"))
        if source == FLAG_GENERIC:
            text = f"{text} ({flag}, {_t('generic', lang)})"
        elif timeline:
            text = f"{text} ({flag}, {_t('outside', lang)})"
        else:
            text = f"{text} ({flag})"
    text = text.strip()
    if row.get("verification") == "unverified":
        text = f"{text}, {_t('unverified', lang)}" if text else _t("unverified", lang)
    return _e(text)


def _as_of(lang: str) -> str:
    """Today in the patients' zone, as shown in the page header."""
    from zoneinfo import ZoneInfo

    day = datetime.now(ZoneInfo("Europe/Bratislava")).date().isoformat()
    return _t("as_of", lang).format(day=fmt_date(day, lang), brand=_BRAND[lang])


_RSID = re.compile(r"\brs\d{3,}\b", re.I)
# at most this many raw exports per page get their stored text read for the
# rsID rule; any further raw export is left out unchecked (fail closed)
RAW_EXPORT_TEXT_CHECKS = 20


def _has_rsid(*values) -> bool:
    """True when any shown value holds an rsID (raw genotype data, #1220)."""
    return any(_RSID.search(str(v)) for v in values if v not in (None, ""))


def _clean_cells(rows: list[list[str]]) -> list[list[str]]:
    """Rows whose final rendered cells (unescaped back to text) hold no rsID."""
    return [r for r in rows if not _has_rsid(*(html.unescape(c) for c in r))]


def _probe(doc, name) -> dict:
    meta = doc.structured_metadata
    if isinstance(meta, str) and meta:
        # left as text when unreadable: counts as unsure (excluded for a raw export)
        with contextlib.suppress(ValueError):
            meta = json.loads(meta)
    return {
        "filename": name or "",
        "mime_type": doc.mime_type,
        "category": doc.category.value if doc.category else "other",
        "structured_metadata": meta,
    }


def _assistant_row(row: dict) -> bool:
    """A row of the assistant family (#1387 / #1554): ``extracted_by`` starts
    with ``assistant:`` or its metadata says ``authored_by: assistant``. Such a
    row was typed through a user tool, not printed, so a public page never
    shows it, whatever its verification. Device and calendar rows are not of
    this family and are unaffected."""
    from oncofiles.fact_labels import is_assistant

    if is_assistant(row.get("extracted_by")):
        return True
    for key in ("metadata_json", "metadata"):
        meta = row.get(key)
        if isinstance(meta, str):
            try:
                meta = json.loads(meta or "{}")
            except ValueError:
                meta = None
        if isinstance(meta, dict) and meta.get("authored_by") == "assistant":
            return True
    return False


async def _excluded_docs(db, pid: str, docs) -> set[int]:
    """Ids of documents that must never show on a public page (#1220): what
    ``llm_input.extraction_exclusion`` refuses for the stored or the original
    file name, and a raw export whose stored page text it refuses (rsIDs),
    reading the text of at most ``RAW_EXPORT_TEXT_CHECKS`` raw exports."""
    from oncofiles.curated.llm_input import extraction_exclusion, is_raw_export

    out: set[int] = set()
    checks = 0
    for d in docs:
        probes = [_probe(d, n) for n in {d.filename, getattr(d, "original_filename", None)} if n]
        if not probes:
            probes = [_probe(d, "")]
        if any(extraction_exclusion(p) for p in probes) or _has_rsid(
            d.filename, getattr(d, "title", None)
        ):
            out.add(d.id)
            continue
        if not any(is_raw_export(p) for p in probes):
            continue
        if checks >= RAW_EXPORT_TEXT_CHECKS:
            out.add(d.id)
            continue
        checks += 1
        pages = [
            (p["page_number"], p["extracted_text"] or "")
            for p in await db.get_ocr_pages(d.id, patient_id=pid)
        ]
        if any(extraction_exclusion(p, pages) for p in probes):
            out.add(d.id)
    return out


async def render_page(db, link: dict, lang: str) -> str:
    """The read-only page of one patient (``link["patient_id"]``).

    READ-ONLY on purpose (every call a SELECT): the page route runs it under
    the render cap (#1216), and cancelling a read on the shared connection
    never leaves a transaction open."""
    from oncofiles import source_refs, vocab

    pid = link["patient_id"]
    patient = await db.get_patient(pid)
    tokens = await source_refs.patient_tokens(db, pid)
    docs = await db.list_documents(patient_id=pid, limit=DOCS_MAX)
    total_docs = await db.count_documents(patient_id=pid)  # one bounded COUNT
    excluded = await _excluded_docs(db, pid, docs)
    facts = (await db.latest_fact_rows(patient_id=pid))[:FACTS_MAX]
    timeline = await db.timeline_rows(
        patient_id=pid, limit=TIMELINE_MAX, exclude_entities=("document",)
    )
    # the source documents of facts / timeline rows beyond the listed ones are
    # checked too; a source that is not a live document of this patient
    # cannot be checked, so its rows are left out (fail closed)
    listed = {d.id for d in docs}
    sources = {
        r.get("source_document_id") for r in [*facts, *timeline] if r.get("source_document_id")
    }
    extra_ids = {int(i) for i in sources if isinstance(i, int) and i not in listed}
    extra = await db.get_documents_by_ids(extra_ids, patient_id=pid) if extra_ids else {}
    excluded |= await _excluded_docs(db, pid, list(extra.values()))
    known = listed | set(extra)

    # #1554: timeline rows carry no metadata; their assistant marks are read here
    refs: dict[str, list[int]] = {}
    for t in timeline:
        if isinstance(t.get("entity_id"), int):
            refs.setdefault(str(t.get("entity")), []).append(t["entity_id"])
    typed = await db.assistant_entity_ids(patient_id=pid, refs=refs)

    def _shown(row: dict) -> bool:
        # #1554: typed by an assistant, never published (whatever its verification)
        if _assistant_row(row) or (row.get("entity"), row.get("entity_id")) in typed:
            return False
        src = row.get("source_document_id")
        if src is not None and (src in excluded or src not in known):
            return False
        # every text field of the row (not a chosen list), then the final
        # rendered cells again below (``_clean_cells``): nothing escapes it
        return not _has_rsid(*(v for v in row.values() if isinstance(v, str)))

    hidden = sum(1 for d in docs if d.id in excluded)
    docs = [d for d in docs if d.id not in excluded]
    facts = [f for f in facts if _shown(f)]
    timeline = [t for t in timeline if _shown(t)]
    doc_rows = {}
    doc_list = []
    for d in docs:
        row = {
            "id": d.id,
            "title": getattr(d, "title", None),
            "filename": d.filename,
            "category": d.category.value if d.category else "other",
            "document_date": d.document_date.isoformat() if d.document_date else None,
            "file_id": d.file_id,
            "structured_metadata": d.structured_metadata,
        }
        doc_rows[d.id] = row
        doc_list.append((d, row))

    name_key = "name_sk" if lang == "sk" else "name_en"

    # A fact without a vocabulary name falls back to its PRINTED label, which
    # can hold the patient's name: every name goes through ``safe_title`` and
    # a refused one is replaced by the fact's code.
    def _fact_name(f: dict) -> str:
        for name in (f.get(name_key), f.get("name_en"), f.get("code")):
            if shown := source_refs.safe_title(name, tokens):
                return shown
        return ""

    # U-023: each fact once. An imaging row (conclusion, finding, lesion)
    # shown in the timeline is left out of the latest values.
    in_timeline = {t.get("entity_id") for t in timeline if t.get("entity") == "fact"}
    facts = [
        f for f in facts if not (f.get("category") == "imaging" and f.get("id") in in_timeline)
    ]
    facts.sort(key=lambda f: (_fact_name(f).casefold(), str(f.get("code") or "")))
    names = await db.fact_names(
        patient_id=pid,
        ids=[t["entity_id"] for t in timeline if t.get("entity") == "fact"
             and isinstance(t.get("entity_id"), int)],
    )  # fmt: skip

    def _timeline_title(t: dict) -> str:
        if t.get("entity") == "fact" and t.get("entity_id") in names:
            sk, en, code, _ = names[t["entity_id"]]
            for name in (sk if lang == "sk" else en, en, sk, code):
                if shown := source_refs.safe_title(name, tokens):
                    return shown
        return source_refs.safe_title(t.get("title"), tokens) or ""

    def _is_number(t: dict) -> bool:
        return t.get("entity") == "fact" and names.get(t.get("entity_id"), ("", "", "", 0))[3]

    fact_rows = [
        [
            _date_cell(str(f.get("effective_at") or "")[:10], lang),
            _e(_fact_name(f)),
            _value(f, lang),
            _source_cell(doc_rows.get(f.get("source_document_id")), f.get("page_number"),
                         tokens, lang),
        ]
        for f in facts
    ]  # fmt: skip
    timeline_rows = [
        [
            _date_cell(str(t.get("at") or "")[:10], lang),
            _e(_kind_label(t.get("kind"), lang)),
            _e(_timeline_title(t)),
            _value(t, lang, timeline=True, numeric=_is_number(t)),
            _source_cell(doc_rows.get(t.get("source_document_id")), t.get("page_number"),
                         tokens, lang),
        ]
        for t in timeline
    ]  # fmt: skip
    document_rows = []
    for d, row in doc_list:
        day, _ = source_refs.document_date(row)
        sk, en = source_refs.doc_label(row, tokens)
        label = _no_alias(sk if lang == "sk" else en)
        category = _no_alias(
            vocab.label("document_category", row["category"], lang) or row["category"]
        )
        # U-023: the label repeats the category for most documents; a title
        # (a document of a generic category) is added to it, never doubled
        shown = category if label == category else f"{category} · {label}"
        document_rows.append(
            [
                _date_cell(day or "", lang),
                _e(shown),
                _e(d.institution if d.institution and d.institution != "Unknown" else ""),
            ]
        )
    # #1220: the last check runs on exactly what would be rendered
    fact_rows = _clean_cells(fact_rows)
    timeline_rows = _clean_cells(timeline_rows)
    shown_docs = _clean_cells(document_rows)
    hidden += len(document_rows) - len(shown_docs)
    document_rows = shown_docs
    expires = effective_expires_at(link)
    valid = (
        f"{_e(_t('valid', lang))} {_date_cell(str(expires)[:10], lang)}."
        if expires
        else _e(_t("no_expiry", lang))
    )
    name = patient.display_name if patient else ""
    body = (
        f"<h1>{_e(_t('title', lang))}: {_e(name)}</h1>"
        f'<p class="note">{_e(_t("note", lang))}</p>'
        f'<p class="muted">{_e(_as_of(lang))} {valid}</p>'
        f"<h2>{_e(_t('facts', lang))}</h2>"
        + _table(
            [_t("date", lang), _t("name", lang), _t("value", lang), _t("source", lang)],
            fact_rows,
            lang,
        )
        + f"<h2>{_e(_t('timeline', lang))}</h2>"
        + _table(
            [
                _t("date", lang),
                _t("kind", lang),
                _t("event", lang),
                _t("value", lang),
                _t("source", lang),
            ],
            timeline_rows,
            lang,
        )
        + f"<h2>{_e(_t('documents', lang))}</h2>"
        + _table(
            [_t("date", lang), _t("category", lang), _t("institution", lang)],
            document_rows,
            lang,
        )
        # left-out documents are not "more documents" (never hinted at)
        + _more(total_docs - hidden - len(document_rows), lang)
    )
    return _shell(lang, _t("title", lang), body, og=True)


def _more(hidden: int, lang: str) -> str:
    """'and N more documents' when the list was cut at DOCS_MAX (never silent)."""
    if hidden <= 0:
        return ""
    sk = f"… a ďalších {hidden} dokumentov (zoznam je skrátený)."
    en = f"… and {hidden} more documents (the list is shortened)."
    return f'<p class="muted">{_e(sk if lang == "sk" else en)}</p>'

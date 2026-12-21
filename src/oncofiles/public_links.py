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

PAGE_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src 'none'; "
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

_STYLE = (
    "body{font:15px/1.5 system-ui,-apple-system,Segoe UI,Arial,sans-serif;color:#0f172a;"
    "background:#f8fafc;margin:0;padding:16px}main{max-width:960px;margin:0 auto}"
    "h1{font-size:1.4rem;margin:.2rem 0}h2{font-size:1.1rem;margin:1.4rem 0 .4rem}"
    ".note{background:#e0f2fe;border-radius:8px;padding:.5rem .75rem;font-size:.9rem}"
    "table{border-collapse:collapse;width:100%;font-size:.9rem;background:#fff}"
    "th,td{border-bottom:1px solid #e2e8f0;padding:.35rem .5rem;text-align:left;"
    "vertical-align:top}th{color:#475569;font-weight:600}.wrap{overflow-x:auto}"
    ".muted{color:#64748b;font-size:.85rem}"
    "@media (prefers-color-scheme:dark){body{background:#0b1220;color:#e2e8f0}"
    "table{background:#111a2e}th,td{border-color:#1e293b}.note{background:#0c2a43}}"
)

_T = {
    "title": ("Zdieľané zdravotné záznamy", "Shared health records"),
    "note": (
        "Len na čítanie. Tento odkaz vytvoril opatrovateľ pacienta; môže ho kedykoľvek "
        "zrušiť. Informatívny prehľad, nenahrádza ošetrujúceho lekára.",
        "Read-only. The patient's caregiver created this link and can revoke it at any "
        "time. An informational overview; it does not replace the treating physician.",
    ),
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
    "empty": ("Žiadne záznamy.", "No entries."),
    "busy_title": ("Priveľa požiadaviek", "Too many requests"),
    "busy": (
        "Na tento server prišlo práve priveľa požiadaviek. Skúste to znova o minútu; "
        "váš odkaz tým nie je dotknutý.",
        "This server received too many requests just now. Try again in a minute; this "
        "does not affect your link.",
    ),
    "gone_title": ("Odkaz nie je platný", "This link is not valid"),
    "gone": (
        "Odkaz neexistuje, vypršal alebo ho opatrovateľ zrušil. Požiadajte ho o nový.",
        "The link does not exist, has expired or was revoked by the caregiver. Ask them "
        "for a new one.",
    ),
}


def page_lang(accept_language: str | None) -> str:
    """sk when the browser prefers Slovak or Czech, else en."""
    first = (accept_language or "").split(",")[0].strip().lower()
    return "sk" if first.startswith(("sk", "cs")) else "en"


def _t(key: str, lang: str) -> str:
    sk, en = _T[key]
    return sk if lang == "sk" else en


def _e(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _shell(lang: str, title: str, body: str) -> str:
    return (
        f'<!doctype html><html lang="{lang}"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="robots" content="noindex,nofollow,noarchive">'
        '<meta name="referrer" content="no-referrer">'
        f"<title>{_e(title)}</title><style>{_STYLE}</style></head>"
        f"<body><main>{body}</main></body></html>"
    )


def gone_page(lang: str) -> str:
    """The one neutral answer for a bad, revoked or expired token."""
    return _shell(
        lang,
        _t("gone_title", lang),
        f"<h1>{_e(_t('gone_title', lang))}</h1><p>{_e(_t('gone', lang))}</p>",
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
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return (
        f'<div class="wrap"><table><thead><tr>{head}</tr></thead>'
        f"<tbody>{body}</tbody></table></div>"
    )


def _source_cell(doc: dict | None, page, tokens, lang: str) -> str:
    from oncofiles import source_refs

    if not doc:
        return ""
    sk, en = source_refs.doc_label(doc, tokens)
    day, _ = source_refs.document_date(doc)
    parts = [sk if lang == "sk" else en]
    if day:
        parts.append(day)
    pg = source_refs._positive_int(page)
    if pg:
        parts.append(f"{_t('page', lang)} {pg}")
    return _e(", ".join(parts))


def _value(row: dict, lang: str) -> str:
    value = row.get("value_text")
    if value in (None, ""):
        value = row.get("value_num")
    if value in (None, ""):
        value = row.get("value")
    text = "" if value is None else str(value)
    if row.get("unit"):
        text = f"{text} {row['unit']}"
    if row.get("flag"):
        text = f"{text} ({row['flag']})"
    if row.get("verification") == "unverified":
        text = f"{text} · {_t('unverified', lang)}"
    return _e(text.strip())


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
    fact_rows = [
        [
            _e(str(f.get("effective_at") or "")[:10]),
            _e(f.get(name_key) or f.get("name_en") or f.get("code") or ""),
            _value(f, lang),
            _source_cell(doc_rows.get(f.get("source_document_id")), f.get("page_number"),
                         tokens, lang),
        ]
        for f in facts
    ]  # fmt: skip
    timeline_rows = [
        [
            _e(str(t.get("at") or "")[:10]),
            _e(t.get("kind") or ""),
            _e(source_refs.safe_title(t.get("title"), tokens) or ""),
            _value(t, lang),
            _source_cell(doc_rows.get(t.get("source_document_id")), t.get("page_number"),
                         tokens, lang),
        ]
        for t in timeline
    ]  # fmt: skip
    document_rows = []
    for d, row in doc_list:
        day, _ = source_refs.document_date(row)
        sk, en = source_refs.doc_label(row, tokens)
        category = vocab.label("document_category", row["category"], lang) or row["category"]
        document_rows.append(
            [
                _e(day or ""),
                _e(sk if lang == "sk" else en),
                _e(category),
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
    valid = f"{_t('valid', lang)} {_e(str(expires)[:10])}" if expires else _e(_t("no_expiry", lang))
    name = patient.display_name if patient else ""
    body = (
        f"<h1>{_e(_t('title', lang))}: {_e(name)}</h1>"
        f'<p class="note">{_e(_t("note", lang))}</p><p class="muted">{valid}</p>'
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
            [_t("date", lang), _t("name", lang), _t("category", lang), _t("institution", lang)],
            document_rows,
            lang,
        )
        # left-out documents are not "more documents" (never hinted at)
        + _more(total_docs - hidden - len(document_rows), lang)
    )
    return _shell(lang, _t("title", lang), body)


def _more(hidden: int, lang: str) -> str:
    """'and N more documents' when the list was cut at DOCS_MAX (never silent)."""
    if hidden <= 0:
        return ""
    sk = f"… a ďalších {hidden} dokumentov (zoznam je skrátený)."
    en = f"… and {hidden} more documents (the list is shortened)."
    return f'<p class="muted">{_e(sk if lang == "sk" else en)}</p>'

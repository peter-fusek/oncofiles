"""Outgoing e-mail over SMTP (#834).

The single path for every e-mail Oncofiles sends: onboarding notes,
pipeline alerts and the inbound-mail receipts and notices. Standard library
only (``smtplib`` + ``email.message``); the relay is Brevo in production, but
nothing here is provider-specific beyond the optional ``X-Mailin-Tag`` header,
which other relays ignore.

Configuration is read from the environment at call time:

- ``SMTP_HOST`` (required), ``SMTP_PORT`` (default 587)
- ``SMTP_USER`` / ``SMTP_PASSWORD`` (login is skipped when the user is empty)
- ``SMTP_SSL`` (``true`` = implicit TLS; also implied by port 465). Otherwise
  STARTTLS is mandatory: a relay without STARTTLS fails the send, there is no
  plaintext fallback.
- ``MAIL_FROM`` (required), e.g. ``Oncofiles <noreply@oncofiles.com>``
- ``MAIL_REPLY_TO`` (optional, default Reply-To)
- ``MAIL_FROM_SK`` / ``MAIL_REPLY_TO_SK`` (optional): sender and Reply-To of
  every mail sent in Slovak (Zdravomat, e.g. ``Zdravomat <ahoj@zdravomat.sk>``),
  chosen by :func:`sender_for`. Each falls back to ``MAIL_FROM`` /
  ``MAIL_REPLY_TO`` while unset, so it is deploy-safe before the relay has
  authenticated the zdravomat.sk domain. Neither oncofiles.com nor
  zdravomat.sk has a mailbox: a Reply-To comes ONLY from the env (a read
  inbox), never from a template or a default here.
- ``NOTIFY_TO_EMAIL`` (admin alerts; comma-separated list allowed)
- ``MAIL_DAILY_BUDGET`` (#1618, default ``DEFAULT_DAILY_BUDGET``; ``0`` = no
  limit): recipients of all mails together in a rolling 24 h, counted in this
  process. Over it a mail is refused like a relay failure (its caller retries
  or drops it as before) with the code ``mail_budget_exhausted``. Notices
  about a person's data (``ACCOUNT_KINDS``) have a pool of their own; the
  notice of a new assistant connection (``SECURITY_KINDS``) shares no pool with
  anybody else, and ``OPERATOR_KINDS`` always go out.
  The relay account may be shared with other apps, so the default is low.

Logging rule: never an address, a password, a subject or a body. A send is
logged with its kind, the recipient count and a short hash of the Message-ID;
a failure with the exception class and, for SMTP replies, the numeric code.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import re
import smtplib
import ssl
import time
from collections import Counter, deque
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr

logger = logging.getLogger(__name__)

SMTP_TIMEOUT_S = 10.0
DEFAULT_SMTP_PORT = 587
BUDGET_ENV = "MAIL_DAILY_BUDGET"
DEFAULT_DAILY_BUDGET = 100
ACCOUNT_BUDGET = 50  # recipients a day of ACCOUNT_KINDS, counted apart
SECURITY_PER_RECIPIENT = 5  # SECURITY_KINDS a day to one address
BUDGET_CODE = "mail_budget_exhausted"  # in the log and on readiness (infra alert)
BUDGET_WINDOW_S = 24 * 3600
OPERATOR_KINDS = frozenset({"pipeline_alert", "adoption_digest"})  # never limited
# "A new assistant was connected to your account". No pool shared with other
# people: whoever fills one could silence the notice of a break-in. Only the
# same address is limited, after it has already been told several times.
# (Sign-in itself is Google's; the app sends no sign-in mail.)
SECURITY_KINDS = frozenset({"oauth_grant_notice"})
# Notices about a person's data: mail waiting for approval, a lost Google
# connection, the end of a trial. A pool of their own, so other mails never
# use it up.
ACCOUNT_KINDS = frozenset({"inbound_quarantine", "lifecycle_reauth", "trial_ended"})
# (when, pool) per recipient handed to the relay; a security notice's pool is a
# digest of the address, never the address
_sent_at: deque[tuple[float, str]] = deque()
_budget_refused = 0  # since the process started


def daily_budget() -> int:
    raw = os.environ.get(BUDGET_ENV, "").strip()
    return int(raw) if raw.isascii() and raw.isdigit() else DEFAULT_DAILY_BUDGET


def _pools(kind: str, recipients: list[str]) -> list[str]:
    """The pool each recipient of this mail counts in."""
    if kind in SECURITY_KINDS:
        return [
            "to:" + hashlib.sha256(parseaddr(r)[1].lower().encode()).hexdigest() for r in recipients
        ]
    if kind in OPERATOR_KINDS:
        return ["operator"] * len(recipients)
    return ["account" if kind in ACCOUNT_KINDS else "general"] * len(recipients)


def _pool_cap(pool: str) -> int | None:
    if pool == "operator" or not daily_budget():
        return None
    if pool.startswith("to:"):
        return SECURITY_PER_RECIPIENT
    return ACCOUNT_BUDGET if pool == "account" else daily_budget()


def _used() -> Counter[str]:
    oldest = time.monotonic() - BUDGET_WINDOW_S
    while _sent_at and _sent_at[0][0] <= oldest:
        _sent_at.popleft()
    return Counter(pool for _t, pool in _sent_at)


def _over_budget(pools: list[str]) -> bool:
    used = _used()
    for pool, wanted in Counter(pools).items():
        cap = _pool_cap(pool)
        if cap is not None and used[pool] + wanted > cap:
            return True
    return False


def security_notice_capped(address: str) -> bool:
    """This address already got its day's ``SECURITY_KINDS`` notices."""
    return _over_budget(_pools(next(iter(SECURITY_KINDS)), [address]))


def budget_status() -> dict:
    """Operator readiness: counts, and ``code`` while a shared pool is used up.

    Mails the relay accepted in the last 24 h, counted in THIS process only:
    every restart and deploy starts at zero, so the numbers are a lower bound."""
    used, cap = _used(), daily_budget()
    full = bool(cap) and (used["general"] >= cap or used["account"] >= ACCOUNT_BUDGET)
    return {
        "counted_since": "process_start",
        "sent_24h": sum(used.values()),
        "general_24h": used["general"],
        "budget": cap,
        "account_24h": used["account"],
        "account_budget": ACCOUNT_BUDGET,
        "refused": _budget_refused,
        "code": BUDGET_CODE if full else None,
    }


def reset_budget() -> None:
    """Forget the counts (tests)."""
    global _budget_refused
    _sent_at.clear()
    _budget_refused = 0


@dataclass(frozen=True)
class MailConfig:
    host: str
    port: int
    user: str
    password: str
    mail_from: str
    reply_to: str
    use_ssl: bool


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def load_config() -> MailConfig | None:
    """Return the SMTP config, or None when sending is not configured."""
    host = _env("SMTP_HOST")
    mail_from = _env("MAIL_FROM")
    if not host or not mail_from:
        return None
    raw_port = _env("SMTP_PORT")
    try:
        port = int(raw_port) if raw_port else DEFAULT_SMTP_PORT
    except ValueError:
        logger.warning("Mail disabled: SMTP_PORT is not a number")
        return None
    if not 0 < port < 65536:
        logger.warning("Mail disabled: SMTP_PORT is out of range")
        return None
    use_ssl = _env("SMTP_SSL").lower() in {"1", "true", "yes"} or port == 465
    return MailConfig(
        host=host,
        port=port,
        user=_env("SMTP_USER"),
        password=os.environ.get("SMTP_PASSWORD") or "",
        mail_from=mail_from,
        reply_to=_env("MAIL_REPLY_TO"),
        use_ssl=use_ssl,
    )


def is_configured() -> bool:
    """True when SMTP_HOST and MAIL_FROM are set (a send can be attempted)."""
    return load_config() is not None


@dataclass(frozen=True)
class MailSender:
    """From + Reply-To of one mail, picked by the recipient's language."""

    mail_from: str
    reply_to: str
    lang: str


def sender_for(lang: str | None) -> MailSender:
    """THE sender of a user-facing mail in ``lang`` (maintainer request
    2026-12-05): ``sk`` = Zdravomat (``MAIL_FROM_SK`` / ``MAIL_REPLY_TO_SK``,
    each falling back to ``MAIL_FROM`` / ``MAIL_REPLY_TO``), anything else =
    Oncofiles (``MAIL_FROM`` / ``MAIL_REPLY_TO``). Operator mails (alerts,
    onboarding notes) pass no sender and keep the default."""
    if (lang or "").strip().lower() == "sk":
        return MailSender(
            mail_from=_env("MAIL_FROM_SK") or _env("MAIL_FROM"),
            reply_to=_env("MAIL_REPLY_TO_SK") or _env("MAIL_REPLY_TO"),
            lang="sk",
        )
    return MailSender(mail_from=_env("MAIL_FROM"), reply_to=_env("MAIL_REPLY_TO"), lang="en")


def admin_recipients() -> list[str]:
    """Addresses from ``NOTIFY_TO_EMAIL`` (comma-separated), possibly empty."""
    return [a.strip() for a in _env("NOTIFY_TO_EMAIL").split(",") if a.strip()]


def _valid_address(value: str) -> bool:
    if not value or "\r" in value or "\n" in value:
        return False
    _name, addr = parseaddr(value)
    return "@" in addr and " " not in addr


def _one_line(value: str, limit: int = 200) -> str:
    """Collapse control characters so a caller value can never add a header."""
    cleaned = "".join(ch if ch.isprintable() else " " for ch in value)
    return " ".join(cleaned.split())[:limit]


_HEADER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,62}$")
_RESERVED_HEADERS = frozenset(
    {
        "from",
        "to",
        "cc",
        "bcc",
        "subject",
        "date",
        "message-id",
        "reply-to",
        "x-mailin-tag",
        "content-type",
        "content-transfer-encoding",
        "mime-version",
    }
)


def _extra_headers(headers: dict[str, str] | None) -> list[tuple[str, str]] | None:
    """Validated extra headers, or None when any of them is not allowed."""
    out: list[tuple[str, str]] = []
    for name, value in (headers or {}).items():
        if not isinstance(name, str) or not _HEADER_NAME.match(name):
            return None
        if name.lower() in _RESERVED_HEADERS or not isinstance(value, str):
            return None
        out.append((name, _one_line(value, 200)))
    return out


def _ref(message_id: str) -> str:
    return hashlib.sha256(message_id.encode()).hexdigest()[:12]


def _error_code(exc: BaseException) -> str:
    """Exception class plus SMTP reply code; never the message (it may hold addresses)."""
    code = getattr(exc, "smtp_code", None)
    return f"{type(exc).__name__}:{code}" if code else type(exc).__name__


def _deliver(cfg: MailConfig, msg: EmailMessage, recipients: list[str]) -> None:
    """Blocking SMTP exchange; runs in a worker thread."""
    context = ssl.create_default_context()
    if cfg.use_ssl:
        smtp: smtplib.SMTP = smtplib.SMTP_SSL(
            cfg.host, cfg.port, timeout=SMTP_TIMEOUT_S, context=context
        )
    else:
        smtp = smtplib.SMTP(cfg.host, cfg.port, timeout=SMTP_TIMEOUT_S)
    with smtp:
        if not cfg.use_ssl:
            smtp.ehlo()
            smtp.starttls(context=context)
            smtp.ehlo()
        if cfg.user:
            smtp.login(cfg.user, cfg.password)
        smtp.send_message(msg, to_addrs=recipients)


async def send_mail(
    to: list[str],
    subject: str,
    text: str,
    *,
    html: str | None = None,
    reply_to: str | None = None,
    tags: list[str] | None = None,
    headers: dict[str, str] | None = None,
    sender: MailSender | None = None,
) -> bool:
    """Send one message; True when the relay accepted it.

    Never raises: a missing config, a bad address or an SMTP failure returns
    False and logs one WARNING without addresses or content. ``tags[0]`` is
    the kind used in the log line; all tags go into ``X-Mailin-Tag``.
    ``headers`` adds extra headers (e.g. ``Auto-Submitted: auto-replied`` for
    an automatic reply, RFC 3834): names must be plain header tokens and may
    not replace a header this function sets; values are collapsed to one line.
    A rejected header refuses the whole send (False, one WARNING).
    ``sender`` (from :func:`sender_for`) replaces the configured From and the
    default Reply-To; an explicit ``reply_to`` still wins.
    """
    kind = _one_line(tags[0], 40) if tags else "mail"
    cfg = load_config()
    if cfg is None:
        missing = [n for n in ("SMTP_HOST", "MAIL_FROM") if not _env(n)]
        logger.warning(
            "Mail not sent (kind=%s): outgoing mail not configured (missing %s)",
            kind,
            ", ".join(missing) or "valid SMTP_PORT",
        )
        return False
    recipients = [a.strip() for a in to if a and a.strip()]
    mail_from = (sender.mail_from if sender is not None else "") or cfg.mail_from
    default_reply = sender.reply_to if sender is not None else cfg.reply_to
    reply = reply_to if reply_to is not None else default_reply
    if (
        not recipients
        or not all(_valid_address(a) for a in recipients)
        or not _valid_address(mail_from)
        or (reply and not _valid_address(reply))
    ):
        logger.warning(
            "Mail not sent (kind=%s): invalid address in from/to/reply-to (%d recipient(s))",
            kind,
            len(recipients),
        )
        return False

    extra = _extra_headers(headers)
    if extra is None:
        logger.warning("Mail not sent (kind=%s): invalid extra header", kind)
        return False

    msg = EmailMessage()
    msg["From"] = mail_from
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = _one_line(subject, 250)
    msg["Date"] = formatdate(localtime=False, usegmt=True)
    domain = parseaddr(mail_from)[1].rpartition("@")[2] or None
    msg["Message-ID"] = make_msgid(domain=domain)
    if reply:
        msg["Reply-To"] = reply
    if tags:
        msg["X-Mailin-Tag"] = ", ".join(_one_line(t, 40) for t in tags if t)
    for name, value in extra:
        msg[name] = value
    msg.set_content(text)
    if html is not None:
        msg.add_alternative(html, subtype="html")

    ref = _ref(msg["Message-ID"])
    pools = _pools(kind, recipients)
    if _over_budget(pools):
        global _budget_refused
        _budget_refused += 1
        logger.warning("Mail not sent (kind=%s): %s", kind, BUDGET_CODE)
        return False
    # taken before the send (two at once cannot both take the last place) and
    # given back when it fails: retries during an outage use nothing up
    places = [(time.monotonic(), pool) for pool in pools]
    _sent_at.extend(places)
    try:
        await asyncio.to_thread(_deliver, cfg, msg, recipients)
    except Exception as exc:  # noqa: BLE001 - every failure is reported, never raised
        for place in places:
            with contextlib.suppress(ValueError):
                _sent_at.remove(place)
        logger.warning(
            "Mail not sent (kind=%s ref=%s recipients=%d): %s",
            kind,
            ref,
            len(recipients),
            _error_code(exc),
        )
        return False
    logger.info("Mail sent (kind=%s ref=%s recipients=%d)", kind, ref, len(recipients))
    return True

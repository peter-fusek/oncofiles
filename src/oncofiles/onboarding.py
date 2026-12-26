"""One "next step" model per patient (#1172): the dashboard checklist, the
lifecycle e-mails (#1136) and the adoption funnel (#709) read the same steps.

``state(db, patient_id)`` derives every step from data the server already
keeps (never from a client beacon) and returns codes, flags and first
instants only: no id, name, address, file name or value.

Required steps, in order (``STEPS``):

* ``signed_in``: the caregiver signed in to the dashboard. ``viewer_signed_in``
  (the dashboard route, which answers only the patient's own caregiver) makes it
  done; otherwise the first dashboard session counter (#709 ``usage_daily``
  ``session``), the wizard consent of a signed-in non-admin (#857) or a
  trial's ``signed_in_at`` (#950).
* ``documents_in``: at least one document from any path: a live ``documents``
  row (curated mirror, legacy, Drive-only or a trial's held file), a file
  uploaded or filed by e-mail (#709 counters ``upload_file`` /
  ``inbound_mail_filed``), or a file waiting in the curated inbox (the curated
  probe's in-memory snapshot). Also reports ``drive_connected``.
* ``first_ready``: at least one document is ready (``document_stage``: text
  read, standard name, filed, nothing to look at; a trial's held file once the
  holding reader read it). ``first_at`` is the earliest such document's
  ``created_at`` (for a held file its ``extracted_at``), a lower bound of when
  it became ready: no row records that moment.
* ``ai_connected``: the first OAuth MCP call for the patient (agent ``auto``,
  auth ``oauth``). ``ai_clients`` lists the ``client_kind`` codes seen
  (claude | chatgpt | loopback | other), ``ai_clients_since`` their first
  instants.
* ``first_question``: the first chat turn (dashboard or Signal, never the
  scorecard), or the first OAuth MCP call that is not a setup call
  (``SETUP_TOOLS``: identity, patient choice, status polls).

``ai_connected`` is optional too for a caller who has the dashboard chat
(``state(..., chat_available=True)``).

Optional steps (``OPTIONAL_STEPS``) are reported with ``optional: true`` and
never counted nor offered as ``next``: ``signal_connected`` (an active Signal
binding, #1032) and ``source_connected`` (#1318: a Gmail label or at least one
calendar is chosen as a data source right now, #1316 / #1317; ``sources`` lists
the codes ``gmail`` / ``calendar``, ``first_at`` is the earliest of their
instants; choosing none makes it not done again). TODO(#1172):
``family_shared`` once sharing exists (#654) and
``language_set`` once the language preference is a choice of its own (today
``patients.preferred_lang`` is set for every new patient at creation).

All reads run one after another (one DB connection) and are bounded; see
``database/_onboarding_state.py``.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

from oncofiles.database._onboarding_state import SETUP_TOOLS  # noqa: F401 - re-export

logger = logging.getLogger(__name__)

STEPS = ("signed_in", "documents_in", "first_ready", "ai_connected", "first_question")
OPTIONAL_STEPS = ("signal_connected", "source_connected")
# Data sources a caregiver can choose in the dashboard card (#1318).
SOURCE_CODES = ("gmail", "calendar")
# Client kinds an OAuth call can carry (#709 ``persistent_oauth.client_kind_for_redirects``).
AI_CLIENT_KINDS = ("claude", "chatgpt", "loopback", "other")
# Documents read per page while looking for the first ready one.
DOCUMENT_PAGE = 200


def _iso(value) -> str | None:
    """``2027-03-04T05:06:07Z`` from any stored instant, else None."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip().replace(" ", "T", 1)
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _earliest(*values) -> str | None:
    found = [v for v in (_iso(x) for x in values) if v]
    return min(found) if found else None


def _inbox_entries(patient_id: str) -> list[dict]:
    """The curated probe's in-memory inbox snapshot of this patient ([] if none)."""
    try:
        from oncofiles.tools.curated import inbox_snapshot

        return inbox_snapshot(patient_id)
    except Exception:  # noqa: BLE001 - no snapshot is no evidence
        return []


def _holding_ready_at(structured_metadata) -> tuple[bool, str | None]:
    """A trial's held file: read by the holding reader? (#950 ``extract == done``)."""
    try:
        meta = json.loads(structured_metadata) if structured_metadata else {}
    except (TypeError, ValueError):
        return False, None
    holding = meta.get("holding") if isinstance(meta, dict) else None
    if not isinstance(holding, dict) or holding.get("extract") != "done":
        return False, None
    return True, _iso(holding.get("extracted_at"))


async def _first_ready_at(db, patient_id: str) -> tuple[bool, str | None]:
    """Is any document ready, and the earliest instant among the ready ones of
    the first page that has one (pages oldest first, at most the document query
    ceiling)."""
    from oncofiles import document_stage
    from oncofiles.config import DOC_QUERY_LIMIT
    from oncofiles.tools.hygiene import _is_extractable

    after: tuple[str, int] | None = None
    seen = 0
    while seen < DOC_QUERY_LIMIT:
        rows = await db.onboarding_document_page(
            patient_id=patient_id, after=after, limit=DOCUMENT_PAGE
        )
        if not rows:
            return False, None
        ready_at: list[str] = []
        found = False
        for r in rows:
            file_id = r.get("file_id") or ""
            if file_id.startswith("holding:"):
                ok, at = _holding_ready_at(r.get("structured_metadata"))
            else:
                stage = document_stage.describe(
                    filename=r.get("filename"),
                    file_id=file_id,
                    structured_metadata=r.get("structured_metadata"),
                    patient_id=patient_id,
                    has_text=bool(r.get("has_text")),
                    extractable=_is_extractable(r.get("mime_type")),
                    gdrive_id=r.get("gdrive_id"),
                    sync_state=r.get("sync_state"),
                    outside_folder=bool(r.get("gdrive_parent_outside_root")),
                    has_date=r.get("document_date") is not None,
                    mime_type=r.get("mime_type"),
                )
                ok, at = stage["ready"], _iso(r.get("created_at"))
            if ok:
                found = True
                if at:
                    ready_at.append(at)
        if found:
            return True, (min(ready_at) if ready_at else None)
        seen += len(rows)
        if len(rows) < DOCUMENT_PAGE:
            return False, None
        last = rows[-1]
        after = (str(last.get("created_at") or ""), int(last["id"]))
    return False, None


def _step(
    code: str, done: bool, first_at: str | None, *, optional: bool | None = None, **extra
) -> dict:
    return {
        "code": code,
        "done": bool(done),
        "first_at": first_at if done else None,
        "optional": code in OPTIONAL_STEPS if optional is None else optional,
        **extra,
    }


async def state(
    db, patient_id: str, *, viewer_signed_in: bool = False, chat_available: bool = False
) -> dict:
    """``{steps: [{code, done, first_at, optional, …}], next, done_count, total}``.

    ``chat_available``: the caller has the dashboard chat, so an AI assistant is
    an extra: ``ai_connected`` is then optional (unslop U-037).
    ``next`` is the first required step not done (None when all are);
    ``done_count`` / ``total`` count the required steps only. Extra keys:
    ``documents_in.drive_connected``, ``ai_connected.ai_clients`` (codes),
    ``ai_connected.ai_clients_since`` (code -> first instant) and
    ``source_connected.sources`` (codes).
    """
    inst = await db.onboarding_instants(patient_id=patient_id)
    clients = await db.onboarding_oauth_clients(patient_id=patient_id)

    session_any = _earliest(inst.get("session_at"), inst.get("wizard_at"))
    signed_at = _earliest(session_any, inst.get("trial_signed_in_at"))
    signed_done = viewer_signed_in or signed_at is not None

    inbox = _inbox_entries(patient_id)
    inbox_at = _earliest(*(e.get("modified") for e in inbox)) if inbox else None
    docs_at = _earliest(inst.get("first_document_at"), inst.get("first_delivery_at"), inbox_at)
    docs_done = docs_at is not None or bool(inbox)

    ready_done, ready_at = (False, None)
    if inst.get("first_document_at"):
        ready_done, ready_at = await _first_ready_at(db, patient_id)

    oauth_at = _iso(inst.get("first_oauth_at"))
    question_at = _earliest(inst.get("first_chat_at"), inst.get("first_oauth_question_at"))
    signal_at = _iso(inst.get("signal_at"))
    source_at = {
        code: _iso(inst.get(f"{code}_source_at"))
        for code in SOURCE_CODES
        if _iso(inst.get(f"{code}_source_at"))
    }

    kinds = {k: _iso(v) for k, v in clients.items() if k in AI_CLIENT_KINDS}
    steps = [
        _step("signed_in", signed_done, signed_at),
        _step(
            "documents_in",
            docs_done,
            docs_at,
            drive_connected=bool(inst.get("drive_connected")),
        ),
        _step("first_ready", ready_done, ready_at),
        _step(
            "ai_connected",
            oauth_at is not None,
            oauth_at,
            optional=chat_available,
            ai_clients=list(kinds),
            ai_clients_since={k: v for k, v in kinds.items() if v},
        ),
        _step("first_question", question_at is not None, question_at),
        _step("signal_connected", signal_at is not None, signal_at),
        _step(
            "source_connected",
            bool(source_at),
            _earliest(*source_at.values()),
            sources=list(source_at),
        ),
    ]
    required = [s for s in steps if not s["optional"]]
    pending = [s["code"] for s in required if not s["done"]]
    return {
        "steps": steps,
        "next": pending[0] if pending else None,
        "done_count": len(required) - len(pending),
        "total": len(required),
    }


async def next_step(db, patient_id: str, *, chat_available: bool = False) -> str | None:
    """The patient's next undone step code for an e-mail (#1136), or None.
    Never raises: a mail goes out without the line rather than not at all."""
    try:
        return (await state(db, patient_id, chat_available=chat_available))["next"]
    except Exception as exc:  # noqa: BLE001
        logger.warning("onboarding: next step unavailable (%s)", type(exc).__name__)
        return None

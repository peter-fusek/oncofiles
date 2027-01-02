"""Health facts tools: save, preview, summarise, retract (#1560, epic #1552).

* ``health_facts_preview`` (read-only): the same tidy (``chat_tidy``) and
  dedupe (``chat_store.preview``) as a save, storing nothing.
* ``health_facts_save`` (no hints: the client asks before it runs): at most
  ``MAX_ITEMS`` items, idempotent per grant, one receipt per item.
* ``health_record_summary`` (read-only): sections of compact rows within a
  size budget, printed values before said ones.
* ``health_facts_retract`` (destructive): only unconfirmed statements an
  assistant of the same owner wrote; caps per call and per day.

Rules (gating, the owner-only resolver, the envelope, the budget) live in
``oncofiles.health_facts``. Every tool resolves its record ONLY through
``health_facts.resolve_record`` (AST lock): never the stored patient
selection, never an admin bypass, never the static operator bearer.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Literal

from fastmcp import Context
from pydantic import BaseModel, ConfigDict, Field

from oncofiles import admin_events, chat_split, chat_store, chat_tidy
from oncofiles import health_facts as hf
from oncofiles.chat import clock
from oncofiles.chat_store import ChatStoreError, TidyItem
from oncofiles.tools._helpers import _get_db

logger = logging.getLogger(__name__)

KindName = Literal[
    "lab_result", "vital_sign", "biomarker", "diagnosis", "medication", "allergy",
    "symptom", "procedure", "vaccination", "visit",
    "sick_leave", "benefit_decision", "disability_assessment", "insurance", "admin_other",
]  # fmt: skip
About = Literal["self", "cared_for", "child"]
RetractReason = Literal["wrong", "duplicate", "not_mine", "outdated"]

RECENT_VISITS = 5
PLANNED_VISITS = 5
MEDICATION_WINDOW_DAYS = 180
SYMPTOM_WINDOW_DAYS = 30
WAITING_ROWS = 15
SECTION_ROWS = 40
NAME_MAX = 80
QUOTE_MAX = 120
NAME_UNRECOGNISED = "name_unrecognised"


class HealthFactItem(BaseModel):
    """One fact the person said, in their own words."""

    model_config = ConfigDict(extra="forbid")

    external_id: str = Field(
        description="Your own id of this item (letters, digits, . _ : -; at most 64). "
        "Sending the same id again with the same content returns the earlier receipt."
    )
    kind: KindName = Field(description="What the fact is.")
    name_as_said: str = Field(
        description="The name as the person said it (e.g. the lab test or the medication)."
    )
    said_span: str = Field(
        description="The person's own words for this one fact, at most 120 characters; the "
        "value must appear in these words."
    )
    value_as_said: str | None = Field(
        default=None,
        description="The value as said, as text (e.g. '6,2' or '< 5'). A reading said as "
        "one name and several numbers, such as a blood pressure '128/82', is ONE item with "
        "the name as said; never split it yourself.",
    )
    unit_as_said: str | None = Field(
        default=None,
        description="The unit as said; leave it empty when none was said (never add one "
        "yourself: the server decides whether the unit is clear, or asks).",
    )
    when_as_said: str | None = Field(
        default=None, description="When, as the person said it (e.g. 'yesterday', 'in March')."
    )
    when_iso: str | None = Field(
        default=None,
        description="The date you resolved (YYYY-MM-DD or YYYY-MM), used only when the "
        "person's words give no date.",
    )
    dose_as_said: str | None = Field(default=None, description="A medication dose as said.")
    status: str | None = Field(
        default=None, description="A short status as said (e.g. 'stopped'), lowercase."
    )
    # administrative kinds only (#1674)
    action: Literal["started", "extended", "ended", "decided"] | None = Field(
        default=None,
        description="Only for sick_leave, benefit_decision, disability_assessment, insurance "
        "and admin_other (required there): what happened. when_* is the day it happened.",
    )
    valid_from: str | None = Field(
        default=None,
        description="Administrative kinds: first day of validity (YYYY-MM-DD). Leave it "
        "empty when the person did not say it.",
    )
    valid_until: str | None = Field(
        default=None,
        description="Administrative kinds: last day of validity (YYYY-MM-DD), or empty.",
    )
    issued_by: str | None = Field(
        default=None, description="Administrative kinds: the doctor or office, as said."
    )
    document_form: Literal["paper", "electronic"] | None = Field(
        default=None, description="Administrative kinds: how it was issued, when said."
    )


ItemsParam = Annotated[
    list[HealthFactItem],
    Field(
        description="The facts to save, at most 20, one fact per item.",
        min_length=1,
        max_length=hf.MAX_ITEMS,
    ),
]
RecordRefParam = Annotated[
    str | None,
    Field(
        description="The record (rec_…) when the account has more than one record, or the "
        "record is not the person's own. Take it from the `records` list a refusal returns, "
        "or from whoami / list_patients."
    ),
]
AboutParam = Annotated[
    About | None,
    Field(description="Whom the facts are about: self, cared_for or child (with record_ref)."),
]


def _today() -> date:
    """Today in the patient zone (one place, so tests can fix the clock)."""
    return date.fromisoformat(clock.today())


def _transport(ctx: Context) -> str:
    try:
        return ctx.request_context.lifespan_context.get("transport", "") or ""
    except Exception:  # noqa: BLE001 - a fake / missing context is "no transport"
        return ""


def _error(code: str, **extra: Any) -> str:
    return json.dumps({"error": code, **extra}, ensure_ascii=False)


def _raw(items: Any) -> list[Any]:
    out = []
    for item in items or []:
        if isinstance(item, BaseModel):
            out.append(item.model_dump(exclude_none=True))
        else:
            out.append(item)
    return out


def _check_items(items: Any) -> str | None:
    if not isinstance(items, list) or not items:
        return _error("invalid_input", param="items")
    if len(items) > hf.MAX_ITEMS:
        return _error("too_many_items", param="items")
    return None


async def _resolve(ctx: Context, *, record_ref, about, rule: str, allow_scope: bool):
    from oncofiles.record_target import Refusal

    out = await hf.resolve_record(
        _get_db(ctx),
        record_ref=record_ref,
        about=about,
        rule=rule,
        transport=_transport(ctx),
        allow_scope=allow_scope,
    )
    if isinstance(out, Refusal):
        return None, json.dumps(hf.refusal_dict(out), ensure_ascii=False)
    return out, None


async def _tidy_context(db, pid: str) -> chat_tidy.TidyContext:
    from oncofiles import patient_context

    try:
        dob = (patient_context.get_context(pid) or {}).get("date_of_birth") or None
    except Exception:  # noqa: BLE001 - no context: no known birth date
        dob = None
    rows = await db.fact_code_vocabulary()
    said = await db.fact_code_said_aliases()
    for r in rows:
        r["said_aliases"] = said.get(r["code"], [])  # #1560: words people say
    composites = await db.fact_code_composites(patient_id=pid)
    try:
        return chat_tidy.TidyContext.from_rows(
            rows, birth_date=dob, today=_today(), composites=composites
        )
    except ValueError:
        return chat_tidy.TidyContext.from_rows(rows, today=_today(), composites=composites)


def _label(lang: str) -> str:
    return chat_tidy.VERIFICATION_LABEL.get(lang, chat_tidy.VERIFICATION_LABEL_EN)


async def _tidy(
    raw: list, ctx: chat_tidy.TidyContext, record: str
) -> tuple[list[chat_tidy.TidiedItem], list[chat_tidy.Composite]]:
    """``chat_tidy.tidy_items``, then (#1582, switch ``HEALTH_FACTS_LLM_ASSIST``)
    a reading said as several numbers with no trusted composite may be split
    by the local model, a number said without a unit may get its clear
    unit, and a name no code matches may get one offered code (#1560). A fuzzy
    ("proposed") code match is held back: never saved, returned
    as needs_info ``name_unrecognised`` with the proposed code so the assistant
    can ask the person. A name no code matches comes back with the codes it
    may mean (``candidates``, vocabulary data), for the assistant to choose
    from or to ask about. Returns the results and the model composites that
    passed the validation (to learn on save)."""
    out = chat_tidy.tidy_items(raw, ctx)
    learned: list[chat_tidy.Composite] = []
    if chat_split.enabled():
        with chat_split.assist_turn(record) as turn:
            out, learned = await _model_assist(raw, out, ctx, turn)
    for t in out:
        if t.outcome == chat_tidy.OUTCOME_TIDIED and (
            "label_fuzzy" in t.flags
            or (t.code_status == "proposed" and not _MODEL_FLAGS.intersection(t.flags))
        ):
            t.proposed_code = t.code  # type: ignore[attr-defined]
            t.outcome, t.reason, t.field = chat_tidy.OUTCOME_NEEDS_INFO, NAME_UNRECOGNISED, "name"
        elif (
            t.outcome == chat_tidy.OUTCOME_NEEDS_INFO
            and t.reason == NAME_UNRECOGNISED
            and t.field == "name_as_said"
            and t.item_index is not None
            and (q := chat_tidy.code_question(raw[t.item_index])) is not None
        ):
            rows = chat_split.name_candidates(ctx.vocab, q["name_as_said"], q["unit_for_code"])
            t.candidates = [chat_split.candidate_view(r) for r in rows]  # type: ignore[attr-defined]
    return out, learned


# a "proposed" code the local model chose and the tidy validated: kept
_MODEL_FLAGS = frozenset({"split_by_model", "code_by_model"})


async def _model_assist(
    raw: list,
    out: list[chat_tidy.TidiedItem],
    ctx: chat_tidy.TidyContext,
    turn: chat_split.AssistTurn,
) -> tuple[list[chat_tidy.TidiedItem], list[chat_tidy.Composite]]:
    """Switch ``HEALTH_FACTS_LLM_ASSIST`` (#1582): at most ONE local-model call
    per refused item (``chat_split``), as many as ``turn`` still has
    (``chat_split.assist_turn``). A reading the tidy could not split gets its parts (and, with no
    unit said, their units) proposed; a number said without a unit gets its
    unit proposed. The tidy then decides deterministically (codes offered,
    one per number, unit rules, ``unit_is_clear``, plausible range, numbers in
    the person's words). Parts that fail only for a missing unit come back as
    needs_info: the assistant asks the person. Returns the results and the
    model composites that passed (to learn on save)."""
    by_index: dict[int, list[chat_tidy.TidiedItem]] = {}
    for t in out:
        by_index.setdefault(t.item_index, []).append(t)
    learned: list[chat_tidy.Composite] = []
    not_learned = units_inferred = codes_named = 0
    for i, item in enumerate(raw):
        results = by_index.get(i) or []
        if len(results) != 1 or results[0].outcome != chat_tidy.OUTCOME_NEEDS_INFO:
            continue
        reason = results[0].reason
        cand = chat_tidy.split_candidate(item) if reason in chat_tidy.SPLIT_REASONS else None
        if cand is not None:
            clean, (sep, tokens, trailing) = cand
            unit = clean.get("unit_as_said") or trailing or None
            trusted = ctx.composite_for(clean["name_as_said"])
            if trusted is not None:
                # a trusted row split it, but a number had no unit
                if unit:
                    continue
                if not turn.take():
                    break
                units = await chat_split.infer_units(
                    clean["name_as_said"], clean["value_as_said"], list(trusted.components)
                )
                parts = chat_tidy.tidy_split(item, trusted, ctx, units=units)
                comp = None
            else:
                if not turn.take():
                    break
                comp, units = await chat_split.propose(
                    clean["name_as_said"], clean["value_as_said"], unit, sep, len(tokens),
                    ctx.vocab,
                )  # fmt: skip
                if comp is None:
                    continue
                parts = chat_tidy.tidy_split(item, comp, ctx, units=units)
            if not parts:
                continue
            for p in parts:
                p.item_index = i
                if comp is not None:
                    # keeps composite_key: a learned model row is confirmed by
                    # a person through this statement (#1582); not a reuse
                    p.code_status = "proposed"
                    p.flags.append("split_by_model")
            if all(p.outcome == chat_tidy.OUTCOME_TIDIED for p in parts):
                by_index[i] = parts
                units_inferred += sum(p.unit_source == "inferred" for p in parts)
                if comp is None:
                    continue
                if not chat_split.learnable(comp):
                    # the name is free text, not vocabulary: used for this save only
                    not_learned += 1
                    for p in parts:
                        p.flags.append("not_learned")
                        p.composite_key = p.composite_components = None  # no row
                elif comp not in learned:
                    learned.append(comp)
            elif all(p.reason == "unit_missing" for p in parts):
                by_index[i] = parts
            continue
        if reason == NAME_UNRECOGNISED and results[0].field == "name_as_said":
            # #1560: a name no code matches; the model may name ONE offered code
            q = chat_tidy.code_question(item)
            if q is None:
                continue
            if not turn.take():
                break
            row = await chat_split.propose_code(
                q["name_as_said"], q["value_as_said"], q["unit_for_code"], ctx.vocab
            )
            t = chat_tidy.tidy_with_code(item, row, ctx) if row is not None else None
            if t is not None and t.outcome == chat_tidy.OUTCOME_TIDIED:
                t.item_index = i
                t.code_status = "proposed"
                t.flags.append("code_by_model")
                by_index[i] = [t]
                codes_named += 1
            continue
        if reason != "unit_missing":
            continue
        row = chat_tidy.unit_question(item, ctx)
        if row is None:
            continue
        if not turn.take():
            break
        units = await chat_split.infer_units(item["name_as_said"], item["value_as_said"], [row])
        again = chat_tidy.tidy_item_parts(item, ctx, units=units)
        if len(again) == 1 and again[0].outcome == chat_tidy.OUTCOME_TIDIED:
            again[0].item_index = i
            by_index[i] = again
            units_inferred += 1
    logger.info(
        "health_facts_assist: calls=%d learnable=%d not_learned=%d units_inferred=%d "
        "codes_named=%d",
        turn.calls, len(learned), not_learned, units_inferred, codes_named,
    )  # fmt: skip
    return [t for i in sorted(by_index) for t in by_index[i]], learned


async def _learn(db, tidied: list[chat_tidy.TidiedItem], learned: list) -> None:
    """On save (#1582): store model composites that passed the validation, and
    count one ``uses`` for each learned composite that split again (a trusted
    row; a model split learns instead). Never ``confirmations``: only a
    person's confirmation of a derived fact counts one
    (``db.set_composite_confirmation``)."""
    try:
        for c in learned:
            await db.learn_fact_code_composite(
                name_key=c.name_key,
                components=[r["code"] for r in c.components],
                separator=c.separator,
                source=chat_split.SOURCE_LLM,
                model=chat_split.model_alias(),
            )
        reused = {
            t.composite_key
            for t in tidied
            if t.composite_key
            and t.outcome == chat_tidy.OUTCOME_TIDIED
            and "split_by_model" not in t.flags
        }
        for key in sorted(reused):
            await db.note_fact_code_composite_use(name_key=key)
    except Exception as exc:  # noqa: BLE001 - learning never changes a receipt
        logger.warning("health_facts_split: learn_failed type=%s", type(exc).__name__)


async def _in_chunks(store_items: list, call) -> dict[str, Any]:
    """``call`` over the store items in chunks of the store's per-call cap (a
    split reading of #1582 turns one item into several), results joined in
    order. A ``ChatStoreError`` index is made relative to the whole list."""
    results: list = []
    size = chat_store.MAX_ITEMS_PER_CALL
    for start in range(0, len(store_items), size):
        chunk = [s for _, s in store_items[start : start + size]]
        try:
            out = await call(chunk)
        except ChatStoreError as exc:
            if exc.index is not None:
                exc.index += start
            raise
        results.extend(out["results"])
    return {"results": results}


def _store_item(t: chat_tidy.TidiedItem) -> TidyItem | None:
    data = t.to_store_item()
    return TidyItem(**data) if data is not None else None


def _base_receipt(index: int, t: chat_tidy.TidiedItem, lang: str) -> dict[str, Any]:
    value = t.value_num if t.value_num is not None else hf.clean_text(t.value_text)
    out: dict[str, Any] = {
        # the input item's position (a split reading gives several receipts, #1582)
        "index": t.item_index if t.item_index is not None else index,
        "external_id": hf.clean_text(t.external_id),
        "kind": t.kind,
    }
    if t.outcome != chat_tidy.OUTCOME_TIDIED:
        out["outcome"] = t.outcome
        out["reason"] = t.reason
        if t.field:
            out["field"] = t.field
        if t.outcome == chat_tidy.OUTCOME_NEEDS_INFO:
            out["needs_info"] = t.reason
        if getattr(t, "proposed_code", None):
            out["proposed_code"] = t.proposed_code
        if getattr(t, "candidates", None):
            out["candidates"] = t.candidates
        if hint := hf.item_hint(t.reason, t.field, bool(out.get("candidates"))):
            out["hint"] = hint
        return out
    out.update(
        {
            "code": t.code,
            "code_status": t.code_status,
            "value": value,
            "comparator": t.value_comparator,
            "unit": t.unit_canonical,
            "date": t.effective_date,
            "date_precision": t.date_precision,
            "date_source": t.date_source,
            "flags": list(t.flags),
            "verification_label": _label(lang),
        }
    )
    return out


async def _printed_source(db, pid: str, record_id: int | None) -> dict[str, Any] | None:
    """The printed value a said one differs from: its document and page."""
    from oncofiles import source_refs

    if not record_id:
        return None
    row = await db.chat_printed_source(patient_id=pid, record_id=int(record_id))
    if row is None:
        return None
    url = source_refs.dashboard_url(row["source_document_id"], row.get("page_number"))
    return {
        "document_id": row["source_document_id"],
        "page": row.get("page_number"),
        "url": url if hf.allowed_url(url) else None,
    }


def _chat_source_ref(statement_id: str | None) -> dict[str, Any]:
    from oncofiles import source_refs

    return {
        "source_kind": "chat",
        "statement_id": statement_id,
        "url": source_refs.DASHBOARD_URL,
    }


def _count_channels(receipts: list[dict], client_kind: str) -> None:
    """#1556: item outcomes by client kind (counts only, never raises)."""
    try:
        from oncofiles import ai_channels

        for r in receipts:
            outcome = r.get("outcome")
            signal = (
                "health_fact_stored" if outcome in ("stored", "duplicate", "replayed")
                else "health_fact_needs_info" if outcome == "needs_info"
                else "health_fact_refused"
            )  # fmt: skip
            ai_channels.record(signal, client_kind)
    except Exception:  # noqa: BLE001 - telemetry never changes an answer
        pass


async def _admin_receipts(
    db, resolved, raw: list, *, grant: str | None, client_kind: str, agent: str, dry_run: bool
) -> tuple[list[dict], list[int]]:
    """Receipts of the administrative items (#1674) and the positions of the
    others. Each item stands alone: a refused one stops no other."""
    positions = [i for i, item in enumerate(raw) if not admin_events.is_admin_item(item)]
    receipts: list[dict] = []
    if len(positions) == len(raw):
        return receipts, positions
    pid = resolved.patient_id
    ctx = await _tidy_context(db, pid)
    for i, item in enumerate(raw):
        if not admin_events.is_admin_item(item):
            continue
        t = admin_events.tidy(item, ctx)
        ext = item.get("external_id")
        out: dict[str, Any] = {
            "index": i, "kind": item["kind"],
            "external_id": hf.clean_text(ext, 64) if isinstance(ext, str) else None,
        }  # fmt: skip
        receipts.append(out)
        if t.value is None:
            out.update(outcome=t.outcome, reason=t.reason)
            if t.field:
                out["field"] = t.field
            if t.outcome == chat_tidy.OUTCOME_NEEDS_INFO:
                out["needs_info"] = t.reason
            if hint := hf.item_hint(t.reason, t.field):
                out["hint"] = hint
            continue
        result, row = await admin_events.save(
            db, patient_id=pid, value=t.value, grant_key_hash=grant, client_kind=client_kind,
            created_by=agent, dry_run=dry_run,
        )  # fmt: skip
        if result in ("external_id_reused", "daily_limit"):
            out.update(outcome=chat_tidy.OUTCOME_INVALID, reason=result)
            continue
        out["outcome"] = result
        out.update({k: t.value[k] for k in ("action", *admin_events.DATE_FIELDS)})
        out["date_sources"] = t.value["date_sources"]
        out["verification_label"] = _label(resolved.lang)
        if row is not None:
            out["statement_id"] = row["event_uuid"]
            out["source_ref"] = _chat_source_ref(row["event_uuid"])
    if not dry_run:
        # what the record knows now, so a missing date is asked in this conversation
        state = {
            e: p for p in await admin_events.current(db, pid, _today()) for e in p["event_ids"]
        }
        for r in receipts:
            if (p := state.get(r.get("statement_id"))) is None:
                continue
            r["now"] = {k: p[k] for k in ("state", "valid_from", "valid_until")}
            if p["missing"]:
                r["missing"], r["hint"] = p["missing"], admin_events.MISSING_HINT
    return receipts, positions


def _merge(admin: list[dict], rest: list[dict], positions: list[int]) -> list[dict]:
    """All receipts in the order of the items sent."""
    for r in rest:
        r["index"] = positions[r["index"]]
    return sorted([*admin, *rest], key=lambda r: r["index"])


# ── preview ────────────────────────────────────────────────────────────────


async def health_facts_preview(
    ctx: Context,
    items: ItemsParam,
    record_ref: RecordRefParam = None,
    about: AboutParam = None,
) -> str:
    """Use this to check, before saving, how health information the person shared in
    this conversation would be kept: each item comes back tidied (code, canonical unit,
    date) with would_save, its outcome and any needs_info question to ask the person.
    Stores nothing. Same items and record rules as health_facts_save (a reading such as
    128/82 is ONE item with the name as said)."""
    if refusal := hf.call_refusal():
        return _error(refusal)
    resolved, err = await _resolve(
        ctx, record_ref=record_ref, about=about, rule=hf.WRITE_RULE, allow_scope=True
    )
    if err:
        return err
    raw = _raw(items)
    if bad := _check_items(raw):
        return bad
    db = _get_db(ctx)
    grant = None
    if resolved.owner:
        try:
            grant = hf.grant_key_hash(resolved.auth_method)
        except ChatStoreError:
            grant = None
    admin, positions = await _admin_receipts(
        db, resolved, raw, grant=grant, client_kind="other", agent="", dry_run=True
    )
    raw = [raw[i] for i in positions]
    tidied, learned = await _tidy(
        raw, await _tidy_context(db, resolved.patient_id), resolved.patient_id
    )
    receipts = [_base_receipt(i, t, resolved.lang) for i, t in enumerate(tidied)]
    store_items = [(i, _store_item(t)) for i, t in enumerate(tidied)]
    store_items = [(i, s) for i, s in store_items if s is not None]
    if store_items:
        try:
            out = await _in_chunks(
                store_items,
                lambda chunk: chat_store.preview(
                    db,
                    patient_id=resolved.patient_id,
                    items=chunk,
                    grant_key_hash=grant,
                ),
            )
        except ChatStoreError as exc:
            return _error(exc.code)
        for (i, _), res in zip(store_items, out["results"], strict=True):
            r = receipts[i]
            r["outcome"] = res["result"]
            r["dedupe"] = res.get("dedupe")
            if res.get("error"):
                r["reason"] = res["error"]
                if res.get("field"):
                    r["field"] = res["field"]
            if res.get("statement_id"):
                r["statement_id"] = res["statement_id"]
            r["document_relation"] = res.get("document_relation")
            if res.get("document_relation") == chat_store.DIFFERS_FROM_DOCUMENT:
                r["printed_source"] = await _printed_source(
                    db, resolved.patient_id, res.get("document_record_id")
                )
    receipts = _merge(admin, receipts, positions)
    for r in receipts:
        r["would_save"] = r.get("outcome") == "would_store"
    data = {"items": receipts, "link_template": hf.link_template()}
    if guidance := hf.guidance(receipts):
        data["guidance"] = guidance
    return hf.dumps(hf.envelope("preview", resolved, data))


# ── save ───────────────────────────────────────────────────────────────────


async def health_facts_save(
    ctx: Context,
    items: ItemsParam,
    record_ref: RecordRefParam = None,
    about: AboutParam = None,
) -> str:
    """Use this when the person asks you to save or remember health information they
    shared in this conversation: lab results, blood tests, vital signs, diagnoses,
    allergies, medications, vaccinations, procedures, visits; also sick leave (Slovak PN),
    benefit decisions, disability assessments and insurance, one item per event with its
    action and dates. Not for general health
    questions, hypotheticals, or other people unless the person cares for them and names
    their record. One fact per item with the person's own words for it; saved items are
    marked as said in a conversation and not verified. Send a reading such as a blood
    pressure 128/82 as ONE item with the name as said. Pass `about` (self, cared_for,
    child); when the account has several records of that kind, record_ref comes from the
    `records` list returned by a refusal, or from whoami. Returns one receipt per item. An
    item that comes back needs_info was not saved: follow its `hint` (or ask the person)
    and send it again; never store it with add_clinical_record instead. The person, not
    you, confirms saved items in their dashboard."""
    if refusal := hf.call_refusal():
        return _error(refusal)
    resolved, err = await _resolve(
        ctx, record_ref=record_ref, about=about, rule=hf.WRITE_RULE, allow_scope=False
    )
    if err:
        return err
    raw = _raw(items)
    if bad := _check_items(raw):
        return bad
    db = _get_db(ctx)
    from oncofiles import persistent_oauth as po
    from oncofiles.tools.fact_review import _review_agent

    try:
        grant = hf.grant_key_hash(resolved.auth_method)
    except ChatStoreError as exc:
        return _error(exc.code)
    if not grant:
        return _error("write_not_allowed")
    client_kind = po.caller_client_kind(_transport(ctx)) or "other"
    everything = raw
    positions = [i for i, item in enumerate(raw) if not admin_events.is_admin_item(item)]
    raw = [raw[i] for i in positions]
    tidied, learned = await _tidy(
        raw, await _tidy_context(db, resolved.patient_id), resolved.patient_id
    )
    receipts = [_base_receipt(i, t, resolved.lang) for i, t in enumerate(tidied)]
    store_items = [(i, _store_item(t)) for i, t in enumerate(tidied)]
    store_items = [(i, s) for i, s in store_items if s is not None]
    if store_items:
        try:
            out = await _in_chunks(
                store_items,
                lambda chunk: chat_store.save(
                    db,
                    patient_id=resolved.patient_id,
                    items=chunk,
                    grant_key_hash=grant,
                    client_kind=client_kind,
                    created_by=_review_agent(),
                ),
            )
        except ChatStoreError as exc:
            extra: dict[str, Any] = {}
            if exc.index is not None and exc.index < len(store_items):
                extra["index"] = positions[receipts[store_items[exc.index][0]]["index"]]
            if exc.field:
                extra["field"] = exc.field
            return _error(exc.code, **extra)
        for (i, _), res in zip(store_items, out["results"], strict=True):
            r = receipts[i]
            r["outcome"] = res["result"]
            r["statement_id"] = res["statement_id"]
            r["document_relation"] = res.get("document_relation")
            r["source_ref"] = _chat_source_ref(res["statement_id"])
            if res.get("document_relation") == chat_store.DIFFERS_FROM_DOCUMENT:
                stmt = await db.chat_statement_by_uuid(
                    patient_id=resolved.patient_id, statement_uuid=res["statement_id"]
                )
                r["printed_source"] = await _printed_source(
                    db, resolved.patient_id, (stmt or {}).get("document_record_id")
                )
    # after the others: a call they refuse as a whole stores nothing at all
    admin, _ = await _admin_receipts(
        db, resolved, everything, grant=grant, client_kind=client_kind,
        agent=_review_agent(), dry_run=False,
    )  # fmt: skip
    receipts = _merge(admin, receipts, positions)
    await _learn(db, tidied, learned)
    from oncofiles import usage

    await usage.record(db, resolved.patient_id, "health_facts_save")
    _count_channels(receipts, client_kind)
    counts: dict[str, int] = {}
    for r in receipts:
        counts[r.get("outcome") or "unknown"] = counts.get(r.get("outcome") or "unknown", 0) + 1
    logger.info("health_facts_save: %s", ",".join(f"{k}={v}" for k, v in sorted(counts.items())))
    data = {"items": receipts, "counts": counts, "link_template": hf.link_template()}
    if guidance := hf.guidance(receipts):
        data["guidance"] = guidance
    return hf.dumps(hf.envelope("receipts", resolved, data))


# ── summary ────────────────────────────────────────────────────────────────


def _value(row: dict) -> Any:
    if row.get("value_num") is not None:
        cmp = row.get("value_comparator") or ""
        num = row["value_num"]
        return f"{cmp}{num:g}" if cmp else num
    return hf.clean_text(row.get("value_text"), NAME_MAX)


def _since_ok(at: str | None, since: str | None) -> bool:
    return since is None or (at or "") >= since


def _section(columns: list[str]) -> dict[str, Any]:
    return {"columns": columns, "rows": [], "omitted": 0}


def _add(section: dict, row: list) -> None:
    if len(section["rows"]) < SECTION_ROWS:
        section["rows"].append(row)
    else:
        section["omitted"] += 1


async def _statements(db, pid: str) -> list[dict]:
    rows = await db.chat_statements_of_patient(patient_id=pid)
    return [r for r in rows if r.get("status") == "active"]


def _said_name(row: dict, pid: str) -> tuple[str | None, str | None]:
    """(name as said, the person's quote), sanitised; None when unreadable."""
    text, _ = chat_store.open_text(row, pid)
    text = text or {}
    name = text.get("name_as_said") or text.get("symptom")
    return hf.clean_text(name, NAME_MAX), hf.clean_text(text.get("said_span"), QUOTE_MAX)


async def health_record_summary(
    ctx: Context,
    focus: Annotated[
        Literal["all", "labs", "medications", "conditions", "visits", "admin"],
        Field(description="Which part of the record to return."),
    ] = "all",
    since: Annotated[
        str | None, Field(description="Only items on or after this date (YYYY-MM-DD).")
    ] = None,
    detail: Annotated[
        Literal["standard", "brief", "quotes"],
        Field(
            description="standard; brief (shorter); quotes (also the person's own words, "
            "for the record's owner)."
        ),
    ] = "standard",
    record_ref: RecordRefParam = None,
) -> str:
    """Use this when the person asks what their health record holds: conditions and
    allergies, current medications, the latest value of key lab codes (printed values
    first, values said in a conversation in their own column), recent and planned visits,
    conflicts between said and printed values, items waiting for confirmation and recent
    symptoms, and what administrative events (sick leave, benefits) hold since when and until
    when, with the dates the record does not know. Says when the record holds nothing of a
    kind. Read-only."""
    if refusal := hf.call_refusal():
        return _error(refusal)
    resolved, err = await _resolve(
        ctx, record_ref=record_ref, about=None, rule=hf.OWN_RULE, allow_scope=True
    )
    if err:
        return err
    if focus not in hf.FOCUS:
        return _error("invalid_input", param="focus")
    if detail not in hf.DETAIL:
        return _error("invalid_input", param="detail")
    if since is not None:
        try:
            since = date.fromisoformat(str(since)[:10]).isoformat()
        except ValueError:
            return _error("invalid_input", param="since")
    db = _get_db(ctx)
    pid = resolved.patient_id
    quotes = detail == "quotes" and resolved.owner
    want = (lambda s: True) if focus == "all" else (lambda s: s == focus)
    statements = await _statements(db, pid)
    sections: dict[str, dict] = {}
    quote_rows: dict[str, str] = {}

    def said(row: dict) -> str | None:
        name, quote = _said_name(row, pid)
        if quotes and quote:
            quote_rows[row["statement_uuid"]] = quote
        return name or row.get("code") or row.get("kind")

    if want("conditions"):
        sec = sections["conditions"] = _section(
            ["name", "kind", "date", "source", "verification", "document_id", "page"]
        )
        for r in await db.condition_rows(patient_id=pid):
            at = r.get("asserted_at") or r.get("recorded_at")
            if not _since_ok(at, since):
                continue
            _add(sec, [hf.clean_text(r.get("printed_text"), NAME_MAX),
                       r.get("condition_kind") or "condition", at, "printed",
                       r.get("verification"), r.get("source_document_id"),
                       r.get("page_number")])  # fmt: skip
        for s in statements:
            if s["kind"] in ("diagnosis", "allergy") and _since_ok(s.get("effective_date"), since):
                _add(sec, [said(s), s["kind"], s.get("effective_date"), "said",
                           "unverified", None, None])  # fmt: skip
    if want("medications"):
        sec = sections["medications"] = _section(
            ["name", "dose", "date", "source", "verification", "document_id", "page"]
        )
        start = since or (_today() - timedelta(days=MEDICATION_WINDOW_DAYS)).isoformat()
        meds = (await db.treatment_rows(patient_id=pid, date_from=start, limit=SECTION_ROWS))[
            "medication_events"
        ]
        seen: set[str] = set()
        for m in meds:
            name = hf.clean_text(m.get("ingredient_printed"), NAME_MAX)
            key = (name or "").casefold()
            if not name or key in seen:
                continue
            seen.add(key)
            _add(sec, [name, hf.clean_text(m.get("dose_printed"), NAME_MAX), m.get("at"),
                       "printed", m.get("verification"), m.get("source_document_id"),
                       m.get("page_number")])  # fmt: skip
        for s in statements:
            if s["kind"] == "medication" and _since_ok(s.get("effective_date"), since):
                text, _ = chat_store.open_text(s, pid)
                dose = hf.clean_text((text or {}).get("dose"), NAME_MAX)
                _add(sec, [said(s), dose, s.get("effective_date"), "said", "unverified",
                           None, None])  # fmt: skip
    if want("labs"):
        sec = sections["latest_values"] = _section(
            ["code", "value", "unit", "date", "flag", "verification", "document_id", "page",
             "said_value", "said_date"]
        )  # fmt: skip
        from oncofiles.tools.clinical_facts import KEY_CODES

        said_by_code: dict[str, dict] = {}
        for s in statements:
            if s.get("code") and (s.get("value_num") is not None or s.get("value_text")):
                cur = said_by_code.get(s["code"])
                if cur is None or (s.get("effective_date") or "") > (
                    cur.get("effective_date") or ""
                ):
                    said_by_code[s["code"]] = s
        printed = {
            r["code"]: r
            for r in await db.latest_any_rows(patient_id=pid)
            if r.get("source_document_id") and _since_ok(r.get("effective_at"), since)
        }
        order = [c for c in KEY_CODES if c in printed or c in said_by_code]
        order += sorted(c for c in {*printed, *said_by_code} if c not in KEY_CODES)
        for code in order:
            p, s = printed.get(code), said_by_code.get(code)
            if s is not None and not _since_ok(s.get("effective_date"), since):
                s = None
            if p is None and s is None:
                continue
            _add(sec, [
                code,
                p.get("value_canonical") if p and p.get("value_canonical") is not None
                else (_value(p) if p else None),
                (p or {}).get("unit_canonical") or (s or {}).get("unit_canonical"),
                (p or {}).get("effective_at"), (p or {}).get("flag"),
                (p or {}).get("verification"), (p or {}).get("source_document_id"),
                (p or {}).get("page_number"),
                _value(s) if s else None, (s or {}).get("effective_date"),
            ])  # fmt: skip
    if want("visits"):
        sec = sections["visits"] = _section(["date", "what", "status", "source", "document_id"])
        today = _today().isoformat()
        for v in await db.past_visit_rows(patient_id=pid, before=today, limit=RECENT_VISITS):
            if _since_ok(v.get("at"), since):
                _add(sec, [v.get("at"), hf.clean_text(v.get("title") or v.get("value"), NAME_MAX),
                           "recent", v.get("source") or "printed",
                           v.get("source_document_id")])  # fmt: skip
        for v in await db.planned_rows(patient_id=pid, from_day=today, limit=PLANNED_VISITS):
            _add(sec, [v.get("at"), hf.clean_text(v.get("title") or v.get("value"), NAME_MAX),
                       "planned", v.get("source") or "printed",
                       v.get("source_document_id")])  # fmt: skip
        for s in statements:
            if s["kind"] == "visit" and _since_ok(s.get("effective_date"), since):
                _add(sec, [s.get("effective_date"), said(s), "said", "said", None])
    if want("admin") and resolved.owner:
        sec = sections["administrative"] = _section(
            ["kind", "state", "valid_from", "valid_until", "missing", "issued_by", "source",
             "verification", "document_id", "event_id"]
        )  # fmt: skip
        for p in await admin_events.current(db, pid, _today()):
            if _since_ok(p["valid_until"] or p["last_event_date"] or p["valid_from"], since):
                _add(sec, [p["kind"], p["state"], p["valid_from"], p["valid_until"], p["missing"],
                           p["issued_by"], p["source"], p["verification"],
                           p["source_document_id"], p["event_ids"][-1]])  # fmt: skip
    if focus == "all":
        sec = sections["conflicts"] = _section(
            ["code", "said_value", "said_date", "statement_id", "document_id", "page"]
        )
        for s in statements:
            if s.get("document_relation") == chat_store.DIFFERS_FROM_DOCUMENT:
                src = await _printed_source(db, pid, s.get("document_record_id")) or {}
                row = [s.get("code"), _value(s), s.get("effective_date"), s["statement_uuid"]]
                _add(sec, [*row, src.get("document_id"), src.get("page")])
        sec = sections["waiting_for_confirmation"] = _section(
            ["statement_id", "kind", "code", "value", "date"]
        )
        waiting = [s for s in statements if s.get("confirmation_state") == "none"]
        for s in waiting[-WAITING_ROWS:][::-1]:
            _add(sec, [s["statement_uuid"], s["kind"], s.get("code"), _value(s),
                       s.get("effective_date")])  # fmt: skip
        sec["omitted"] += max(0, len(waiting) - WAITING_ROWS)
        sec = sections["recent_symptoms"] = _section(["symptom", "date"])
        floor = since or (_today() - timedelta(days=SYMPTOM_WINDOW_DAYS)).isoformat()
        for s in statements:
            if (
                s["kind"] == "symptom"
                and (s.get("effective_date") or s["created_at"])[:10] >= floor
            ):
                _add(sec, [said(s), s.get("effective_date")])
    no_record = [
        f"no record of {name.replace('_', ' ')} in your data"
        for name, sec in sections.items()
        if not sec["rows"] and not sec["omitted"] and name not in ("conflicts",)
    ]
    data: dict[str, Any] = {
        "focus": focus,
        "since": since,
        "sections": sections,
        "no_record_of": no_record,
        "said_values_note": "values said in a conversation are not verified; printed values "
        "take precedence",
        "link_template": hf.link_template(),
    }
    if quote_rows:
        data["quotes"] = {"columns": ["statement_id", "said"], "rows": [
            [k, v] for k, v in quote_rows.items()], "omitted": 0}  # fmt: skip
        sections_for_fit = {**sections, "quotes": data["quotes"]}
    else:
        sections_for_fit = sections
    payload = hf.envelope("summary", resolved, data)
    budget = hf.BRIEF_TOKENS if detail == "brief" else hf.SUMMARY_TOKENS
    hf.fit(payload, sections_for_fit, budget)
    if resolved.owner:
        from oncofiles import usage

        await usage.record(db, pid, "health_facts_summary")
    return hf.dumps(payload)


# ── retract ────────────────────────────────────────────────────────────────


async def health_facts_retract(
    ctx: Context,
    reason: Annotated[
        RetractReason,
        Field(description="Why: wrong, duplicate, not_mine or outdated."),
    ],
    statement_ids: Annotated[
        list[str] | None,
        Field(description="Statement ids from a save receipt or the summary."),
    ] = None,
    external_ids: Annotated[
        list[str] | None,
        Field(description="Your own item ids from the same connection's earlier save."),
    ] = None,
    record_ref: RecordRefParam = None,
) -> str:
    """Use this when the person asks to withdraw health information saved from a
    conversation by mistake. Only items an assistant saved for this account and that the
    person has not confirmed can be withdrawn; values from documents and confirmed items
    stay. The item is marked withdrawn, nothing is erased."""
    if refusal := hf.call_refusal():
        return _error(refusal)
    resolved, err = await _resolve(
        ctx, record_ref=record_ref, about=None, rule=hf.OWN_RULE, allow_scope=False
    )
    if err:
        return err
    if reason not in chat_store.RETRACT_REASONS:
        return _error("invalid_input", param="reason")
    sids = [s for s in (statement_ids or []) if isinstance(s, str)]
    eids = [e for e in (external_ids or []) if isinstance(e, str)]
    if not sids and not eids:
        return _error("invalid_input", param="statement_ids")
    if len(sids) + len(eids) > hf.MAX_RETRACT_PER_CALL:
        return _error("too_many_items", param="statement_ids")
    db = _get_db(ctx)
    pid = resolved.patient_id
    from oncofiles.tools.fact_review import _review_agent

    actor = _review_agent()
    targets: list[tuple[str, str, str | None]] = [("statement_id", s, s) for s in sids]
    grant = None
    if eids:
        try:
            grant = hf.grant_key_hash(resolved.auth_method)
        except ChatStoreError as exc:
            return _error(exc.code)
        for e in eids:
            row = None
            if grant:
                row = await db.chat_statement_by_external(
                    patient_id=pid, grant_key_hash=grant, external_id=e
                )
            if row is None and grant:
                # a reading split into parts (#1582): the base id retracts exactly
                # the statements the split marked with split_of = that id
                parts = await db.chat_statements_split_of(
                    patient_id=pid, grant_key_hash=grant, split_of=e
                )
                if parts:
                    targets.extend(
                        ("external_id", p["external_id"], p["statement_uuid"]) for p in parts
                    )
                    continue
            targets.append(("external_id", e, row["statement_uuid"] if row else None))
    # the caps count what is retracted: every part of a split reading
    if len(targets) > hf.MAX_RETRACT_PER_CALL:
        return _error("too_many_items", param="external_ids")
    day_start = datetime.now(UTC).strftime("%Y-%m-%dT00:00:00Z")
    done_today = sum(
        1
        for s in await db.chat_statements_of_patient(patient_id=pid)
        if s.get("status") == "retracted" and (s.get("retracted_at") or "") >= day_start
    )
    if done_today + len(targets) > hf.MAX_RETRACT_PER_DAY:
        return _error("daily_limit")
    results = []
    for field, given, uuid_ in targets:
        out: dict[str, Any] = {field: hf.clean_text(given, 64)}
        stmt = (
            await db.chat_statement_by_uuid(patient_id=pid, statement_uuid=uuid_) if uuid_ else None
        )
        if stmt is None:
            out["result"] = "not_found"
            event = uuid_
            if event is None and grant:
                saved = await db.admin_event_by_external(
                    patient_id=pid, grant_key_hash=grant, external_id=given
                )
                event = saved["event_uuid"] if saved else None
            if event:  # an administrative event (#1674)
                out["result"] = await admin_events.retract(
                    db, patient_id=pid, event_uuid=event, reason=reason
                )
                out["statement_id"] = event
        elif not str(stmt.get("created_by") or "").startswith("assistant:"):
            out["result"] = "not_retractable"  # entered by a person, never over MCP
        else:
            try:
                res = await chat_store.retract(
                    db, patient_id=pid, statement_id=uuid_, reason=reason, actor=actor
                )
                out["result"] = res["result"]
                out["statement_id"] = uuid_
            except ChatStoreError as exc:
                out["result"] = exc.code
        results.append(out)
    data = {"results": results, "reason": reason}
    return hf.dumps(hf.envelope("retract", resolved, data))


def register(mcp):
    # annotations come from tool_annotations (#608): preview and summary are
    # read-only, retract destructive, save keeps the spec defaults (no hints)
    for fn in (health_facts_preview, health_facts_save, health_record_summary,
               health_facts_retract):  # fmt: skip
        mcp.tool()(fn)

"""Exercise program read tool (#1353, phase 4): what the therapist prescribed.

``exercise_program`` lists the patient's live exercise program items, grouped
by body region, each with its dose as spoken, the therapist's instructions and
mistakes to avoid (verbatim), a ``speakable`` script (Slovak and English,
built from the fields, no model) a client can read aloud, the ``source_ref``
of the visit transcript at its time offset and the linked demo ``videos``.

Oncofiles reports what the therapist said; it never recommends exercises,
doses or frequencies. Items from speech to text or video frames stay
``unverified`` until a person confirms them, and the answer says so.

Read-only (SELECTs only). Patient scope through ``_resolve_patient_id``
(caregiver ACL, #497); an admin must pass ``patient_slug``.
"""

from __future__ import annotations

import json

from fastmcp import Context

from oncofiles import exercise_video_links, exercises, source_refs, vocab
from oncofiles.tools._helpers import _get_db, _is_admin_caller, _resolve_patient_id

READ = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
        "openWorldHint": False}  # fmt: skip

NOTE = (
    "Oncofiles reports what the therapist said at the visit or showed in a video; it "
    "does not recommend exercises, doses or frequencies. Items with unverified=true come "
    "from speech to text or video frames and nobody has checked them yet: say so, link "
    "the source (source_ref, videos) and suggest asking the therapist about any doubt."
)
NOTE_SK = (
    "Oncofiles uvádza, čo terapeut povedal na návšteve alebo ukázal vo videu; cvičenia, "
    "dávky ani frekvenciu neodporúča. Položky s unverified=true pochádzajú z prepisu reči "
    "alebo zo snímok videa a zatiaľ ich nikto neoveril. Pri pochybnosti sa opýtajte terapeuta."
)
UNSPECIFIED_LABEL = {"sk": "Oblasť tela neuvedená", "en": "Body region not stated"}
_DOSE_KEYS = ("sets", "reps", "reps_per_side", "hold_s", "transition_s", "rest_s", "steps")


def _dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str, indent=1)


def _region_label(region: str | None) -> dict:
    if region is None:
        return dict(UNSPECIFIED_LABEL)
    return {lang: vocab.label("body_region", region, lang) for lang in ("sk", "en")}


def _link(link: dict, docs: dict[int, dict], tokens: set[str]) -> dict | None:
    """One linked document (video / transcript) with its time range; None when
    the document is no longer a live document of the patient."""
    did = link["document_id"]
    if did not in docs:
        return None
    ref = source_refs.build(docs[did], document_id=did, patient_tokens=tokens)
    ref["offset_s"] = link["offset_start_s"]
    return {
        "link_id": link["id"],
        "document_id": did,
        "offset_s": link["offset_start_s"],
        "offset_end_s": link["offset_end_s"],
        "is_confirmed": bool(link["is_confirmed"]),
        # a proposed link (e.g. the #1353 name matcher) stays unverified until a
        # person confirms it; match_reason = the matcher's code, else None
        "verification": "verified" if link["is_confirmed"] else "unverified",
        "match_reason": exercise_video_links.reason_of(link.get("created_by")),
        "drive_url": ref["drive_url"],
        "dashboard_url": ref["dashboard_url"],
        "source_ref": ref,
    }


EXERCISE_DOCUMENT_CATEGORIES = frozenset({"transcript", "video"})


async def exercises_of_document(db, pid: str, document_id: int) -> list[dict]:
    """The live exercises a document of THIS patient backs (#1353 back-link):
    the exercise's own source (``role`` ``source``) or a linked video /
    transcript (``role`` ``video`` | ``transcript``, ``is_confirmed``). Ids,
    names and the time offset only; reads two patient-scoped lists."""
    rows = await db.list_exercise_prescriptions(patient_id=pid)
    if not rows:
        return []
    by_id = {r["id"]: r for r in rows}
    links = await db.list_exercise_sources(patient_id=pid, prescription_ids=list(by_id))
    out: list[dict] = []
    seen: set[int] = set()

    def add(row: dict, role: str, offset, confirmed: bool) -> None:
        if row["id"] in seen:
            return
        seen.add(row["id"])
        out.append(
            {
                "id": row["id"],
                "name": {
                    "sk": row["exercise_name_sk"] or row["name_as_spoken"],
                    "en": row["exercise_name_en"] or row["name_as_spoken"],
                },
                "role": role,
                "offset_s": offset,
                "is_confirmed": confirmed,
                "verification": row["verification"],
            }
        )

    for row in rows:
        if row["source_document_id"] == document_id:
            add(row, "source", row["source_offset_s"], True)
    for link in links:
        row = by_id.get(link["exercise_prescription_id"])
        if row is not None and link["document_id"] == document_id:
            add(row, link["role"], link["offset_start_s"], bool(link["is_confirmed"]))
    return out


def present(row: dict, links: list[dict], docs: dict[int, dict], tokens: set[str]) -> dict:
    """One exercise as the tool shows it (pure apart from vocab labels)."""
    did = row["source_document_id"]
    ref = source_refs.build(
        docs.get(did),
        document_id=did,
        page=row["page_number"],
        evidence=row["evidence"],
        date=row["prescribed_date"],
        date_kind="event" if row["prescribed_date"] else None,
        verification=row["verification"],
        extracted_by=row["extracted_by"],
        reviewed_by=exercises.REVIEWED_BY,
        patient_tokens=tokens,
    )
    ref["offset_s"] = row["source_offset_s"]
    verification = ref["verification"] or row["verification"]
    region, region_source = exercises.effective_region(row)
    name = {
        "sk": row["exercise_name_sk"] or row["name_as_spoken"],
        "en": row["exercise_name_en"] or row["name_as_spoken"],
    }
    item = {
        "id": row["id"],
        "fhir_id": row["fhir_id"],
        "version": row["version"],
        "exercise_code": row["exercise_code"],
        "name": name,
        "name_as_spoken": row["name_as_spoken"],
        "body_region": region,
        "body_region_source": region_source,
        "side": row["side"],
        "side_label": (
            {lang: vocab.label("exercise_side", row["side"], lang) for lang in ("sk", "en")}
            if row["side"]
            else None
        ),
        "position": row["position"],
        "equipment": row["equipment"],
        "dose": {k: row[k] for k in _DOSE_KEYS},
        "frequency": {"text": row["frequency_text"], "per_week": row["frequency_per_week"]},
        "instructions": list(row["instructions"]),
        "mistakes": list(row["mistakes"]),
        "prescribed_date": row["prescribed_date"],
        "verification": verification,
        "verification_label": ref["verification_label"],
        "unverified": verification == "unverified",
        "unverified_reasons": list(row["unverified_reasons"]),
        "source_ref": ref,
        "videos": [],
        "transcripts": [],
    }
    for link in links:
        shown = _link(link, docs, tokens)
        if shown is not None:
            item["videos" if link["role"] == "video" else "transcripts"].append(shown)
    speak = {**item, **item["dose"], "frequency_per_week": row["frequency_per_week"],
             "frequency_text": row["frequency_text"]}  # fmt: skip
    item["speakable"] = {lang: exercises.speakable(speak, lang) for lang in ("sk", "en")}
    return item


async def exercise_program(
    ctx: Context, patient_slug: str | None = None, body_region: str | None = None
) -> str:
    """The patient's exercise program (physiotherapy / rehabilitation) as the
    therapist prescribed it, grouped by body region.

    Each exercise: ``name`` (sk / en from the exercise vocabulary, else as
    spoken), ``side``, ``position``, ``equipment``, ``dose`` (sets, reps,
    reps_per_side, hold_s, transition_s, rest_s, steps), ``frequency`` (text,
    per_week), ``instructions`` and ``mistakes`` (the therapist's words,
    verbatim), ``verification`` with ``verification_label`` and ``unverified``,
    ``source_ref`` (the visit transcript with ``offset_s`` = seconds into the
    recording; ``drive_url`` / ``dashboard_url``), ``videos`` (linked demo
    videos with ``drive_url``, ``dashboard_url``, the time range and
    ``verification``: a proposed link is unverified until confirmed) and
    ``speakable`` = {sk, en}: a plain script to read aloud.

    Oncofiles reports what the therapist said; it never recommends exercises or
    doses. Say that unverified items are unverified and link their source.
    Read-only.

    Args:
        patient_slug: Optional patient slug; defaults to the connection's
            patient. Admins must pass it.
        body_region: Only this region (core, scapula_shoulder_girdle,
            cervical_spine, thoracic_spine, lumbar_spine, pelvis, hip, knee,
            ankle_foot, shoulder, elbow_wrist_hand, whole_body).
    """
    if _is_admin_caller() and not patient_slug:
        raise ValueError(
            "Admin callers must pass patient_slug=<slug>; there is no implicit admin patient scope."
        )
    if body_region is not None and body_region not in exercises.BODY_REGIONS:
        return _dump({"error": "unknown_body_region", "allowed": list(exercises.BODY_REGIONS)})
    pid = await _resolve_patient_id(patient_slug, ctx)
    return _dump(await load_program(_get_db(ctx), pid, body_region=body_region))


def assemble(
    rows: list[dict],
    links: list[dict],
    docs: dict[int, dict],
    tokens: set[str],
    *,
    body_region: str | None = None,
) -> dict:
    """The program answer from stored rows (pure): the MCP tool and the dashboard
    route ``GET /api/exercise-program`` both build it here."""
    by_row: dict[int, list[dict]] = {}
    for link in links:
        by_row.setdefault(link["exercise_prescription_id"], []).append(link)
    rows = sorted(rows, key=exercises.item_order)
    items = [present(r, by_row.get(r["id"], []), docs, tokens) for r in rows]
    if body_region is not None:
        items = [i for i in items if i["body_region"] == body_region]
    groups: dict[str | None, list[dict]] = {}
    for item in items:
        groups.setdefault(item["body_region"], []).append(item)
    return {
        "note": NOTE,
        "note_sk": NOTE_SK,
        "body_region": body_region,
        "count": len(items),
        "unverified_count": sum(1 for i in items if i["unverified"]),
        "groups": [
            {"body_region": region, "label": _region_label(region), "exercises": group}
            for region, group in sorted(
                groups.items(), key=lambda kv: exercises.region_order(kv[0])
            )
        ],
    }


async def load_program(db, pid: str, *, body_region: str | None = None) -> dict:
    """THIS patient's program (sequential reads, one DB connection)."""
    rows = await db.list_exercise_prescriptions(patient_id=pid)
    links = await db.list_exercise_sources(patient_id=pid, prescription_ids=[r["id"] for r in rows])
    doc_ids = {r["source_document_id"] for r in rows} | {link["document_id"] for link in links}
    docs = await source_refs.document_rows(db, pid, doc_ids)
    tokens = await source_refs.patient_tokens(db, pid) if docs else set()
    return assemble(rows, links, docs, tokens, body_region=body_region)


def register(mcp):
    mcp.tool(annotations=READ)(exercise_program)

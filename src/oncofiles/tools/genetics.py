"""Direct-to-consumer genetics read tool (#1458, epic #1454, personal use only).

``genetic_predispositions`` lists the patient's consumer DNA test results as
the provider printed them (title, status), grouped by category, with the
capture dates and whether the newest import added or changed them. Every
answer carries a fixed note: a predisposition, not a diagnosis.

Behind the SAME switch and allowlist as the import (``dtc_genetics.enabled()``,
``dtc_genetics.patient_allowed``): anything else answers ``feature_disabled``.
Never the sealed capture, an rsID or a genotype. Not a viewer tool (genetic
data is not shared with read-only invitees by default). Read-only (SELECTs
only). Patient scope through ``_resolve_patient_id``; an admin must pass
``patient_slug``.
"""

from __future__ import annotations

import json

from fastmcp import Context

from oncofiles import dtc_genetics
from oncofiles.tools._helpers import _get_db, _is_admin_caller, _resolve_patient_id

READ = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
        "openWorldHint": False}  # fmt: skip


def _dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str, indent=1)


async def genetic_predispositions(
    ctx: Context,
    category: str | None = None,
    status: str | None = None,
    query: str | None = None,
    patient_slug: str | None = None,
) -> str:
    """The patient's consumer DNA test results (predispositions), grouped by category.

    Each item: ``provider_code``, ``title_printed`` and ``status_printed`` (as
    the provider printed them), ``status`` (variant_found, variant_not_found,
    other) with ``status_label``, ``category``, ``first_seen`` / ``last_seen``
    (capture dates of the imports that listed it), ``new_since_last_import``,
    ``changed_since_last_import`` and ``missing_in_last_import``. The answer
    carries ``note`` / ``note_sk``: a consumer DNA test result is a
    predisposition, not a diagnosis; always pass that on and suggest
    discussing it with a doctor. No recommendation, no risk arithmetic.
    Read-only.

    Args:
        category: Only this category (health_risk, carrier_status,
            drug_response, traits, wellness, ancestry, other).
        status: Only this status (variant_found, variant_not_found, other).
        query: Words of the printed title (case-insensitive).
        patient_slug: Optional patient slug; defaults to the connection's
            patient. Admins must pass it.
    """
    if _is_admin_caller() and not patient_slug:
        raise ValueError(
            "Admin callers must pass patient_slug=<slug>; there is no implicit admin patient scope."
        )
    if not dtc_genetics.enabled():
        return _dump({"error": "feature_disabled"})
    query = (query or "").strip() or None
    refusal = dtc_genetics.filter_error(category, status, query)
    if refusal is not None:
        return _dump(refusal)
    pid = await _resolve_patient_id(patient_slug, ctx)
    db = _get_db(ctx)
    if not await dtc_genetics.patient_allowed(db, pid):
        return _dump({"error": "feature_disabled"})
    return _dump(await dtc_genetics.items(db, pid, category=category, status=status, query=query))


def register(mcp):
    mcp.tool(annotations=READ)(genetic_predispositions)

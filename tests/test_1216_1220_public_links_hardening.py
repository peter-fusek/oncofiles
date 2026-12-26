"""#1216 / #1220: public links hardening.

* the /s/<token> and GET /q/<token> renders are capped (a slow render gets the
  neutral page well inside Traefik's five-second access-log rule);
* a rate-limit refusal on /s gets its own "try again" page, never the
  "link not valid" one;
* expiry is capped at 90 days (no "never"), renewable while live; a row
  written before the cap without expiry counts 90 days from its creation;
* raw genotype data never shows on a shared page.

Invented patients and addresses only (example.test); dates 2031 or later.
"""

# the ``ldb`` / ``links_on`` fixtures are imported from the #1173 tests
# ruff: noqa: F811

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from oncofiles import public_links, ratelimit, server
from oncofiles.models import DocumentCategory
from tests.helpers import make_doc
from tests.test_1173_public_links import (  # noqa: F401 - fixtures
    OWNER,
    A,
    _create,
    _page_request,
    ldb,
    links_on,
)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# ── #1216: the render cap ────────────────────────────────────────────────


async def test_slow_public_render_gets_the_neutral_page_within_the_cap(ldb, monkeypatch):
    res, token = await _create(ldb)
    monkeypatch.setattr(server, "_CAPABILITY_RENDER_TIMEOUT_S", 0.2)

    async def slow_render(db, link, lang):
        await asyncio.sleep(5)
        return "<p>Linda Invented</p>"

    monkeypatch.setattr(public_links, "render_page", slow_render)
    started = time.monotonic()
    resp = await server.public_link_page(_page_request(ldb, token))
    elapsed = time.monotonic() - started
    assert elapsed < 1.5
    assert resp.status_code == 200
    assert resp.body.decode() == public_links.gone_page("en")
    for k, v in public_links.PAGE_HEADERS.items():
        assert resp.headers[k] == v
    assert resp.background is None  # a page not shown is not a view
    assert not ldb.db.in_transaction  # nothing left open on the shared connection
    assert (await public_links.list_links(ldb, A))[0]["view_count"] == 0


async def test_slow_lookup_is_capped_too(ldb, monkeypatch):
    _, token = await _create(ldb)
    monkeypatch.setattr(server, "_CAPABILITY_RENDER_TIMEOUT_S", 0.2)

    async def slow_lookup(db, tok):
        await asyncio.sleep(5)

    monkeypatch.setattr(public_links, "lookup", slow_lookup)
    started = time.monotonic()
    resp = await server.public_link_page(_page_request(ldb, token))
    assert time.monotonic() - started < 1.5
    assert resp.body.decode() == public_links.gone_page("en")


async def test_timeout_log_never_carries_the_token(ldb, monkeypatch, caplog):
    _, token = await _create(ldb)
    monkeypatch.setattr(server, "_CAPABILITY_RENDER_TIMEOUT_S", 0.05)

    async def slow_render(db, link, lang):
        await asyncio.sleep(1)

    monkeypatch.setattr(public_links, "render_page", slow_render)
    with caplog.at_level("DEBUG"):
        await server.public_link_page(_page_request(ldb, token))
    assert "render over" in caplog.text
    assert token not in caplog.text


async def test_fast_render_still_shows_the_page_and_counts_after_sending(ldb):
    _, token = await _create(ldb)
    resp = await server.public_link_page(_page_request(ldb, token))
    assert "Linda Invented" in resp.body.decode()
    assert (await public_links.list_links(ldb, A))[0]["view_count"] == 0
    await resp.background()
    assert (await public_links.list_links(ldb, A))[0]["view_count"] == 1


async def test_slow_quarantine_link_page_gets_its_neutral_page(ldb, monkeypatch):
    from oncofiles import inbound_quarantine

    monkeypatch.setattr(server, "_CAPABILITY_RENDER_TIMEOUT_S", 0.2)

    async def slow_view(db, token):
        await asyncio.sleep(5)
        return {"action": "approve"}

    monkeypatch.setattr(inbound_quarantine, "link_view", slow_view)
    started = time.monotonic()
    resp = await server.quarantine_link_page(_page_request(ldb, "C" * 43))
    assert time.monotonic() - started < 1.5
    neutral = server._quarantine_neutral()
    assert resp.status_code == 200
    assert resp.body == neutral.body
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["referrer-policy"] == "no-referrer"
    assert "noindex" in resp.headers["x-robots-tag"]
    assert resp.headers["content-security-policy"] == server._QUARANTINE_PAGE_CSP


def test_cap_is_below_the_proxy_five_second_rule():
    assert 0 < server._CAPABILITY_RENDER_TIMEOUT_S <= 3.0


def test_page_and_lookup_are_read_only():
    """The capped work may only read: no INSERT/UPDATE/DELETE/commit in the
    page render, the lookup or the quarantine link view (a write cancelled
    half-way could leave an implicit transaction on the shared connection)."""
    import inspect

    from oncofiles import inbound_quarantine

    for fn in (
        public_links.render_page,
        public_links.lookup,
        public_links._excluded_docs,
        inbound_quarantine.link_view,
        inbound_quarantine.resolve_link,
    ):
        src = inspect.getsource(fn)
        for bad in ("count_public_link_view", "commit(", "INSERT", "UPDATE ", "DELETE"):
            assert bad not in src, (fn.__name__, bad)


# ── #1220 (a): the rate limiter's own page ───────────────────────────────


async def test_rate_limited_link_gets_a_distinct_try_again_page():
    import httpx

    async def ok_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"page"})

    big = ratelimit.Limit(6000, 1000)
    classes = {c: ratelimit.ClassLimits(big, big, big, 4096) for c in ratelimit.CLASSES}
    classes[ratelimit.SLINK] = ratelimit.ClassLimits(ratelimit.Limit(60, 1), big, big, 4096)
    mw = ratelimit.RateLimitMiddleware(
        ok_app, config=ratelimit.RateLimitConfig(classes=classes, static_bearer="x")
    )
    transport = httpx.ASGITransport(app=mw, client=("198.51.100.77", 4321))
    path = "/s/" + "a" * 43
    async with httpx.AsyncClient(transport=transport, base_url="https://oncofiles.test") as c:
        assert (await c.get(path)).text == "page"
        limited = await c.get(path, headers={"accept-language": "sk"})
        limited_en = await c.get(path)
    assert limited.status_code == 200  # never a 4xx: the proxy logs those paths
    assert limited.headers["retry-after"]
    body = limited.text
    assert body == public_links.busy_page("sk")
    assert body != public_links.gone_page("sk")
    assert "Priveľa požiadaviek" in body and "o minútu" in body
    assert "Too many requests" in limited_en.text and "in a minute" in limited_en.text
    for k, v in public_links.PAGE_HEADERS.items():
        assert limited.headers[k] == v
    assert limited.headers["content-type"].startswith("text/html")


def test_body_cap_refusal_keeps_the_gone_page():
    body, _ = ratelimit._neutral_body(ratelimit.SLINK, None, rate_limited=False)
    assert body.decode() == public_links.gone_page("en")
    busy, headers = ratelimit._neutral_body(ratelimit.SLINK, None, rate_limited=True)
    assert busy.decode() == public_links.busy_page("en")
    assert (b"cache-control", b"no-store") in headers


# ── #1220 (b): expiry cap, renewal, legacy rows ──────────────────────────


@pytest.mark.parametrize("days", [None, 91, 180, 365])
async def test_expiry_over_90_days_or_never_is_refused(ldb, days):
    res = await public_links.create(
        ldb, patient=await ldb.get_patient(A), owner_email=OWNER, expiry_days=days
    )
    assert res == {"ok": False, "code": "invalid_expiry"}


async def test_route_refuses_no_expiry_even_with_the_old_confirmation(ldb):
    from tests.test_1173_public_links import _caller, _request

    with _caller(OWNER):
        resp = await server.api_public_links_create(
            _request(
                ldb,
                body={"patient_id": "links-a", "expiry_days": None, "confirm_no_expiry": True},
            )
        )
    assert resp.status_code == 400
    assert json.loads(resp.body)["error"] == "invalid_expiry"


async def _legacy_row(ldb, created: datetime) -> str:
    """A link written before the cap: no expires_at."""
    res, token = await _create(ldb)
    await ldb.db.execute(
        "UPDATE public_links SET expires_at = NULL, created_at = ? WHERE id = ?",
        (_iso(created), res["link_id"]),
    )
    await ldb.db.commit()
    return token


async def test_legacy_link_without_expiry_counts_90_days_from_creation(ldb):
    created = datetime.now(UTC) - timedelta(days=10)
    token = await _legacy_row(ldb, created)
    row = (await public_links.list_links(ldb, A))[0]
    assert row["status"] == "active"
    assert row["expires_at"] == _iso(created + timedelta(days=90))
    page = (await server.public_link_page(_page_request(ldb, token))).body.decode()
    assert "Linda Invented" in page
    assert public_links.fmt_date(_iso(created + timedelta(days=90)), "en") in page
    assert "No expiry" not in page


async def test_legacy_link_older_than_90_days_is_expired_everywhere(ldb):
    token = await _legacy_row(ldb, datetime.now(UTC) - timedelta(days=91))
    assert (await public_links.list_links(ldb, A))[0]["status"] == "expired"
    resp = await server.public_link_page(_page_request(ldb, token))
    assert resp.body.decode() == public_links.gone_page("en")
    now = datetime.now(UTC)
    assert (
        await ldb.count_public_links(
            patient_id=A, live_at=_iso(now), legacy_cutoff=public_links.legacy_cutoff(now)
        )
        == 0
    )


async def test_renew_extends_a_live_link_and_never_beyond_90_days(ldb):
    res, _ = await _create(ldb)  # 7 days
    p = await ldb.get_patient(A)
    out = await public_links.renew(
        ldb, patient=p, owner_email=OWNER, link_id=res["link_id"], expiry_days=90
    )
    assert out["ok"]
    exp = datetime.strptime(out["expires_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    assert timedelta(days=89) < exp - datetime.now(UTC) <= timedelta(days=90)
    assert (await public_links.list_links(ldb, A))[0]["expires_at"] == out["expires_at"]
    for bad in (None, 365, 91, True, "90"):
        refused = await public_links.renew(
            ldb, patient=p, owner_email=OWNER, link_id=res["link_id"], expiry_days=bad
        )
        assert refused == {"ok": False, "code": "invalid_expiry"}, bad


async def test_renew_refuses_revoked_and_expired_links(ldb):
    p = await ldb.get_patient(A)
    rev, _ = await _create(ldb)
    await public_links.revoke(ldb, patient=p, owner_email=OWNER, link_id=rev["link_id"])
    exp, _ = await _create(ldb)
    past = _iso(datetime.now(UTC) - timedelta(minutes=5))
    await ldb.db.execute(
        "UPDATE public_links SET expires_at = ? WHERE id = ?",
        (past, exp["link_id"]),
    )
    await ldb.db.commit()
    for link_id in (rev["link_id"], exp["link_id"]):
        out = await public_links.renew(
            ldb, patient=p, owner_email=OWNER, link_id=link_id, expiry_days=30
        )
        assert out == {"ok": False, "code": "not_renewable"}
    assert public_links.STATUS_BY_CODE["not_renewable"] == 409


async def test_renew_route_is_owner_only(ldb):
    from tests.test_1173_public_links import STRANGER, _caller, _request

    res, _ = await _create(ldb)
    body = {"patient_id": "links-a", "link_id": res["link_id"], "expiry_days": 30}
    with _caller(STRANGER):
        assert (await server.api_public_links_renew(_request(ldb, body=body))).status_code == 404
    with _caller(OWNER):
        resp = await server.api_public_links_renew(_request(ldb, body=body))
    assert resp.status_code == 200
    assert json.loads(resp.body)["ok"] is True


# ── #1220 (c): no raw genotype data on a shared page ─────────────────────


async def test_genotype_documents_and_their_rows_never_show(ldb, monkeypatch):
    vcf = await ldb.insert_document(
        make_doc(
            file_id="links-a-vcf",
            filename="20310808_A_SynthLab_Genetics_RawGenotype.vcf",
            original_filename="raw_genome_export.vcf",
            mime_type="text/x-vcf",
            category=DocumentCategory.GENETICS,
            document_date=date(2031, 8, 8),
        ),
        patient_id=A,
    )
    txt = await ldb.insert_document(
        make_doc(
            file_id="links-a-txt",
            filename="20310909_A_SynthLab_Other_PlainExport.txt",
            original_filename="plain_export.txt",
            mime_type="text/plain",
            category=DocumentCategory.OTHER,
            document_date=date(2031, 9, 9),
        ),
        patient_id=A,
    )
    await ldb.save_ocr_page(txt.id, 1, "rs1111111 AA\nrs2222222 AG\nrs3333333 GG\n", "test")
    docs = {d.id for d in await ldb.list_documents(patient_id=A, limit=50)}
    assert {vcf.id, txt.id} <= docs

    facts = [
        {"effective_at": "2031-05-05", "name_en": "Haemoglobin", "code": "HGB",
         "value_num": 131, "unit": "g/L", "source_document_id": None},
        {"effective_at": "2031-08-08", "name_en": "SynthGeneFromVcf", "code": "X1",
         "value_text": "positive", "source_document_id": vcf.id},
        {"effective_at": "2031-09-09", "name_en": "SynthFromTxt", "code": "X2",
         "value_text": "AA", "source_document_id": txt.id},
        {"effective_at": "2031-10-10", "name_en": "SynthVariant", "code": "X3",
         "value_text": "rs4444444 CT", "source_document_id": None},
        {"effective_at": "2031-10-11", "name_en": "SynthUnknownSource", "code": "X4",
         "value_text": "present", "source_document_id": 987654},
    ]  # fmt: skip
    timeline = [
        {"at": "2031-08-08", "kind": "biomarker", "title": "SynthTimelineVcf",
         "source_document_id": vcf.id},
        {"at": "2031-10-12", "kind": "biomarker", "title": "Variant rs5555555",
         "source_document_id": None},
        {"at": "2031-11-11", "kind": "procedure", "title": "SynthVisitKept",
         "source_document_id": None},
    ]  # fmt: skip
    monkeypatch.setattr(ldb, "latest_fact_rows", AsyncMock(return_value=facts))
    monkeypatch.setattr(ldb, "timeline_rows", AsyncMock(return_value=timeline))

    _, token = await _create(ldb)
    body = (await server.public_link_page(_page_request(ldb, token))).body.decode()
    assert "Haemoglobin" in body and "SynthVisitKept" in body
    assert "5 May 2031" in body  # the ordinary document stays
    for hidden in (
        "SynthGeneFromVcf",
        "SynthFromTxt",
        "SynthTimelineVcf",
        "SynthUnknownSource",
        "2031-08-08",
        "2031-09-09",
    ):
        assert hidden not in body, hidden
    assert "rs" + "4444444" not in body and "rs5555555" not in body
    assert "more documents" not in body  # left-out documents are never hinted at


async def test_exclude_extract_flag_hides_a_document(ldb, monkeypatch):
    doc = await ldb.insert_document(
        make_doc(
            file_id="links-a-flag",
            filename="20311212_A_SynthClinic_Report_FlaggedDoc.pdf",
            document_date=date(2031, 12, 12),
        ),
        patient_id=A,
    )
    await ldb.update_structured_metadata(doc.id, json.dumps({"exclude_extract": True}))
    _, token = await _create(ldb)
    body = (await server.public_link_page(_page_request(ldb, token))).body.decode()
    assert "12 Dec 2031" not in body
    assert "5 May 2031" in body


async def test_raw_exports_beyond_the_text_check_budget_are_left_out(ldb, monkeypatch):
    monkeypatch.setattr(public_links, "RAW_EXPORT_TEXT_CHECKS", 0)
    await ldb.insert_document(
        make_doc(
            file_id="links-a-csv",
            filename="20310303_A_SynthLab_Other_Table.csv",
            original_filename="table.csv",
            mime_type="text/csv",
            category=DocumentCategory.OTHER,
            document_date=date(2031, 3, 3),
        ),
        patient_id=A,
    )
    _, token = await _create(ldb)
    body = (await server.public_link_page(_page_request(ldb, token))).body.decode()
    assert "3 Mar 2031" not in body


@pytest.mark.parametrize("field", ["name_sk", "name_en", "code", "unit", "flag", "future_field"])
async def test_rsid_in_any_fact_field_hides_the_row(ldb, monkeypatch, field):
    """Security review: the rsID rule covers every field, not a chosen list."""
    fact = {"effective_at": "2031-05-06", "name_en": "SynthRowUnderTest", "code": "X9",
            "value_num": 1, "source_document_id": None}  # fmt: skip
    fact[field] = "rs" + "7777777"
    keep = {"effective_at": "2031-05-07", "name_en": "SynthRowKept", "code": "X8",
            "value_num": 2, "source_document_id": None}  # fmt: skip
    monkeypatch.setattr(ldb, "latest_fact_rows", AsyncMock(return_value=[fact, keep]))
    monkeypatch.setattr(ldb, "timeline_rows", AsyncMock(return_value=[]))
    _, token = await _create(ldb)
    for lang in ("en", "sk"):
        body = (await server.public_link_page(_page_request(ldb, token, lang))).body.decode()
        assert "SynthRowKept" in body
        assert "SynthRowUnderTest" not in body and "7777777" not in body


async def test_rsid_in_timeline_kind_hides_the_row(ldb, monkeypatch):
    timeline = [
        {"at": "2031-11-12", "kind": "rs" + "6666666", "title": "SynthKindRow",
         "source_document_id": None},
        {"at": "2031-11-13", "kind": "procedure", "title": "SynthKindKept",
         "source_document_id": None},
    ]  # fmt: skip
    monkeypatch.setattr(ldb, "latest_fact_rows", AsyncMock(return_value=[]))
    monkeypatch.setattr(ldb, "timeline_rows", AsyncMock(return_value=timeline))
    _, token = await _create(ldb)
    body = (await server.public_link_page(_page_request(ldb, token))).body.decode()
    assert "SynthKindKept" in body
    assert "SynthKindRow" not in body and "6666666" not in body


async def test_rsid_in_a_document_institution_hides_the_document(ldb):
    await ldb.insert_document(
        make_doc(
            file_id="links-a-inst",
            filename="20310404_A_SynthClinic_Labs_InstDoc.pdf",
            institution="SynthLab rs" + "8888888",
            document_date=date(2031, 4, 4),
        ),
        patient_id=A,
    )
    _, token = await _create(ldb)
    body = (await server.public_link_page(_page_request(ldb, token))).body.decode()
    assert "4 Apr 2031" not in body and "8888888" not in body
    assert "5 May 2031" in body
    assert "more documents" not in body


def test_rendered_cells_are_checked_after_escaping():
    rows = [["2031-01-01", "a &amp; rs1234567"], ["2031-01-02", "clean &lt;b&gt;"]]
    assert public_links._clean_cells(rows) == [rows[1]]

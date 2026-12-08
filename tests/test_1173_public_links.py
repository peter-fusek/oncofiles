"""#1173 slice B: public read-only links /s/<token>.

Invented patients and addresses only (example.test); dates 2031 or later.
"""

from __future__ import annotations

import json
import logging
import re
from contextlib import contextmanager
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.responses import JSONResponse

from oncofiles import public_links, server, sharing
from oncofiles.database import Database
from tests.helpers import PRIMARY_TEST_UUID, make_doc

OWNER = "owner-links@example.test"
VIEWER = "viewer-links@example.test"
STRANGER = "stranger-links@example.test"
A = PRIMARY_TEST_UUID
B = "00000000-0000-4000-8000-0000000011b0"
TOKEN_RE = re.compile(r"/s/([A-Za-z0-9_-]{43})$")


@pytest.fixture
def links_on(monkeypatch):
    monkeypatch.setenv("PUBLIC_LINKS_ENABLED", "true")
    monkeypatch.setenv("SHARING_ENABLED", "true")
    monkeypatch.setenv("HOLDING_STORE_SECRET", "synthetic-holding-secret-links")

    async def fake_send(*a, **kw):
        return True

    monkeypatch.setattr("oncofiles.mailer.send_mail", fake_send)


@pytest.fixture
async def ldb(db: Database, links_on) -> Database:
    await db.db.execute(
        "UPDATE patients SET slug = ?, display_name = ?, caregiver_email = ? WHERE patient_id = ?",
        ("links-a", "Linda Invented", OWNER, A),
    )
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) VALUES (?,?,?,?)",
        (B, "links-b", "Boris Invented", STRANGER),
    )
    await db.db.commit()
    await db.insert_document(
        make_doc(
            file_id="links-a-1",
            filename="20310505_A_SynthClinic_Labs_LinkDoc.pdf",
            document_date=date(2031, 5, 5),
        ),
        patient_id=A,
    )
    await db.insert_document(
        make_doc(file_id="links-b-1", filename="20310606_B_SynthClinic_Labs_OtherDoc.pdf"),
        patient_id=B,
    )
    return db


async def _create(db, **kw) -> tuple[dict, str]:
    res = await public_links.create(db, patient=await db.get_patient(A), owner_email=OWNER, **kw)
    assert res["ok"], res
    token = TOKEN_RE.search(res["url"]).group(1)
    return res, token


def _page_request(db, token: str, lang: str = "en", method: str = "GET"):
    request = MagicMock()
    request.path_params = {"token": token}
    request.query_params = {}
    request.headers = {"accept-language": lang}
    request.method = method
    request.app.state.fastmcp_server._lifespan_result = {"db": db, "files": None}
    return request


# ── create / expiry / revoke ─────────────────────────────────────────────


async def test_default_expiry_is_seven_days_and_token_is_stored_hashed(ldb):
    res, token = await _create(ldb)
    assert res["expires_at"]
    rows = await ldb.list_public_links(patient_id=A)
    assert len(rows) == 1
    stored = json.dumps({k: str(v) for k, v in rows[0].items()})
    assert token not in stored
    assert rows[0]["token_hash"] == public_links.token_hash(token)
    from datetime import UTC, datetime

    days = (
        datetime.strptime(res["expires_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        - datetime.now(UTC)
    ).days
    assert days in (6, 7)
    assert len(token) == 43  # 32 random bytes


@pytest.mark.parametrize("days", [30, 90])
async def test_longer_expiries(ldb, days):
    res, _ = await _create(ldb, expiry_days=days)
    assert res["expires_at"]


async def test_no_expiry_needs_explicit_confirmation(ldb):
    p = await ldb.get_patient(A)
    res = await public_links.create(ldb, patient=p, owner_email=OWNER, expiry_days=None)
    assert res == {"ok": False, "code": "no_expiry_needs_confirmation"}
    res = await public_links.create(
        ldb, patient=p, owner_email=OWNER, expiry_days=None, confirm_no_expiry="true"
    )
    assert res["code"] == "no_expiry_needs_confirmation"
    res = await public_links.create(
        ldb, patient=p, owner_email=OWNER, expiry_days=None, confirm_no_expiry=True
    )
    assert res["ok"] and res["expires_at"] is None


@pytest.mark.parametrize("days", [0, 1, 14, 365, "7", True, -7])
async def test_other_expiries_are_refused(ldb, days):
    res = await public_links.create(
        ldb, patient=await ldb.get_patient(A), owner_email=OWNER, expiry_days=days
    )
    assert res == {"ok": False, "code": "invalid_expiry"}


async def test_label_rules(ldb):
    p = await ldb.get_patient(A)
    ok = await public_links.create(ldb, patient=p, owner_email=OWNER, label="  onkológ  ")
    assert ok["ok"]
    assert (await public_links.list_links(ldb, A))[0]["label"] == "onkológ"
    for bad in ("x" * 41, "a\x00b", 5):
        res = await public_links.create(ldb, patient=p, owner_email=OWNER, label=bad)
        assert res == {"ok": False, "code": "invalid_label"}, bad


async def test_off_or_without_secret_creates_nothing(ldb, monkeypatch):
    monkeypatch.setenv("PUBLIC_LINKS_ENABLED", "false")
    res = await public_links.create(ldb, patient=await ldb.get_patient(A), owner_email=OWNER)
    assert res["code"] == "public_links_unavailable"
    monkeypatch.setenv("PUBLIC_LINKS_ENABLED", "true")
    monkeypatch.delenv("HOLDING_STORE_SECRET")
    res = await public_links.create(ldb, patient=await ldb.get_patient(A), owner_email=OWNER)
    assert res["code"] == "public_links_unavailable"


async def test_caps(ldb, monkeypatch):
    monkeypatch.setattr(public_links, "MAX_CREATES_PER_DAY", 2)
    await _create(ldb)
    await _create(ldb)
    res = await public_links.create(ldb, patient=await ldb.get_patient(A), owner_email=OWNER)
    assert res["code"] == "daily_limit"


# ── the page ─────────────────────────────────────────────────────────────


async def test_page_shows_one_patient_read_only_with_strict_headers(ldb):
    _, token = await _create(ldb)
    resp = await server.public_link_page(_page_request(ldb, token))
    assert resp.status_code == 200
    body = resp.body.decode()
    assert "Linda Invented" in body
    assert "2031-05-05" in body
    assert "Boris" not in body and "OtherDoc" not in body
    # no file name, no script, no form, no link out
    assert "LinkDoc" not in body and ".pdf" not in body
    assert "<script" not in body and "<form" not in body and "href=" not in body
    assert "drive.google.com" not in body and "/dashboard" not in body
    h = resp.headers
    assert h["cache-control"] == "no-store"
    assert "noindex" in h["x-robots-tag"]
    assert h["referrer-policy"] == "no-referrer"
    assert h["content-security-policy"].startswith("default-src 'none'")
    assert "script-src" not in h["content-security-policy"]
    assert "frame-ancestors 'none'" in h["content-security-policy"]


async def test_slovak_page_by_accept_language(ldb):
    _, token = await _create(ldb)
    resp = await server.public_link_page(_page_request(ldb, token, "sk-SK,sk;q=0.9"))
    assert "Zdieľané zdravotné záznamy" in resp.body.decode()


async def test_views_are_counted(ldb):
    res, token = await _create(ldb)
    for _ in range(3):
        await server.public_link_page(_page_request(ldb, token))
    row = (await public_links.list_links(ldb, A))[0]
    assert row["view_count"] == 3 and row["last_used_at"]


async def test_revoke_takes_effect_at_once(ldb):
    res, token = await _create(ldb)
    assert (await server.public_link_page(_page_request(ldb, token))).status_code == 200
    out = await public_links.revoke(
        ldb, patient=await ldb.get_patient(A), owner_email=OWNER, link_id=res["link_id"]
    )
    assert out == {"ok": True, "link_id": res["link_id"]}
    gone = await server.public_link_page(_page_request(ldb, token))
    assert gone.status_code == 200  # never a 4xx (the proxy logs those paths)
    assert "Linda" not in gone.body.decode()
    assert (await public_links.list_links(ldb, A))[0]["status"] == "revoked"


async def test_bad_expired_revoked_unknown_answer_identically(ldb):
    res_rev, tok_rev = await _create(ldb)
    await public_links.revoke(
        ldb, patient=await ldb.get_patient(A), owner_email=OWNER, link_id=res_rev["link_id"]
    )
    res_exp, tok_exp = await _create(ldb)
    await ldb.db.execute(
        "UPDATE public_links SET expires_at = '1999-12-31T23:59:59Z' WHERE id = ?",
        (res_exp["link_id"],),
    )
    await ldb.db.commit()
    answers = []
    for token in (tok_rev, tok_exp, "A" * 43, "short", "x" * 200, "../etc"):
        resp = await server.public_link_page(_page_request(ldb, token))
        answers.append((resp.status_code, resp.body, dict(resp.headers)))
    assert len({(s, b) for s, b, _ in answers}) == 1
    assert answers[0][0] == 200
    assert answers[0][2]["cache-control"] == "no-store"
    assert (await public_links.list_links(ldb, A))[1]["view_count"] == 0


async def test_archived_patient_link_is_gone(ldb):
    _, token = await _create(ldb)
    await ldb.db.execute("UPDATE patients SET is_active = 0 WHERE patient_id = ?", (A,))
    await ldb.db.commit()
    resp = await server.public_link_page(_page_request(ldb, token))
    assert resp.status_code == 200 and "Linda" not in resp.body.decode()


async def _neutral(ldb):
    resp = await server.public_link_page(_page_request(ldb, "A" * 43))
    return resp.status_code, resp.body, dict(resp.headers)


async def test_feature_off_is_the_same_neutral_page(ldb, monkeypatch):
    """Off, the page is the neutral one (200, same bytes): nothing tells a
    switched-off feature from an unknown token."""
    _, token = await _create(ldb)
    neutral = await _neutral(ldb)
    monkeypatch.setenv("PUBLIC_LINKS_ENABLED", "false")
    resp = await server.public_link_page(_page_request(ldb, token))
    assert (resp.status_code, resp.body, dict(resp.headers)) == neutral


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_other_methods_get_the_neutral_page(ldb, method):
    _, token = await _create(ldb)
    neutral = await _neutral(ldb)
    resp = await server.public_link_page(_page_request(ldb, token, method=method))
    assert (resp.status_code, resp.body, dict(resp.headers)) == neutral
    assert (await public_links.list_links(ldb, A))[0]["view_count"] == 0


def test_route_matches_every_method_and_any_tail():
    """No 405 with Allow, no router 404 for a deeper path: the proxy never
    logs a /s/... path."""
    route = next(r for r in server.mcp._additional_http_routes if r.path == "/s/{token:path}")
    assert {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"} <= set(route.methods)


async def test_token_never_reaches_a_log(ldb, caplog):
    caplog.set_level(logging.DEBUG)
    res, token = await _create(ldb)
    await server.public_link_page(_page_request(ldb, token))
    await public_links.revoke(
        ldb, patient=await ldb.get_patient(A), owner_email=OWNER, link_id=res["link_id"]
    )
    await server.public_link_page(_page_request(ldb, token))
    for record in caplog.records:
        assert token not in record.getMessage()
    async with ldb.db.execute("SELECT input_summary, output_summary FROM activity_log") as cur:
        for row in await cur.fetchall():
            assert token not in (row[0] or "") and token not in (row[1] or "")


def test_access_log_masks_the_token():
    from oncofiles.app_log import AccessLogFilter, mask_request_path

    token = "Ab_" + "c" * 40
    assert token not in mask_request_path(f"/s/{token}")
    assert mask_request_path(f"/s/{token}") == "/s/[redacted]"
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4:5", "GET", f"/s/{token}", "1.1", 200), None,
    )  # fmt: skip
    AccessLogFilter().filter(record)
    assert token not in record.getMessage()


def test_rate_limit_class_of_the_page():
    from oncofiles import ratelimit

    assert ratelimit.classify("/s/" + "a" * 43) == ratelimit.SLINK
    assert ratelimit.classify("/q/" + "a" * 43) == ratelimit.QLINK


# ── dashboard routes: owner only ─────────────────────────────────────────


def _request(db, patient_id=None, *, body=None):
    request = MagicMock()
    request.query_params = {"patient_id": patient_id} if patient_id is not None else {}
    request.path_params = {}
    request.headers = {"authorization": "Bearer session:synthetic"}
    request.app.state.fastmcp_server._lifespan_result = {"db": db, "files": None}
    request.json = AsyncMock(return_value=body or {})
    return request


@contextmanager
def _caller(email):
    unauthorized = JSONResponse({"error": "unauthorized"}, status_code=401)
    with (
        patch.object(server, "_get_dashboard_email", return_value=email),
        patch.object(server, "_check_bearer", return_value=unauthorized),
        patch.object(server, "_is_admin_email", return_value=False),
    ):
        yield


async def test_owner_creates_lists_revokes(ldb):
    with _caller(OWNER):
        resp = await server.api_public_links_create(
            _request(ldb, body={"patient_id": "links-a", "expiry_days": 30, "label": "onkológ"})
        )
        assert resp.status_code == 200, resp.body
        data = json.loads(resp.body)
        assert TOKEN_RE.search(data["url"])
        assert resp.headers["cache-control"] == "no-store"
        listing = json.loads((await server.api_public_links(_request(ldb, "links-a"))).body)
        assert listing["enabled"] is True
        assert [(link["label"], link["status"]) for link in listing["links"]] == [
            ("onkológ", "active")
        ]
        token = TOKEN_RE.search(data["url"]).group(1)
        assert token not in json.dumps(listing)
        rev = await server.api_public_links_revoke(
            _request(ldb, body={"patient_id": "links-a", "link_id": data["link_id"]})
        )
        assert rev.status_code == 200
        none = await server.api_public_links_create(
            _request(ldb, body={"patient_id": "links-a", "expiry_days": None})
        )
        assert none.status_code == 400
        assert json.loads(none.body)["error"] == "no_expiry_needs_confirmation"


async def test_viewer_and_stranger_cannot_create_list_or_revoke(ldb):
    res, _ = await _create(ldb)
    inv = await sharing.invite(
        ldb, patient=await ldb.get_patient(A), owner_email=OWNER, invitee_email=VIEWER
    )
    assert inv["ok"]
    # #1219: an acceptance needs the accepting Google account's keyed sub hash
    sub = sharing.sub_hash("viewer-google-sub-links-test")
    assert (await sharing.decide(ldb, VIEWER, inv["member_id"], accept=True, sub_hash=sub))["ok"]
    for who in (VIEWER, STRANGER):
        with _caller(who):
            assert (await server.api_public_links(_request(ldb, "links-a"))).status_code == 404
            for fn in (server.api_public_links_create, server.api_public_links_revoke):
                resp = await fn(
                    _request(
                        ldb,
                        body={"patient_id": "links-a", "link_id": res["link_id"], "expiry_days": 7},
                    )
                )
                assert resp.status_code == 404, (who, fn.__name__)
    rows = await public_links.list_links(ldb, A)
    assert len(rows) == 1 and rows[0]["status"] == "active"


async def test_link_ids_of_another_patient_are_not_found(ldb):
    res, _ = await _create(ldb)
    out = await public_links.revoke(
        ldb, patient=await ldb.get_patient(B), owner_email=STRANGER, link_id=res["link_id"]
    )
    assert out == {"ok": False, "code": "not_found"}


# ── Traefik logs the path of every 4xx/5xx: /s/ and /q/ never produce one ──


async def test_no_4xx_or_5xx_for_any_link_get_outcome(ldb, monkeypatch):
    """Through the real app and the rate limiter: a live link, an unknown,
    malformed, revoked or deeper token, the feature off, other methods, the
    quarantine button with a bad token, and a rate-limited request of both
    classes all answer 200 (the refusals with Retry-After)."""
    import httpx

    from oncofiles import ratelimit

    res, token = await _create(ldb)
    rev, rev_token = await _create(ldb)
    await public_links.revoke(
        ldb, patient=await ldb.get_patient(A), owner_email=OWNER, link_id=rev["link_id"]
    )
    monkeypatch.setattr(server.mcp, "_lifespan_result", {"db": ldb}, raising=False)
    tight = ratelimit.ClassLimits(
        ratelimit.Limit(60, 4), ratelimit.Limit(6000, 1000), ratelimit.Limit(6000, 1000), 4096
    )
    classes = dict(ratelimit.DEFAULTS)
    classes[ratelimit.SLINK] = tight
    classes[ratelimit.QLINK] = tight
    app = ratelimit.RateLimitMiddleware(
        server.mcp.http_app(),
        config=ratelimit.RateLimitConfig(classes=classes, static_bearer="x"),
    )
    transport = httpx.ASGITransport(app=app, client=("198.51.100.23", 4321))
    statuses = []
    async with httpx.AsyncClient(transport=transport, base_url="https://oncofiles.test") as c:
        for path in (
            f"/s/{token}",
            "/s/" + "B" * 43,
            f"/s/{rev_token}",
            "/s/short",
            f"/s/{token}/deeper",
        ):
            statuses.append((path, (await c.get(path)).status_code))
        statuses.append(("post", (await c.post(f"/s/{token}")).status_code))
        # the per-IP bucket of the slink class is spent by now: refusals are 200
        for _ in range(3):
            r = await c.get(f"/s/{token}")
            statuses.append(("limited-s", r.status_code))
        assert r.headers.get("retry-after")
        assert "Linda" not in r.text
        for _ in range(6):
            q = await c.get("/q/" + "C" * 43)
            statuses.append(("q", q.status_code))
        assert q.headers.get("retry-after")
        monkeypatch.setenv("PUBLIC_LINKS_ENABLED", "false")
        statuses.append(("off", (await c.get("/s/" + "D" * 43)).status_code))
    bad = [s for s in statuses if s[1] >= 400]
    assert not bad, bad


async def test_long_document_list_says_how_many_more(ldb, monkeypatch):
    monkeypatch.setattr(public_links, "DOCS_MAX", 1)
    await ldb.insert_document(
        make_doc(file_id="links-a-2", filename="20310606_A_SynthClinic_Labs_Second.pdf"),
        patient_id=A,
    )
    await ldb.insert_document(
        make_doc(file_id="links-a-3", filename="20310707_A_SynthClinic_Labs_Third.pdf"),
        patient_id=A,
    )
    _, token = await _create(ldb)
    body = (await server.public_link_page(_page_request(ldb, token))).body.decode()
    assert "and 2 more documents" in body
    sk = (await server.public_link_page(_page_request(ldb, token, "sk"))).body.decode()
    assert "a ďalších 2 dokumentov" in sk


async def test_no_more_line_when_nothing_is_cut(ldb):
    _, token = await _create(ldb)
    body = (await server.public_link_page(_page_request(ldb, token))).body.decode()
    assert "more documents" not in body


def test_public_links_have_their_own_rate_class():
    from oncofiles import ratelimit

    assert ratelimit.SLINK in ratelimit.CLASSES and ratelimit.SLINK != ratelimit.QLINK
    assert ratelimit.DEFAULTS[ratelimit.SLINK] is not ratelimit.DEFAULTS[ratelimit.QLINK]
    assert ratelimit.well_formed_link("/s/" + "a" * 43)
    for bad in ("/s/" + "a" * 42, "/s/" + "a" * 44, "/s/" + "a" * 42 + "!", "/s/x/y"):
        assert not ratelimit.well_formed_link(bad)


async def test_malformed_tokens_never_spend_the_global_bucket():
    """A flood of malformed /s/ tokens (from many IPs) never blocks a real
    link or the quarantine buttons: it touches no global bucket."""
    import httpx

    from oncofiles import ratelimit

    async def ok_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    big = ratelimit.Limit(6000, 1000)
    classes = {c: ratelimit.ClassLimits(big, big, big, 4096) for c in ratelimit.CLASSES}
    small = ratelimit.Limit(60, len(["one", "two"]))
    classes[ratelimit.SLINK] = ratelimit.ClassLimits(big, small, small, 4096)
    mw = ratelimit.RateLimitMiddleware(
        ok_app, config=ratelimit.RateLimitConfig(classes=classes, static_bearer="x")
    )
    for i in range(20):
        transport = httpx.ASGITransport(app=mw, client=(f"203.0.113.{i + 1}", 1))
        async with httpx.AsyncClient(transport=transport, base_url="https://o.test") as c:
            r = await c.get("/s/short")
            assert r.status_code == 200 and "retry-after" not in r.headers
    transport = httpx.ASGITransport(app=mw, client=("198.51.100.77", 1))
    async with httpx.AsyncClient(transport=transport, base_url="https://o.test") as c:
        good = await c.get("/s/" + "a" * 43)
        assert good.text == "ok"  # the global budget was untouched
        quarantine = await c.get("/q/" + "a" * 43)
        assert quarantine.text == "ok"

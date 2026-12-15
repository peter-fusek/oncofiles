"""Fixes from the security review of 2026-12-15 (first user outside friends
and family): caregiver address at creation, per-account patient cap, per-IP
route limits, image decompression bombs, bug-report text, log masking and
the lifespan Google fallback."""

from __future__ import annotations

import json
import struct
import zlib
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from oncofiles import app_log, image_header, server
from oncofiles.patient_consent import CONSENT_VERSION

CARER = "carer-sec@example.test"


@pytest.fixture
def api(monkeypatch):
    async def _no_notify(**_kwargs):
        return None

    monkeypatch.delenv("AUDIT_EMAIL_HASH_SECRET", raising=False)
    monkeypatch.setattr("oncofiles.config.ONBOARDING_MODE", "open")
    monkeypatch.setattr(server, "_notify_admin_onboarding_event", _no_notify)
    monkeypatch.setattr(server, "_check_dashboard_auth", lambda req: None)
    monkeypatch.setattr(
        server, "_check_bearer", lambda req: server.JSONResponse({}, status_code=401)
    )
    monkeypatch.setattr(server, "_check_rate_limit", lambda label, **_kw: None)
    monkeypatch.setattr(server, "_get_dashboard_email", lambda req: CARER)


async def _create(db, slug: str, **extra) -> tuple[int, dict]:
    request = MagicMock()
    request.headers = {}
    request.cookies = {}
    body = {
        "patient_id": slug,
        "display_name": "Synthetic Person",
        "consent": True,
        "consent_version": CONSENT_VERSION,
        **extra,
    }

    async def _json():
        return body

    request.json = _json
    request.app.state.fastmcp_server._lifespan_result = {"db": db}
    resp = await server.api_create_patient(request)
    return resp.status_code, json.loads(resp.body)


@pytest.mark.usefixtures("api")
@pytest.mark.parametrize(
    "other",
    ["victim-sec@example.test", f"{CARER},victim-sec@example.test",
     f"victim-sec@example.test,{CARER}"],
)  # fmt: skip
async def test_a_non_admin_cannot_name_another_caregiver(db, other):
    status, body = await _create(db, "synth-sec-a", caregiver_email=other)
    assert status == 400 and body["error"] == "caregiver_email_must_be_you"
    assert await db.get_patient_by_slug("synth-sec-a") is None


@pytest.mark.usefixtures("api")
async def test_own_address_and_no_address_are_fine(db):
    status, body = await _create(db, "synth-sec-b", caregiver_email=CARER.upper())
    assert status == 201
    status, body = await _create(db, "synth-sec-c")
    assert status == 201 and body["patient"]["caregiver_email"] == CARER


@pytest.mark.usefixtures("api")
async def test_admin_may_name_another_caregiver(db, monkeypatch):
    monkeypatch.setattr(server, "_dashboard_caller", lambda req: (CARER, True))
    status, _ = await _create(db, "synth-sec-d", caregiver_email="other-sec@example.test")
    assert status == 201


@pytest.mark.usefixtures("api")
async def test_per_account_patient_cap(db, monkeypatch):
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", "synthetic-bearer-sec")
    for n in range(server.MAX_PATIENTS_PER_ACCOUNT_DAY):
        status, _ = await _create(db, f"synth-sec-cap{n}")
        assert status == 201
    status, body = await _create(db, "synth-sec-capx")
    assert status == 429 and body["error"] == "patient_limit_reached"
    assert await db.get_patient_by_slug("synth-sec-capx") is None


def test_route_rate_limits_are_per_client_ip(monkeypatch):
    monkeypatch.setattr(server, "_rate_limits", {})

    def req(ip):
        return SimpleNamespace(scope={"type": "http", "client": (ip, 1234), "headers": []})

    limit = server._RATE_LIMITS["dashboard-verify"]
    for _ in range(limit):
        assert server._check_rate_limit("dashboard-verify", request=req("203.0.113.7")) is None
    blocked = server._check_rate_limit("dashboard-verify", request=req("203.0.113.7"))
    assert blocked is not None and blocked.status_code == 429
    # another client is not locked out by the first one
    assert server._check_rate_limit("dashboard-verify", request=req("198.51.100.9")) is None


def _png_header(width: int, height: int) -> bytes:
    # width, height, then bit depth / colour type / compression / filter /
    # interlace as raw bytes
    tail = bytes([8]) + bytes(4)
    ihdr = struct.pack(">II", width, height) + tail
    chunk = b"IHDR" + ihdr
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", len(ihdr))
        + chunk
        + struct.pack(">I", zlib.crc32(chunk) & 0xFFFFFFFF)
    )


def test_image_header_dimensions_and_bomb_refusal():
    assert image_header.dimensions(_png_header(30, 40)) == (30, 40)
    assert not image_header.too_large(_png_header(4000, 3000))
    assert image_header.too_large(_png_header(30000, 30000))
    assert image_header.too_large(b"not an image")  # unknown size: refused
    gif = b"GIF89a" + struct.pack("<HH", 640, 480) + b"\x00" * 8
    assert image_header.dimensions(gif) == (640, 480)
    tag_width = 0x100
    tag_height = tag_width + 1
    type_long = 0x4
    one = 0x1
    side = 0xC350  # an invented huge canvas side

    def entry(tag):
        return struct.pack("<HHII", tag, type_long, one, side)

    tiff = (
        b"II*\x00"
        + struct.pack("<I", 0x8)
        + struct.pack("<H", 0x2)
        + entry(tag_width)
        + entry(tag_height)
    )
    assert image_header.dimensions(tiff) == (side, side) and image_header.too_large(tiff)


def test_extract_never_decodes_an_image_bomb(monkeypatch):
    from oncofiles.curated import extract

    def boom(*_a, **_k):
        raise AssertionError("decoded a bomb")

    monkeypatch.setattr(extract, "_render_image", boom)
    out = extract.extract("photo.png", _png_header(30000, 30000), "image/png")
    assert out.error.startswith("image_too_large") and not out.text


def test_bug_report_text_is_inert_and_capped():
    text = server._bug_text("```\n@someone #1 ![x](https://evil.example/p.png)\x07", 500)
    assert "`" not in text and "@someone" not in text and "#1" not in text
    assert "![" not in text and "](" not in text and "\x07" not in text
    server._bug_reports.clear()
    for _ in range(server.BUG_REPORTS_PER_DAY):
        assert server._bug_report_allowed("reporter-sec@example.test")
    assert not server._bug_report_allowed("reporter-sec@example.test")
    assert server._bug_report_allowed("other-sec@example.test")


def test_share_codes_are_masked_in_logs():
    assert "ABCD1234" not in app_log.mask_request_path("/api/share-link/ABCD1234")
    record = app_log.RedactFilter()
    import logging

    rec = logging.LogRecord(
        "x", logging.INFO, "f", 1, "GET /api/share-link/ABCD1234 200", None, None
    )
    record.filter(rec)
    assert "ABCD1234" not in rec.getMessage()


def test_lifespan_google_clients_only_for_their_own_patient(monkeypatch):
    from oncofiles.tools import _helpers

    lifespan = {"gdrive": "primary-client", "primary_patient_id": "pid-primary"}
    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=lifespan))
    monkeypatch.setattr(_helpers, "_get_patient_id", lambda required=False: "pid-other")
    assert _helpers._lifespan_fallback(ctx, "gdrive") is None
    monkeypatch.setattr(_helpers, "_get_patient_id", lambda required=False: "pid-primary")
    assert _helpers._lifespan_fallback(ctx, "gdrive") == "primary-client"


@pytest.mark.parametrize(
    "token",
    [b'<Record value="' + b"a>" * 400 + b'"/>',  # '>' inside an attribute value
     b"<!--" + b"<x>" * 400 + b"-->",  # '<' and '>' inside a comment
     b"<?pi " + b"<y>" * 400 + b"?>"],  # a processing instruction
)  # fmt: skip
def test_apple_health_refuses_one_gigantic_token(monkeypatch, token):
    from oncofiles import apple_health

    monkeypatch.setattr(apple_health, "MAX_XML_TOKEN_BYTES", 256)
    chunks = [b"<HealthData>"] + [token[i : i + 64] for i in range(0, len(token), 64)]
    chunks.append(b"</HealthData>")
    with pytest.raises(apple_health.ExportError) as exc:
        apple_health.parse_xml_chunks(chunks, frozenset())
    assert exc.value.args[0] == "xml_token_too_large"


def test_apple_health_many_small_tokens_are_fine(monkeypatch):
    from oncofiles import apple_health

    monkeypatch.setattr(apple_health, "MAX_XML_TOKEN_BYTES", 256)
    body = b"<HealthData>" + b'<Record type="x" value="1"/>' * 200 + b"</HealthData>"
    chunks = [body[i : i + 64] for i in range(0, len(body), 64)]
    apple_health.parse_xml_chunks(chunks, frozenset())


@pytest.mark.usefixtures("api")
async def test_concurrent_creations_never_pass_the_cap(db, monkeypatch):
    import asyncio

    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", "synthetic-bearer-sec")
    results = await asyncio.gather(*(_create(db, f"synth-sec-race{n}") for n in range(6)))
    assert sum(1 for status, _ in results if status == 201) == server.MAX_PATIENTS_PER_ACCOUNT_DAY


def test_lifespan_clients_with_no_primary_patient_serve_nobody(monkeypatch):
    from oncofiles.tools import _helpers

    lifespan = {"gdrive": "client", "primary_patient_id": ""}
    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=lifespan))
    monkeypatch.setattr(_helpers, "_get_patient_id", lambda required=False: "pid-any")
    assert _helpers._lifespan_fallback(ctx, "gdrive") is None


def test_lifespan_clients_without_an_owner_serve_no_patient(monkeypatch):
    from oncofiles.tools import _helpers

    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context={"gdrive": "c"}))
    monkeypatch.setattr(_helpers, "_get_patient_id", lambda required=False: "pid-any")
    assert _helpers._lifespan_fallback(ctx, "gdrive") is None
    monkeypatch.setattr(_helpers, "_get_patient_id", lambda required=False: None)
    assert _helpers._lifespan_fallback(ctx, "gdrive") == "c"  # no patient: operator / stdio

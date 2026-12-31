# ruff: noqa: F811 - the #950 fixture is imported and used as a test argument
"""#1689: received mails are compared with what the provider handed over."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

import httpx
import pytest

from oncofiles import config, inbound_email, inbound_loop
from oncofiles import inbound_compare as ic
from tests.test_950_inbound_address import PID, idb  # noqa: F401 - fixture

NOW = datetime.fromisoformat("2031-09-17T12:00:00+00:00")
SUBJECT = "subject-never-shown"
TOTAL = 8  # mails of the slow provider test
SENDER = "sender-never-shown@example.test"


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.setenv(ic.ENABLED_ENV, "true")
    monkeypatch.setenv(inbound_email.BREVO_API_KEY_ENV, "key-for-tests")
    monkeypatch.setattr(config, "MCP_BEARER_TOKEN", "bearer-for-tests")
    ic._reset_for_tests()
    inbound_email._state.alerts.clear()
    yield
    ic._reset_for_tests()
    inbound_email._state.alerts.clear()


class Provider:
    """The two read endpoints; ``mails`` = [(uuid, minutes ago, recipient, log types)]."""

    def __init__(self, monkeypatch, mails):
        self.mails, self.asked, self.status, self.now = mails, [], 200, NOW
        real = httpx.AsyncClient
        monkeypatch.setattr(
            httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(self), **kw)
        )

    def __call__(self, request):
        assert request.method == "GET" and request.url.host == "api.brevo.com"
        assert request.headers["api-key"] == "key-for-tests"
        uid = request.url.path.removeprefix("/v3/inbound/events").strip("/")
        self.asked.append(uid or f"list:{request.url.params['offset']}")
        if self.status != 200:
            return httpx.Response(self.status, json={"message": SENDER})
        if uid:
            types = next(m[3] for m in self.mails if m[0] == uid)
            if isinstance(types, int):
                return httpx.Response(types, json={"message": SENDER})
            return httpx.Response(
                200,
                json={"subject": SUBJECT, "sender": SENDER, "logs": [{"type": t} for t in types]},
            )
        off, n = int(request.url.params["offset"]), int(request.url.params["limit"])
        q = request.url.params
        assert q["sort"] == "asc" and q["endDate"] == ic._stamp(self.now)
        lo = ic._instant(q["startDate"])
        mails = [m for m in self.mails if lo <= NOW - timedelta(minutes=m[1]) <= self.now]
        mails.sort(key=lambda m: -m[1])
        rows = [
            {
                "uuid": u,
                "date": (NOW - timedelta(minutes=m)).isoformat().replace("+00:00", "Z"),
                "recipient": r,
                "sender": SENDER,
            }
            for u, m, r, _t in mails[off : off + n]
        ]
        return httpx.Response(200, json={"events": rows})


OK = ("received", "processed", "webhookDelivered")
BAD = ("received", "processed", "webhookFailed")


async def test_only_an_undelivered_mail_to_our_address_raises_the_alert(idb, monkeypatch, caplog):
    addr = (await inbound_email.ensure_address(idb, PID))["address"]
    provider = Provider(
        monkeypatch,
        [
            ("uuid-young", 5, addr, BAD),  # may still be on its way
            ("uuid-good", 60, addr, OK),
            ("uuid-late", 70, addr, ("received", "webhookFailed", "webhookDelivered")),
            ("uuid-lost", 80, addr, BAD),
            ("uuid-welcome", 90, "welcome@docs.oncofiles.com", ("received",)),
            ("uuid-stranger", 95, "nobody@docs.oncofiles.com", BAD),
            ("uuid-old", 60 * 24 * 5, addr, BAD),
        ],
    )
    caplog.set_level(logging.DEBUG)
    sem = asyncio.Semaphore(1)
    counts = await ic.compare(idb, sem, now=NOW)
    assert counts.pop("other_address") == 1
    assert counts == dict.fromkeys(("delivered", "undelivered"), 2)
    assert inbound_email.alerts_overview()[ic.ALERT] == 2
    assert not {"uuid-young", "uuid-stranger", "uuid-old"} & set(provider.asked)
    # the next pass asks for nothing twice and raises nothing twice
    provider.asked.clear()
    assert await ic.compare(idb, sem, now=NOW) == {}
    assert provider.asked == ["list:0"] and inbound_email.alerts_overview()[ic.ALERT] == 2
    # the young one is judged once it had its time
    provider.now = NOW + timedelta(hours=1)
    assert (await ic.compare(idb, sem, now=provider.now))["undelivered"] == 1
    assert inbound_email.alerts_overview()[ic.ALERT_INCOMPLETE] == 0
    for secret in (SUBJECT, SENDER, addr, "key-for-tests"):
        assert secret not in caplog.text


async def test_a_flood_delays_the_check_and_skips_nothing(idb, monkeypatch, caplog):
    addr = (await inbound_email.ensure_address(idb, PID))["address"]
    monkeypatch.setattr(ic, "PAGE_SIZE", 10)
    monkeypatch.setattr(ic, "MAX_DETAILS", 20)
    flood = [(f"flood-{i:04d}", 600 - i, "welcome@docs.oncofiles.com", OK) for i in range(120)]
    provider = Provider(
        monkeypatch, [*flood, ("uuid-lost", 590, addr, BAD), ("uuid-last", 60, addr, BAD)]
    )
    sem = asyncio.Semaphore(1)
    first = await ic.compare(idb, sem, now=NOW)
    assert first["list_cut"] == 1 and first["waiting"] > 0
    assert first["undelivered"] == 1  # the record's own address goes first
    assert inbound_email.alerts_overview()[ic.ALERT_INCOMPLETE] == 1
    assert "incomplete" in caplog.text
    lost = 1
    for _ in range(12):
        lost += (await ic.compare(idb, sem, now=NOW))["undelivered"]
    assert lost == 2 and {m[0] for m in provider.mails} <= set(provider.asked)
    assert await ic.compare(idb, sem, now=NOW) == {}


async def test_one_unreadable_log_never_blocks_the_others(idb, monkeypatch):
    addr = (await inbound_email.ensure_address(idb, PID))["address"]
    Provider(monkeypatch, [("uuid-odd", 90, addr, 404), ("uuid-good", 60, addr, OK)])
    sem = asyncio.Semaphore(1)
    assert await ic.compare(idb, sem, now=NOW) == {"unread": 1, "delivered": 1}
    assert await ic.compare(idb, sem, now=NOW) == {"unread": 1}
    assert inbound_email.alerts_overview()[ic.ALERT] == 0
    # still unreadable: a person has to look
    assert await ic.compare(idb, sem, now=NOW) == {"undelivered": 1}
    assert await ic.compare(idb, sem, now=NOW) == {}


async def test_pages_and_the_cap_of_one_pass(idb, monkeypatch):
    addr = (await inbound_email.ensure_address(idb, PID))["address"]
    provider = Provider(monkeypatch, [(f"uuid-{i:04d}", 60, addr, OK) for i in range(150)])
    first = await ic.compare(idb, asyncio.Semaphore(1), now=NOW)
    assert first == {"delivered": ic.MAX_DETAILS, "waiting": 50}
    assert [a for a in provider.asked if a.startswith("list")] == ["list:0", "list:100"]
    assert await ic.compare(idb, asyncio.Semaphore(1), now=NOW) == {"delivered": 50}


async def test_no_database_lock_is_held_while_the_provider_is_asked(idb, monkeypatch):
    addr = (await inbound_email.ensure_address(idb, PID))["address"]
    sem = asyncio.Semaphore(1)

    class Watching(Provider):
        def __call__(self, request):
            assert not sem.locked()
            return super().__call__(request)

    Watching(monkeypatch, [("uuid-good", 60, addr, OK)])
    assert await ic.compare(idb, sem, now=NOW) == {"delivered": 1}


@pytest.mark.parametrize("status", [401, 429, 500])
async def test_a_provider_error_is_a_code_and_never_stops_the_loop(
    idb, monkeypatch, caplog, status
):
    Provider(monkeypatch, []).status = status
    assert await ic.run_if_due(idb, asyncio.Semaphore(1)) == {"failed": 1}
    assert f"code=http_{status}" in caplog.text and SENDER not in caplog.text
    alerts = inbound_email.alerts_overview()
    assert alerts[ic.ALERT] == 0 and alerts[ic.ALERT_INCOMPLETE] == 1  # blind is not clean


@pytest.mark.parametrize("value", ["", "false", "1", "TRUE"])
async def test_off_unless_exactly_true(idb, monkeypatch, value):
    provider = Provider(monkeypatch, [])
    monkeypatch.setenv(ic.ENABLED_ENV, value)
    assert await ic.run_if_due(idb, asyncio.Semaphore(1)) == {}
    monkeypatch.setenv(ic.ENABLED_ENV, "true")
    monkeypatch.delenv(inbound_email.BREVO_API_KEY_ENV)
    assert await ic.run_if_due(idb, asyncio.Semaphore(1)) == {}
    assert provider.asked == []


async def test_the_loop_runs_it_once_an_hour_and_names_the_counts(idb, monkeypatch):
    monkeypatch.setattr(ic, "_stamp", lambda at: "2031-09-17T12:00:00.000Z")
    provider = Provider(monkeypatch, [])
    sem = asyncio.Semaphore(1)
    counts = await inbound_loop.inbound_iteration(idb, sem)
    assert counts["compare_checked"] == 1 and not sem.locked()
    assert inbound_loop.summarize(counts)["compare_checked"] == 1
    assert "compare_checked" not in await inbound_loop.inbound_iteration(idb, sem)
    assert provider.asked == ["list:0"]


async def test_a_slow_provider_is_left_after_the_time_budget(idb, monkeypatch):
    addr = (await inbound_email.ensure_address(idb, PID))["address"]
    clock = {"t": 1000.0}

    class Slow(Provider):
        def __call__(self, request):
            clock["t"] += 15
            return super().__call__(request)

    monkeypatch.setattr(ic.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(ic, "BUDGET_S", 60.0)
    Slow(monkeypatch, [(f"uuid-{i:04d}", 90 - i, addr, OK) for i in range(TOTAL)])
    sem = asyncio.Semaphore(1)
    seen = []
    for _ in range(4):
        seen.append(await ic.compare(idb, sem, now=NOW))
    first = seen[0]
    assert first["waiting"] and first["delivered"] + first["waiting"] == TOTAL
    assert sum(c["delivered"] for c in seen) == TOTAL
    assert seen[-1] == {}
    assert inbound_email.alerts_overview()[ic.ALERT_INCOMPLETE] >= 1

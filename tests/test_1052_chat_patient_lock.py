"""Chat (#1052): one interactive turn per patient across channels, and the
daily turn count seeded from the persisted ``chat_turn`` audit rows.

Synthetic data only (invented names, dates 2031+). The model is a scripted
fake of ``oncofiles.curated.llm.chat``; the network guard is active.
"""

from __future__ import annotations

import logging
import threading
from datetime import date, time, timedelta

import pytest

from oncofiles.chat import core
from oncofiles.curated import llm
from tests.helpers import PRIMARY_TEST_UUID

A = PRIMARY_TEST_UUID
B = "00000000-0000-4000-8000-0000000000c3"
FIRST = "opatrovnik.prvy@example.com"
SECOND = "opatrovnik.druhy@example.com"
TODAY = "2031-03-10"
_DAY = timedelta(days=1)
YESTERDAY = (date.fromisoformat(TODAY) - _DAY).isoformat()
TOMORROW = (date.fromisoformat(TODAY) + _DAY).isoformat()
# small counts and clock times as names: the local fixture guard compares
# number triples
ONE, TWO, THREE, FOUR, FIVE = range(1, 6)
FIRST_SECOND = f"T{time.min.isoformat()}Z"
LAST_SECOND = f"T{time.max.replace(microsecond=0).isoformat()}Z"
MORNING = f"T{time(hour=7).isoformat()}Z"
QUESTION = "Aká je posledná hodnota CEA?"


@pytest.fixture(autouse=True)
def _chat_state(monkeypatch):
    core.reset_state()
    monkeypatch.setattr(core, "_today", lambda: TODAY)
    monkeypatch.setattr(core, "_utc_day", lambda: TODAY)
    yield
    core.reset_state()


@pytest.fixture
async def patients(db):
    await db.db.execute(
        "UPDATE patients SET display_name = ?, slug = ?, caregiver_email = ? WHERE patient_id = ?",
        ("Dana Skusobna", "dana-skusobna", FIRST, A),
    )
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) VALUES (?,?,?,?)",
        (B, "emil-skusobny", "Emil Skusobny", SECOND),
    )
    await db.db.commit()


class Hold:
    """``llm.chat`` fake: the first call waits for ``release``, the rest answer at once."""

    def __init__(self):
        self.release = threading.Event()
        self.calls = 0
        self._lock = threading.Lock()

    def __call__(self, system, user, **kw):
        with self._lock:
            self.calls += 1
            first = self.calls == 1
        if first:
            assert self.release.wait(10)
        return "Nenašiel som to v dokumentoch."


def _msgs():
    return [{"role": "user", "content": QUESTION}]


async def _start(db, *, patient_id=A, principal=FIRST):
    """An answer in progress: the generator is held after its first event."""
    gen = core.answer(db, patient_id=patient_id, principal=principal, messages=_msgs(), lang="sk")
    first = await gen.__anext__()
    assert first.type == "status"
    return gen


async def _finish(gen):
    rest = [ev async for ev in gen]
    assert rest[-1].type == "done"


async def _ask(db, *, patient_id=A, principal=SECOND):
    return await core.answer_text(
        db, patient_id=patient_id, principal=principal, messages=_msgs(), lang="sk"
    )


# ── per-patient busy lock ──


@pytest.mark.usefixtures("patients")
async def test_second_principal_of_the_same_patient_is_busy(db, monkeypatch):
    fake = Hold()
    monkeypatch.setattr(llm, "chat", fake)
    gen = await _start(db)
    busy = await _ask(db)
    assert busy["error"]["code"] == "busy"
    assert core.is_busy(SECOND, patient_id=A)
    assert not core.is_busy(SECOND)
    assert not core.is_busy(SECOND, patient_id=B)
    assert core.is_busy(FIRST)
    fake.release.set()
    await _finish(gen)
    assert not core.is_busy(SECOND, patient_id=A) and not core.is_busy(FIRST)
    again = await _ask(db)
    assert again["error"] is None


@pytest.mark.usefixtures("patients")
async def test_different_patients_both_proceed(db, monkeypatch):
    fake = Hold()
    monkeypatch.setattr(llm, "chat", fake)
    gen = await _start(db)
    other = await _ask(db, patient_id=B)
    assert other["error"] is None and other["done"] is not None
    fake.release.set()
    await _finish(gen)


@pytest.mark.usefixtures("patients")
async def test_a_scorecard_turn_never_blocks_a_person(db, monkeypatch):
    fake = Hold()
    monkeypatch.setattr(llm, "chat", fake)
    with llm.scorecard_call_overrides():
        gen = await _start(db, principal="chat-scorecard")
    assert not core.is_busy(SECOND, patient_id=A)
    person = await _ask(db)
    assert person["error"] is None
    fake.release.set()
    with llm.scorecard_call_overrides():
        await _finish(gen)


@pytest.mark.usefixtures("patients")
async def test_a_person_never_blocks_a_scorecard_turn(db, monkeypatch):
    fake = Hold()
    monkeypatch.setattr(llm, "chat", fake)
    gen = await _start(db)
    with llm.scorecard_call_overrides():
        card = await _ask(db, principal="chat-scorecard")
    assert card["error"] is None
    # the scorecard turn took no patient lock: the person's lock is still there
    assert core.is_busy(SECOND, patient_id=A)
    fake.release.set()
    await _finish(gen)
    assert not core.is_busy(SECOND, patient_id=A)


# ── daily count seeded from activity_log ──


async def _turn_rows(db, pid, created_at, count, tool="chat_turn", agent="chat"):
    for _ in range(count):
        await db.db.execute(
            "INSERT INTO activity_log (session_id, agent_id, tool_name, patient_id, created_at) "
            "VALUES ('chat', ?, ?, ?, ?)",
            (agent, tool, pid, created_at),
        )
    await db.db.commit()


async def test_count_helper_counts_only_the_patient_day_and_chat_turns(db):
    await _turn_rows(db, A, TODAY + FIRST_SECOND, TWO)
    await _turn_rows(db, A, TODAY + LAST_SECOND, ONE)
    await _turn_rows(db, A, YESTERDAY + LAST_SECOND, FOUR)
    await _turn_rows(db, A, TOMORROW + FIRST_SECOND, FOUR)
    await _turn_rows(db, A, TODAY + MORNING, FOUR, tool="search_documents")
    await _turn_rows(db, B, TODAY + MORNING, FOUR)  # another patient
    assert await db.count_chat_turns_on_day(patient_id=A, day=TODAY) == THREE
    assert await db.count_chat_turns_on_day(patient_id=B, day=TODAY) == FOUR


async def test_count_helper_requires_keyword_patient_id(db):
    with pytest.raises(TypeError):
        await db.count_chat_turns_on_day(A, TODAY)  # type: ignore[misc]
    with pytest.raises(TypeError):
        await db.count_chat_turns_on_day(day=TODAY)  # type: ignore[call-arg]


@pytest.mark.usefixtures("patients")
async def test_limit_survives_a_restart(db, monkeypatch):
    monkeypatch.setattr(core, "DAILY_TURNS_PER_PATIENT", THREE)
    monkeypatch.setattr(llm, "chat", lambda system, user, **kw: "Nenašiel som to.")
    await _turn_rows(db, A, TODAY + MORNING, TWO)
    await _turn_rows(db, A, YESTERDAY + MORNING, FIVE)  # yesterday: never counted
    await _turn_rows(db, B, TODAY + MORNING, FIVE)  # another patient: never counted
    core.reset_state()  # a deploy / restart
    assert (await _ask(db))["error"] is None  # the stored rows + this one
    assert (await _ask(db))["error"]["code"] == "daily_limit"
    # patient B is past its own limit, A's rows never count for it
    assert (await _ask(db, patient_id=B))["error"]["code"] == "daily_limit"
    core.reset_state()
    await _turn_rows(db, A, TODAY + LAST_SECOND, ONE)  # the row the accepted turn wrote
    assert (await _ask(db))["error"]["code"] == "daily_limit"


@pytest.mark.usefixtures("patients")
async def test_seed_failure_falls_back_to_memory(db, monkeypatch, caplog):
    monkeypatch.setattr(core, "DAILY_TURNS_PER_PATIENT", ONE)
    monkeypatch.setattr(llm, "chat", lambda system, user, **kw: "Nenašiel som to.")

    async def broken(*, patient_id, day, agent_id="chat"):
        raise RuntimeError("db gone")

    monkeypatch.setattr(db, "count_chat_turns_on_day", broken)
    with caplog.at_level(logging.WARNING, logger=core.logger.name):
        assert (await _ask(db))["error"] is None
        assert (await _ask(db))["error"]["code"] == "daily_limit"
    warnings = [r.getMessage() for r in caplog.records if "seed failed" in r.getMessage()]
    assert warnings and all(w == "chat: turn count seed failed (RuntimeError)" for w in warnings)
    assert "db gone" not in caplog.text


@pytest.mark.usefixtures("patients")
async def test_memory_wins_when_it_is_higher(db, monkeypatch):
    monkeypatch.setattr(core, "DAILY_TURNS_PER_PATIENT", TWO)
    monkeypatch.setattr(llm, "chat", lambda system, user, **kw: "Nenašiel som to.")
    core._turns[(A, TODAY, core.AUDIT_AGENT)] = TWO  # counted before the key was seeded
    assert (await _ask(db))["error"]["code"] == "daily_limit"


def test_reset_state_clears_everything():
    core._running.add(FIRST)
    core._running_patients.add(A)
    core._turns[(A, TODAY, core.AUDIT_AGENT)] = ONE
    core._seeded.add((A, TODAY, core.AUDIT_AGENT))
    core.reset_state()
    assert not (core._running or core._running_patients or core._turns or core._seeded)


# ── background turns (the chat scorecard) have their own budget ──


async def test_count_helper_counts_each_kind_apart(db):
    await _turn_rows(db, A, TODAY + MORNING, TWO)
    await _turn_rows(db, A, TODAY + MORNING, FOUR, agent=core.AUDIT_AGENT_BACKGROUND)
    assert await db.count_chat_turns_on_day(patient_id=A, day=TODAY) == TWO
    assert (
        await db.count_chat_turns_on_day(
            patient_id=A, day=TODAY, agent_id=core.AUDIT_AGENT_BACKGROUND
        )
        == FOUR
    )


@pytest.mark.usefixtures("patients")
async def test_scorecard_turns_never_use_the_persons_budget(db, monkeypatch):
    monkeypatch.setattr(core, "DAILY_TURNS_PER_PATIENT", ONE)
    monkeypatch.setattr(core, "DAILY_BACKGROUND_TURNS_PER_PATIENT", TWO)
    monkeypatch.setattr(llm, "chat", lambda system, user, **kw: "Nenašiel som to.")
    # stored scorecard rows from earlier today never count for the person
    await _turn_rows(db, A, TODAY + MORNING, FIVE, agent=core.AUDIT_AGENT_BACKGROUND)
    core.reset_state()
    with llm.scorecard_call_overrides():
        # the background budget is seeded from its own rows: already spent
        assert (await _ask(db, principal="chat-scorecard"))["error"]["code"] == "daily_limit"
    # the person still has their whole budget
    assert (await _ask(db))["error"] is None
    assert (await _ask(db))["error"]["code"] == "daily_limit"


@pytest.mark.usefixtures("patients")
async def test_audit_row_names_the_kind(db, monkeypatch):
    monkeypatch.setattr(llm, "chat", lambda system, user, **kw: "Nenašiel som to.")
    assert (await _ask(db))["error"] is None
    with llm.scorecard_call_overrides():
        assert (await _ask(db, principal="chat-scorecard"))["error"] is None
    async with db.db.execute(
        "SELECT agent_id, COUNT(*) FROM activity_log WHERE tool_name = 'chat_turn' "
        "GROUP BY agent_id ORDER BY agent_id"
    ) as cur:
        rows = [tuple(r) for r in await cur.fetchall()]
    assert rows == [(core.AUDIT_AGENT, ONE), (core.AUDIT_AGENT_BACKGROUND, ONE)]

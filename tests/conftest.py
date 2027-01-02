"""Shared test fixtures."""

import os

# FastMCP's startup banner asks PyPI for a newer version once its local cache
# is older than a few hours; tests that run ``server.main()`` then hit the
# network guard (and only on the day the cache expired). Off for every test.
os.environ["FASTMCP_CHECK_FOR_UPDATES"] = "off"

import pytest  # noqa: E402

from oncofiles.database import Database
from oncofiles.patient_middleware import _current_patient_id
from tests import network_guard, signal_guard

# Installed at import, before collection, so module-level code is covered too.
network_guard.install()
signal_guard.install()

PRIMARY_TEST_UUID = "00000000-0000-4000-8000-000000000001"


@pytest.fixture(scope="session", autouse=True)
def _no_network_session():
    """Tests cannot open non-loopback connections (see ``tests/network_guard.py``).

    Process-wide patch of the socket entry points, so it also holds in
    ``asyncio.to_thread`` workers and every other thread. No opt-out marker.
    """
    network_guard.install()
    yield
    network_guard.uninstall()


@pytest.fixture(scope="session", autouse=True)
def _feature_gated_tools_on():
    """Feature-gated MCP tools (``tool_surface.FEATURE_GATED_TOOLS``, #1408)
    are listed in tests by default, so the surface locks (every tool
    classified, user list == USER_TOOLS) see them. Their switched-off
    behaviour (hidden, refused) is locked in ``tests/test_1408_artifact_registry.py``
    with ``monkeypatch.delenv``. Session scope: set before module fixtures."""
    import os

    from oncofiles.artifacts import ENABLED_ENV
    from oncofiles.health_facts import ALLOWLIST_ENV as HEALTH_FACTS_ALLOWLIST
    from oncofiles.health_facts import ENABLED_ENV as HEALTH_FACTS_ENV

    # #1560: the health-facts tools too (their switched-off behaviour is locked
    # in tests/test_health_facts_tools.py)
    names = (ENABLED_ENV, HEALTH_FACTS_ENV, HEALTH_FACTS_ALLOWLIST)
    old = {name: os.environ.get(name) for name in names}
    os.environ[ENABLED_ENV] = "true"
    os.environ[HEALTH_FACTS_ENV] = "true"
    os.environ.pop(HEALTH_FACTS_ALLOWLIST, None)
    yield
    for name, value in old.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


@pytest.fixture(scope="session", autouse=True)
def _operator_token_from_test_clients():
    """Test clients are not loopback peers, and many tests call with the
    operator token: they run with ``OPERATOR_TOKEN_PUBLIC=true``.
    ``tests/test_operator_token_gate.py`` turns the gate on and locks it."""
    import os

    from oncofiles.operator_token_gate import PUBLIC_ENV

    old = os.environ.get(PUBLIC_ENV)
    os.environ[PUBLIC_ENV] = "true"
    yield
    if old is None:
        os.environ.pop(PUBLIC_ENV, None)
    else:
        os.environ[PUBLIC_ENV] = old


@pytest.fixture(scope="session", autouse=True)
def _no_umask_from_server_main():
    """A test calling ``server.main()`` leaves the umask of its worker and the
    checkout's data folder alone; ``tests/test_data_modes.py`` tests the real one."""
    from oncofiles import data_modes

    real = data_modes.tighten
    data_modes.tighten = lambda: 0
    yield
    data_modes.tighten = real


@pytest.fixture(scope="session", autouse=True)
def _pdf_render_in_process():
    """Tests render PDFs / images in-process (``PDF_RENDER_ISOLATION=off``), so
    their monkeypatches of ``extract`` / ``doc_thumbnails`` reach the render;
    ``tests/test_pdf_child.py`` turns the child on and locks it."""
    import os

    from oncofiles.curated.pdf_child import ISOLATION_ENV

    old = os.environ.get(ISOLATION_ENV)
    os.environ[ISOLATION_ENV] = "off"
    yield
    if old is None:
        os.environ.pop(ISOLATION_ENV, None)
    else:
        os.environ[ISOLATION_ENV] = old


@pytest.fixture(autouse=True)
def _no_network():
    """Fail the test that tried to reach the network, even when the code under
    test swallowed the guard's exception (a broad ``except Exception`` around
    I/O is common here). The message names the call and host/port only.

    A test may replace the socket functions itself through monkeypatch, which
    restores the guard; ``install()`` at the start of every test puts it back
    if anything else left it off.
    """
    network_guard.install()
    # No drain here: a refusal recorded during collection, or by a thread that
    # outlived the previous test, must fail a test instead of vanishing.
    yield
    message = network_guard.failure_message()
    if message:
        pytest.fail(message, pytrace=False)


@pytest.fixture(scope="session", autouse=True)
def _no_self_signal_session():
    """Tests cannot signal the pytest process itself (``tests/signal_guard.py``,
    #1213): a production ``os.kill(os.getpid(), SIGTERM)`` or uvicorn's
    re-raised signal used to end the run with exit 143 and no summary."""
    signal_guard.install()
    yield
    leftover = signal_guard.take()
    signal_guard.uninstall()
    if leftover:
        # Sent after the last test's teardown: still a failure, never silent.
        print("\n" + signal_guard.failure_message(leftover))
        pytest.exit("signal aimed at the pytest process after the last test", returncode=1)


@pytest.fixture
def self_signals():
    """Records of signals a test aimed at the pytest process (blocked, not
    delivered). Taking this fixture means the test checks them itself; the
    autouse guard then does not fail it."""
    records: list[signal_guard.SelfSignal] = []

    class _Recorder:
        def take(self) -> list[signal_guard.SelfSignal]:
            records.extend(signal_guard.take())
            return list(records)

    yield _Recorder()
    signal_guard.take()


@pytest.fixture(autouse=True)
def _no_self_signal(request):
    """Fail the test whose code (or a thread it left behind) sent a terminating
    signal to the pytest process, unless it took ``self_signals``."""
    signal_guard.install()
    # No drain at setup: a signal sent between tests fails the next test.
    yield
    records = signal_guard.take()
    if records and "self_signals" not in request.fixturenames:
        pytest.fail(signal_guard.failure_message(records), pytrace=False)


@pytest.fixture(autouse=True)
def _memory_ceiling_off_real_rss():
    """``/health`` runs the #1012 hard memory ceiling on the REAL process RSS.
    Without a container limit the levels are the old defaults (hundreds of
    MB), which a long pytest run passes, so any test reaching ``/health``
    triggered the SIGTERM path (#1213). Levels far above any test RSS by
    default; the ceiling tests reset and set their own levels."""
    from oncofiles import memory_ceiling

    memory_ceiling._reset_for_tests(
        {memory_ceiling.CEILING_ENV: str(10**9), memory_ceiling.LAST_RESORT_ENV: str(2 * 10**9)}
    )
    yield
    memory_ceiling._reset_for_tests()


def pytest_sessionstart(session):
    """In CI the dashboard JS tests must run: without ``node`` they skip, and
    36 of them would pass unnoticed (#1537). Locally a skip stays a skip."""
    import shutil

    if os.environ.get("CI") == "true" and shutil.which("node") is None:
        raise pytest.UsageError("node is not installed: CI must run the JS tests (#1537)")


@pytest.fixture(autouse=True)
def _ample_free_disk(monkeypatch):
    """The holding store and the quarantine refuse a write when the REAL
    filesystem has less than their free-space margin (tens of GiB), so on a
    machine with less free disk dozens of tests failed with ``disk_low``
    (#1537). Tests see an ample free space; the guard tests set their own."""
    from oncofiles import holding_store, inbound_quarantine

    monkeypatch.setattr(holding_store, "_free_bytes", lambda: 10**15)
    monkeypatch.setattr(inbound_quarantine, "_free_bytes", lambda: 10**15)


@pytest.fixture(autouse=True)
def _reset_anthropic_client():
    """Reset shared Anthropic client singleton so test mocks take effect."""
    import oncofiles.enhance

    oncofiles.enhance._shared_client = None
    yield
    oncofiles.enhance._shared_client = None


@pytest.fixture(scope="session", autouse=True)
def _sse_drain_off_session():
    """sse-starlette's shutdown flag is process-global (#1210).

    ``AppStatus.should_exit`` is a class attribute that nothing ever resets: a
    poller started by the first SSE response watches the uvicorn server that
    owns SIGTERM and flips the flag when that server's ``should_exit`` is set.
    A test server's teardown on a busy runner gave the poller time to see it,
    and every later SSE response in the process (each MCP POST answer) then
    returned without a byte ("ASGI callable returned without completing
    response"), so the next MCP client waited out its timeout and failed with
    ``McpError``. The graceful drain is for real deployments; test servers
    close their own clients first, so it is switched off for the session.
    """
    from sse_starlette.sse import AppStatus

    before = AppStatus.enable_automatic_graceful_drain  # a bool attribute
    AppStatus.disable_automatic_graceful_drain()
    yield
    AppStatus.enable_automatic_graceful_drain = before


@pytest.fixture(autouse=True)
def _reset_sse_shutdown_flag():
    """Every test starts with a clear sse-starlette shutdown flag (#1210)."""
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit = False
    yield
    AppStatus.should_exit = False


# Module-level state of ``oncofiles.tools.curated`` that one test can leave
# behind for the next (#893, #823): the shutdown flag (set by every lifespan
# shutdown and by tests of the stop path), the job registries a "another job
# is active" check reads, per-patient scheduling state and the in-process
# caches. A new module-level registry there belongs in one of these lists;
# ``tests/test_curated_state_reset.py`` fails when one is missing.
CURATED_CLEARED = (
    "_runs", "_restoring", "_readme_births", "_auto_no_dob", "_extract_cache", "_propose_cache",
    "_text_reviews", "_backfill_failures", "_inflight_pages", "_new_records_pages",
    "_patient_locks", "_watch",
    "_empty_streak", "_probe_stats", "_import_done", "_onboarding", "_startup_index_stats",
    "_reocr_jobs", "_inbox_snapshots", "_job_history", "_startup_index_clock",
)  # fmt: skip
CURATED_SCALARS = {
    "_last_probe_at": None, "_onboarding_active": None, "_round_no": 0,
    "_nightly_retry": None, "_nightly_retry_outcome": None,
}  # fmt: skip
CURATED_COUNTERS = ("_dry_runs", "_nightly_retry_counts")  # every value back to zero


def reset_curated_state() -> None:
    import sys

    tool = sys.modules.get("oncofiles.tools.curated")
    if tool is None:  # not imported yet: nothing to reset, and no import cost
        return
    tool._stopping.clear()
    for name in CURATED_CLEARED:
        getattr(tool, name).clear()
    for name, value in CURATED_SCALARS.items():
        setattr(tool, name, value)
    for name in CURATED_COUNTERS:
        counters = getattr(tool, name)
        for key in counters:
            counters[key] = 0


@pytest.fixture(autouse=True)
def _reset_curated_state():
    """Every test starts and ends with clean curated job state (#893, #823):
    a flag or registry entry left by one test made another fail depending on
    the order of the run."""
    reset_curated_state()
    yield
    reset_curated_state()


@pytest.fixture(autouse=True)
def _cloud_ai_configured(monkeypatch):
    """Tests run as a server with cloud AI switched on AND a key (#618 guard passes).

    Production defaults to ``CLOUD_AI_ENABLED=false``; here the flag and
    ``config.ANTHROPIC_API_KEY`` are set — the values the guard reads at call
    time. The clients themselves are still built from the empty module-level
    key copies, so an unmocked API call still fails locally instead of
    reaching the network. ``tests/test_cloud_ai_disabled.py`` patches them
    back off to cover the disabled paths.
    """
    monkeypatch.setattr("oncofiles.config.CLOUD_AI_ENABLED", True)
    monkeypatch.setattr("oncofiles.config.ANTHROPIC_API_KEY", "test-key-not-real")


@pytest.fixture
def gmail_calendar_on(monkeypatch):
    """Opt a test into GMAIL_CALENDAR_ENABLED=true (production default is off, #618/#699).

    Deliberately NOT autouse: the default-off behaviour must stay the one
    every other test sees. Tests of the enabled Gmail/Calendar paths request
    this fixture explicitly.
    """
    monkeypatch.setattr("oncofiles.config.GMAIL_CALENDAR_ENABLED", True)


@pytest.fixture(autouse=True)
def _set_patient_context():
    """Seed the test patient's name in the per-patient cache (keyed by PRIMARY_TEST_UUID).

    There is no legacy/default patient (#733): code that parses filenames
    must resolve a patient — explicitly or via the request ContextVar, which
    the `db` fixture (or `request_patient`) sets to PRIMARY_TEST_UUID.
    """
    from oncofiles import patient_context

    original_contexts = dict(patient_context._contexts)
    patient_context._contexts.clear()
    patient_context._contexts[PRIMARY_TEST_UUID] = {"name": "Jana Testova"}

    yield

    patient_context._contexts.clear()
    patient_context._contexts.update(original_contexts)


@pytest.fixture
def request_patient():
    """Bind the request ContextVar to PRIMARY_TEST_UUID for tests without the `db` fixture.

    Stands in for PatientResolutionMiddleware so pure helpers (filename
    parsing) resolve the test patient the same way they do inside a request.
    """
    token = _current_patient_id.set(PRIMARY_TEST_UUID)
    yield PRIMARY_TEST_UUID
    _current_patient_id.reset(token)


@pytest.fixture
async def db():
    """Create an in-memory database for testing."""
    database = Database(":memory:")
    await database.connect()
    await database.migrate()
    # Set the middleware context variable so _get_patient_id() returns the UUID
    token = _current_patient_id.set(PRIMARY_TEST_UUID)
    yield database
    _current_patient_id.reset(token)
    await database.close()


@pytest.fixture
def admin_scope():
    """Promote the in-test caller to admin scope for the duration.

    Use as `pytestmark = pytest.mark.usefixtures("admin_scope")` at the top
    of any test file that exercises cross-patient slug routing — the routing
    mechanism is admin-only behavior under the #497/#498 ACL gate. Tests that
    specifically verify the ACL itself (cross-patient denial) must NOT use
    this fixture.
    """
    from oncofiles.persistent_oauth import _verified_caller_is_admin

    tok = _verified_caller_is_admin.set(True)
    yield
    _verified_caller_is_admin.reset(tok)


@pytest.fixture(autouse=True)
def _reset_curated_cloud_guard():
    """The curated-document cloud guard (#603) is process-global: ids from one
    test's in-memory DB must not refuse another test's documents."""
    from oncofiles.curated import indexer

    yield
    indexer._curated_ids.clear()
    indexer.mark_guard_ready()


@pytest.fixture(autouse=True)
def _ocr_orientation_off(monkeypatch):
    """Page orientation (#609) adds a model call per vision page. Tests of the
    other OCR behaviour count model calls and renders, so it is off here;
    ``tests/test_ocr_orientation_charts.py`` switches it on (the production
    default) and covers it."""
    monkeypatch.setattr("oncofiles.config.OCR_ORIENTATION", "off")

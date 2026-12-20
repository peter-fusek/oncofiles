"""Deterministic test shards for CI (pytest plugin, loaded with ``-p tests.shards``).

CI runs the suite as several parallel jobs. Each job collects the whole suite
and keeps only its own shard. The split is by test FILE, so a module's fixtures
are set up in one job only. Files are balanced by the recorded durations in
``tests/.test_durations.json``: longest processing time first, each file to the
currently lightest shard, ties broken by shard index, and files by name. The
split therefore depends only on the collected file names, the durations file
and the shard count. Every job computes the same assignment, so the shards are
disjoint and together hold every collected test, with no coordination between
the jobs. A file missing from the durations file (a new test file) weighs the
median of the known files. Durations only balance the shards: a stale file
never drops or repeats a test.

Options:
  --shard-count N --shard-index I   keep shard I of N (0-based)
  --store-shard-durations PATH      write per-file seconds (setup + call +
                                    teardown) of this run as JSON, for
                                    refreshing the durations file

Without these options the plugin changes nothing. Under pytest-xdist the
selection hook runs on the controller and on every worker with the same input,
so every worker collects the same tests.
"""

from __future__ import annotations

import json
import statistics
from collections import defaultdict
from pathlib import Path

import pytest

DURATIONS_FILE = Path(__file__).with_name(".test_durations.json")


def file_of(nodeid: str) -> str:
    """The test file of a node id (``tests/test_x.py::T::test`` → ``tests/test_x.py``)."""
    return nodeid.split("::", 1)[0]


def assign(files: list[str], durations: dict[str, float], count: int) -> dict[str, int]:
    """Map each file to a shard index in ``range(count)``. Pure and deterministic."""
    if count < 1:
        raise ValueError("shard count must be at least 1")
    known = [durations[f] for f in files if f in durations and durations[f] > 0]
    default = statistics.median(known) if known else 1.0

    def weight(name: str) -> float:
        value = durations.get(name)
        return value if value is not None and value > 0 else default

    loads = [0.0] * count
    result: dict[str, int] = {}
    for name in sorted(set(files), key=lambda f: (-weight(f), f)):
        index = min(range(count), key=lambda i: (loads[i], i))
        result[name] = index
        loads[index] += weight(name)
    return result


def load_durations(path: Path = DURATIONS_FILE) -> dict[str, float]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise pytest.UsageError(f"{path}: expected a JSON object of file -> seconds")
    return {str(k): float(v) for k, v in data.items() if isinstance(v, int | float)}


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("shards", "deterministic CI shards")
    group.addoption("--shard-count", type=int, default=None)
    group.addoption("--shard-index", type=int, default=None)
    group.addoption("--store-shard-durations", default=None)


def _shard(config: pytest.Config) -> tuple[int, int] | None:
    count = config.getoption("--shard-count")
    index = config.getoption("--shard-index")
    if count is None and index is None:
        return None
    if count is None or index is None or count < 1 or not 0 <= index < count:
        raise pytest.UsageError("--shard-count N and --shard-index I with 0 <= I < N go together")
    return index, count


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    shard = _shard(config)
    if shard is None:
        return
    index, count = shard
    plan = assign([file_of(i.nodeid) for i in items], load_durations(), count)
    keep, drop = [], []
    for item in items:
        (keep if plan[file_of(item.nodeid)] == index else drop).append(item)
    if drop:
        config.hook.pytest_deselected(items=drop)
    items[:] = keep


_seconds: dict[str, float] = defaultdict(float)


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    _seconds[file_of(report.nodeid)] += report.duration


def pytest_sessionfinish(session: pytest.Session) -> None:
    path = session.config.getoption("--store-shard-durations")
    # Only the process that saw every report writes (the xdist controller, or
    # the only process without xdist); a worker has ``workerinput``.
    if not path or hasattr(session.config, "workerinput") or not _seconds:
        return
    data = {name: round(sec, 3) for name, sec in sorted(_seconds.items())}
    Path(path).write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")

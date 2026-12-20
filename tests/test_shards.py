"""The CI shard split (``tests/shards.py``): disjoint, complete, deterministic."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests import shards

FILES = [f"tests/test_{n}.py" for n in "abcdefghij"]
DURATIONS = {f: float(i + 1) for i, f in enumerate(FILES)}


SHARD_COUNTS = tuple(range(1, 8))


@pytest.mark.parametrize("count", SHARD_COUNTS)
def test_every_file_in_exactly_one_shard(count):
    plan = shards.assign(FILES, DURATIONS, count)
    assert set(plan) == set(FILES)
    assert set(plan.values()) <= set(range(count))


def test_same_input_same_plan_whatever_the_order():
    one = shards.assign(FILES, DURATIONS, 3)
    two = shards.assign(list(reversed(FILES)) + FILES[:2], DURATIONS, 3)
    assert one == two


def test_balanced_by_duration():
    plan = shards.assign(FILES, DURATIONS, 2)
    loads = [sum(DURATIONS[f] for f, s in plan.items() if s == i) for i in range(2)]
    assert abs(loads[0] - loads[1]) <= max(DURATIONS.values())


def test_unknown_and_missing_durations_still_assign_everything():
    plan = shards.assign([*FILES, "tests/test_new.py"], {}, 3)
    assert len(plan) == len(FILES) + 1
    assert set(plan.values()) == set(range(3))


def test_bad_count_refused():
    with pytest.raises(ValueError):
        shards.assign(FILES, DURATIONS, 0)


def test_file_of_node_ids():
    assert shards.file_of("tests/test_x.py::T::test_y[a::b]") == "tests/test_x.py"
    assert shards.file_of("tests/test_x.py") == "tests/test_x.py"


def test_durations_file_names_real_test_files():
    data = json.loads(shards.DURATIONS_FILE.read_text(encoding="utf-8"))
    root = Path(__file__).resolve().parent.parent
    assert data, "the durations file is empty"
    for name, seconds in data.items():
        assert re.fullmatch(r"tests/[\w/]+\.py", name), name
        assert isinstance(seconds, int | float) and seconds >= 0, name
    # A renamed or removed file only costs balance, never coverage; keep the
    # file reasonably fresh anyway (refresh: see the module docstring).
    stale = [n for n in data if not (root / n).exists()]
    assert len(stale) <= max(5, len(data) // 20), stale


def _run(tmp_path, *args):
    root = Path(__file__).resolve().parent.parent
    env = {**os.environ, "PYTHONPATH": str(root)}
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "tests.shards",
            "-p",
            "no:cacheprovider",
            "-q",
            *args,
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_shard_options_must_come_together(tmp_path):
    (tmp_path / "test_one.py").write_text("def test_a(): pass\n")
    result = _run(tmp_path, "--shard-count", "2")
    assert result.returncode == pytest.ExitCode.USAGE_ERROR


def test_shards_partition_a_collected_suite(tmp_path):
    for n in range(6):
        body = "\n".join(f"def test_{k}(): pass" for k in range(n + 1))
        (tmp_path / f"test_m{n}.py").write_text(body + "\n")
    seen: list[str] = []
    for index in range(3):
        result = _run(tmp_path, "--shard-count", "3", "--shard-index", str(index), "--collect-only")
        assert result.returncode == 0, result.stdout + result.stderr
        seen += [line for line in result.stdout.splitlines() if "::test_" in line]
    assert len(seen) == sum(range(1, 7))
    assert len(set(seen)) == len(seen)

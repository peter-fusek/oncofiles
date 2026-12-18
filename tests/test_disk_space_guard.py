"""Tests for disk_space.ensure_free (fail-closed table, #1471).

Monkeypatch shutil.disk_usage inside oncofiles.disk_space; no real disk
assumptions.  Lock test: every future change to ensure_free must keep these
cases passing.
"""

from __future__ import annotations

import errno
import shutil
from pathlib import Path

import pytest

from oncofiles import disk_space

_DiskUsage = type(shutil.disk_usage("/tmp"))  # the namedtuple class


def _usage(total: int, used: int, free: int) -> object:
    """Return a disk_usage namedtuple with the given values."""
    return _DiskUsage(total=total, used=used, free=free)


class TestFreeSpaceEqualMinFree:
    """Case 1a: free space equal to min_free → no exception."""

    def test_exact_min_free_succeeds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        min_free = 1_000_000
        monkeypatch.setattr(
            shutil, "disk_usage", lambda path: _usage(2_000_000, 1_000_000, min_free)
        )
        result = disk_space.ensure_free(Path("/fake"), min_free=min_free)
        assert result is None


class TestFreeSpaceOneByteLess:
    """Case 1b: one byte less than min_free → OSError(ENOSPC)."""

    def test_one_byte_below_raises_enospc(self, monkeypatch: pytest.MonkeyPatch) -> None:
        min_free = 1_000_000
        monkeypatch.setattr(
            shutil, "disk_usage", lambda path: _usage(2_000_001, 1_000_001, min_free - 1)
        )
        with pytest.raises(OSError) as exc_info:
            disk_space.ensure_free(Path("/fake"), min_free=min_free)
        assert exc_info.value.errno == errno.ENOSPC


class TestPlentyFree:
    """Case 2: plenty free → returns None."""

    def test_plenty_free_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        min_free = 1_000_000
        monkeypatch.setattr(
            shutil, "disk_usage", lambda path: _usage(10_000_000, 1_000_000, 9_000_000)
        )
        result = disk_space.ensure_free(Path("/fake"), min_free=min_free)
        assert result is None


class TestDefaultMinFree:
    """Case 4: the default min_free is TMP_MIN_FREE_BYTES = 5 GiB."""

    def test_tmp_min_free_bytes_is_5_gib(self) -> None:
        assert disk_space.TMP_MIN_FREE_BYTES == 5 * 1024**3


class TestDiskUsageRaisesOSError:
    """Case 3: disk_usage raises OSError (e.g. FileNotFoundError) → fail closed."""

    def test_disk_usage_oserror_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            shutil,
            "disk_usage",
            lambda path: (_ for _ in ()).throw(FileNotFoundError("no such mount")),  # type: ignore[union-attr]
        )
        with pytest.raises(OSError) as exc_info:
            disk_space.ensure_free(Path("/nonexistent"))
        assert exc_info.value.errno == errno.ENOSPC


class TestErrorMessageNoPath:
    """Case 5: error message does not contain the path."""

    def test_error_message_excludes_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        marker = "UNIQUE_MARKER_XK9Z2Q"
        monkeypatch.setattr(shutil, "disk_usage", lambda path: _usage(100, 90, 5))
        with pytest.raises(OSError) as exc_info:
            disk_space.ensure_free(Path(f"/{marker}/data"))
        assert marker not in str(exc_info.value)

"""The container's memory limit from its cgroup (stdlib only, no other
oncofiles import: ``memory_check_loop`` / ``memory_ceiling`` and the isolated
PDF child's parent both read it)."""

from __future__ import annotations

from pathlib import Path

CGROUP_V2_MAX = Path("/sys/fs/cgroup/memory.max")
CGROUP_V1_LIMIT = Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")
# cgroup v1 reports "no limit" as a huge page-aligned number
_V1_UNLIMITED_BYTES = 1 << 60


def parse_cgroup_v2(text: str | None) -> int | None:
    """Bytes of a v2 ``memory.max``; None for ``max``, empty or garbage."""
    raw = (text or "").strip()
    if not raw or raw == "max":
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def parse_cgroup_v1(text: str | None) -> int | None:
    """Bytes of a v1 ``memory.limit_in_bytes``; None for unlimited or garbage."""
    try:
        value = int((text or "").strip())
    except ValueError:
        return None
    return value if 0 < value < _V1_UNLIMITED_BYTES else None


def _read(path: Path) -> str | None:
    try:
        return path.read_text()
    except OSError:
        return None


def cgroup_limit_bytes(unified: Path = CGROUP_V2_MAX, legacy: Path = CGROUP_V1_LIMIT) -> int | None:
    """The container memory limit: v2 first, then v1; None when none is set."""
    if unified.exists():
        return parse_cgroup_v2(_read(unified))
    return parse_cgroup_v1(_read(legacy))

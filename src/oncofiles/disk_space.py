"""Free-space guard for temporary files on the data volume (security review
2026-12-15): the SQLite DB shares the volume with ``tmp-ingest``, so a large
upload or video must never fill it. Stdlib only."""

from __future__ import annotations

import errno
import shutil
from pathlib import Path

# Room always left on the data volume for the DB and its WAL.
TMP_MIN_FREE_BYTES = 5 * 1024 * 1024 * 1024


def ensure_free(path: Path, *, min_free: int = TMP_MIN_FREE_BYTES) -> None:
    """Raise ``OSError(ENOSPC)`` when ``path``'s filesystem has less than
    ``min_free`` bytes free; a failed check counts as too little (fail closed)."""
    try:
        free = shutil.disk_usage(path).free
    except OSError:
        free = 0
    if free < min_free:
        raise OSError(errno.ENOSPC, "data volume low on free space (tmp-ingest refused)")

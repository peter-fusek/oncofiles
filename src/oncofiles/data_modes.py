"""The data folder and the database belong to the app's own user alone.

Called once at process start (``server.main``), before the database is opened:
``umask 077`` for every file the process creates later, and one chmod of what
exists already: the data folder 0700, the database file and its ``-wal`` /
``-shm`` 0600 (SQLite gives those two the mode of the main file).

Only ``config.DATA_DIR`` is changed as a folder: ``DATABASE_PATH`` may lie in a
shared place. A failure never stops the start; it is logged by exception class.
"""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

logger = logging.getLogger(__name__)

UMASK = 0o077
DIR_MODE = 0o700
FILE_MODE = 0o600


def _set(path: Path, mode: int, is_kind) -> bool:
    """True when the mode had to be changed. A missing path or another kind of
    file (a link included) is left alone."""
    try:
        now = path.lstat().st_mode
        if not is_kind(now) or stat.S_IMODE(now) == mode:
            return False
        path.chmod(mode)
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.warning("data files: mode not set (%s)", type(exc).__name__)
        return False


def tighten() -> int:
    """Set the umask and the modes; the number of paths that were changed."""
    from oncofiles import config

    os.umask(UMASK)
    db = Path(config.DATABASE_PATH)
    changed = _set(Path(config.DATA_DIR), DIR_MODE, stat.S_ISDIR)
    for path in (db, db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm")):
        changed += _set(path, FILE_MODE, stat.S_ISREG)
    if changed:
        logger.info("data files: owner-only modes set on %d paths", changed)
    return changed

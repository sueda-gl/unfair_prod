# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/hermes_state.py
# Modifications:
#   - get_tilegame_home() mirrors hermes_constants.get_hermes_home (env override,
#     default ~/.tilegame, simplified — no profile-fallback warning machinery).
#   - apply_wal_with_fallback() copied verbatim in spirit from
#     hermes_state.py:128-183 (WAL with DELETE fallback for NFS/SMB/FUSE);
#     dropped the dedup-warning logic since we only open one DB.
#   - Drops Hermes' application-level retry/jitter loop (hermes_state.py:375-425):
#     single-process v1 doesn't have the multi-writer convoy it solves. If we ever
#     run multiple processes against the same state.db we'll vendor it then.
"""SQLite connection setup for the tilegame-harness state DB.

Owns:
- DB path resolution (``TILEGAME_HOME`` env var, default ``~/.tilegame/state.db``).
- WAL journal mode with DELETE fallback for networked filesystems (NFS, SMB,
  some FUSE mounts) — see hermes_state.py:40-58 for the rationale.
- Foreign-key enforcement.
- Schema initialization via :mod:`harness.state.migrations`.

The opened connection is configured for cross-thread use (``check_same_thread=False``)
because the loop, gateway, and peer bus all share one ``SessionDB`` instance. The
``SessionDB`` class (see :mod:`harness.state.session`) wraps a threading lock around
every connection use, so cross-thread safety is enforced there.
"""

import logging
import os
import sqlite3
from pathlib import Path

from harness.state.migrations import migrate

logger = logging.getLogger(__name__)


# Markers from hermes_state.py:54-58 — these substrings appear in
# OperationalError messages when SQLite cannot enable WAL on the underlying
# filesystem. NFS/SMB/CIFS raise ``locking protocol`` (SQLITE_PROTOCOL);
# some FUSE mounts raise ``not authorized``; flaky network FS raise
# ``disk i/o error`` during WAL setup. On any of these we fall back to
# DELETE journal mode (the pre-WAL default), which works everywhere at the
# cost of reduced concurrency.
_WAL_INCOMPAT_MARKERS = (
    "locking protocol",
    "not authorized",
    "disk i/o error",
)


def get_tilegame_home() -> Path:
    """Return the tilegame harness home directory.

    Mirrors hermes_constants.get_hermes_home (file:42-100): reads
    ``TILEGAME_HOME`` env var, falls back to ``~/.tilegame``. Simplified —
    no profile machinery (we don't have profiles in v1).
    """
    val = os.environ.get("TILEGAME_HOME", "").strip()
    if val:
        return Path(val).expanduser()
    return Path.home() / ".tilegame"


def default_db_path() -> Path:
    """Return the default state.db path under ``TILEGAME_HOME``."""
    return get_tilegame_home() / "state.db"


def apply_wal_with_fallback(conn: sqlite3.Connection) -> str:
    """Set ``journal_mode=WAL`` on ``conn``, falling back to DELETE on failure.

    Returns the journal mode actually set (``"wal"`` or ``"delete"``).

    Pattern vendored from hermes_state.py:128-183 — WAL is the desired mode
    (single-writer, multi-reader concurrency via shared-memory mmap), but
    it requires fcntl byte-range locks that don't work on NFS, SMB/CIFS,
    and some FUSE mounts. On those filesystems SQLite raises
    ``OperationalError("locking protocol")``. We catch that specific class
    of error and fall back to DELETE journal mode (the pre-WAL default),
    log a warning, and continue. Unrelated OperationalErrors propagate.

    See https://www.sqlite.org/wal.html for the upstream documentation.
    """
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        return "wal"
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        if not any(marker in msg for marker in _WAL_INCOMPAT_MARKERS):
            raise
        logger.warning(
            "state.db: WAL journal_mode unsupported on this filesystem (%s) — "
            "falling back to journal_mode=DELETE. See "
            "https://www.sqlite.org/wal.html for details.",
            exc,
        )
        conn.execute("PRAGMA journal_mode=DELETE")
        return "delete"


def connect(db_path: Path | None = None) -> sqlite3.Connection:
    """Open and initialize the state DB connection.

    Creates the parent directory if it doesn't exist, opens a connection
    configured for cross-thread use, enables WAL (or falls back to DELETE),
    enables foreign-key enforcement, and runs migrations.

    Callers must serialize access to the returned connection with a lock —
    ``check_same_thread=False`` removes Python's connection-level guard,
    so concurrent use without a lock will corrupt sqlite's cursor state.
    The :class:`harness.state.session.SessionDB` class handles this.
    """
    path = db_path or default_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(
        str(path),
        check_same_thread=False,
        # isolation_level=None puts the connection in autocommit mode so we
        # manage transactions explicitly with BEGIN IMMEDIATE / COMMIT in the
        # SessionDB write path. Pattern from hermes_state.py:346-351.
        isolation_level=None,
        timeout=5.0,
    )
    conn.row_factory = sqlite3.Row
    apply_wal_with_fallback(conn)
    conn.execute("PRAGMA foreign_keys=ON")
    migrate(conn)
    return conn

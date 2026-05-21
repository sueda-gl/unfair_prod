# Tier 4 (greenfield).
# Hermes has no equivalent: it runs one bot identity per process and reads
# the token from env. The harness is multi-tenant — one process serves many
# owners, each with their own pre-created bot identity (e.g.
# ``@tilegame_017_bot``). The pool is a YAML file pre-populated by an admin
# (BotFather / Discord Dev Portal are still manual) and the runtime allocates
# the next free entry when a user signs up.
"""Per-platform bot pool — pre-created bot identities allocated per agent.

Pool file: ``<TILEGAME_HOME>/bot_pool/<platform>.yaml``::

    bots:
      - token: "8893...XXX"
        username: "tilegame_001_bot"
        assigned_to: null        # null = free; agent_id = taken
      - token: "1234...YYY"
        username: "tilegame_002_bot"
        assigned_to: "sue_alex"

For Discord the entry additionally carries ``application_id``.

Atomic IO: every mutation acquires an exclusive flock on a separate
``.lock`` file and writes via temp-file + ``os.rename``. Mirrors the
pattern in :mod:`harness.memory.store` exactly — concurrent
:meth:`BotPool.allocate` calls cannot double-allocate the same bot.
"""

from __future__ import annotations

import logging
import os
import tempfile
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

import yaml

from harness.gateway.config import Platform
from harness.state.db import get_tilegame_home

# fcntl is Unix-only; on Windows use msvcrt for file locking — same
# import dance as harness/memory/store.py:62-70.
msvcrt = None
try:
    import fcntl
except ImportError:
    fcntl = None
    try:
        import msvcrt
    except ImportError:
        pass

logger = logging.getLogger(__name__)


class BotPoolExhausted(RuntimeError):
    """Raised by :meth:`BotPool.allocate` when no free entries remain."""


@dataclass(frozen=True)
class BotEntry:
    """One row in the pool yaml.

    ``application_id`` is Discord-only. The structural frozen dataclass
    shape mirrors :class:`harness.gateway.owner_registry.OwnerEntry`.
    """

    token: str
    username: str
    application_id: str | None = None
    assigned_to: str | None = None


def _atomic_replace(tmp_path: str, target: str) -> str:
    """Mirror ``harness/memory/store.py:124-133`` — atomic rename preserving symlinks."""
    real_path = os.path.realpath(target) if os.path.islink(target) else target
    os.replace(tmp_path, real_path)
    return real_path


class BotPool:
    """Owns the per-platform pool yaml.

    One :class:`BotPool` per platform. Construct with the path or let the
    constructor derive ``<TILEGAME_HOME>/bot_pool/<platform>.yaml``. The
    file is created empty (``bots: []``) on first construction if it
    doesn't exist; readers therefore never need to special-case missing
    files.

    Concurrency: every mutation reads + writes inside an exclusive file
    lock on a separate ``.lock`` sidecar (so the yaml itself stays
    atomically replaceable). :meth:`allocate` reads under the lock and
    only assigns the *first* still-free entry — two callers can't both
    grab the same bot.
    """

    def __init__(self, platform: Platform, path: Path | None = None):
        self.platform = platform
        if path is None:
            path = get_tilegame_home() / "bot_pool" / f"{platform.value}.yaml"
        self.path = path
        # Create an empty pool on first construction so subsequent reads
        # don't have to special-case "file missing".
        if not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _write_yaml(self.path, [])

    # ------------------------------------------------------------------ #
    # Lookups (no lock — reads are atomic via atomic-rename writes)
    # ------------------------------------------------------------------ #

    def list_entries(self) -> list[BotEntry]:
        """Return every entry in file order."""
        return _read_entries(self.path)

    def list_assigned(self) -> list[BotEntry]:
        """Every entry whose ``assigned_to`` is set."""
        return [e for e in self.list_entries() if e.assigned_to is not None]

    def list_unassigned(self) -> list[BotEntry]:
        """Every entry whose ``assigned_to`` is None."""
        return [e for e in self.list_entries() if e.assigned_to is None]

    def lookup_for_agent(self, agent_id: str) -> BotEntry | None:
        """First entry assigned to ``agent_id`` (or None)."""
        for entry in self.list_entries():
            if entry.assigned_to == agent_id:
                return entry
        return None

    # ------------------------------------------------------------------ #
    # Mutations (under lock)
    # ------------------------------------------------------------------ #

    def allocate(self, agent_id: str) -> BotEntry:
        """Atomically assign the next free bot to ``agent_id``.

        If ``agent_id`` already holds an entry, returns that entry
        unchanged (idempotent — repeated calls don't burn bots).
        Otherwise picks the first ``assigned_to is None`` row, flips it
        to ``agent_id``, and writes the pool back.

        Raises :class:`BotPoolExhausted` when no free entry remains.
        """
        if not agent_id:
            raise ValueError("agent_id is required")

        with self._file_lock():
            entries = _read_entries(self.path)
            # Idempotent — if this agent already has a bot, return it.
            for entry in entries:
                if entry.assigned_to == agent_id:
                    return entry

            for idx, entry in enumerate(entries):
                if entry.assigned_to is None:
                    new_entry = BotEntry(
                        token=entry.token,
                        username=entry.username,
                        application_id=entry.application_id,
                        assigned_to=agent_id,
                    )
                    entries[idx] = new_entry
                    _write_entries(self.path, entries)
                    logger.info(
                        "bot_pool[%s]: allocated @%s to %s",
                        self.platform.value, entry.username, agent_id,
                    )
                    return new_entry

            raise BotPoolExhausted(
                f"bot_pool[{self.platform.value}]: no free bots; add more via "
                f"BotFather / Discord Dev Portal and BotPool.add_bot()"
            )

    def release(self, agent_id: str) -> bool:
        """Free every entry currently held by ``agent_id``. Returns True if any row changed."""
        if not agent_id:
            return False
        with self._file_lock():
            entries = _read_entries(self.path)
            changed = False
            for idx, entry in enumerate(entries):
                if entry.assigned_to == agent_id:
                    entries[idx] = BotEntry(
                        token=entry.token,
                        username=entry.username,
                        application_id=entry.application_id,
                        assigned_to=None,
                    )
                    changed = True
            if changed:
                _write_entries(self.path, entries)
                logger.info(
                    "bot_pool[%s]: released bots from %s",
                    self.platform.value, agent_id,
                )
            return changed

    def add_bot(
        self,
        token: str,
        username: str,
        application_id: str | None = None,
    ) -> BotEntry:
        """Append a new entry to the pool. Used by an admin tool to grow the pool.

        The new entry is unassigned (``assigned_to=None``) — call
        :meth:`allocate` to bind it to an agent.
        """
        if not token:
            raise ValueError("token is required")
        if not username:
            raise ValueError("username is required")

        with self._file_lock():
            entries = _read_entries(self.path)
            new_entry = BotEntry(
                token=token,
                username=username,
                application_id=application_id,
                assigned_to=None,
            )
            entries.append(new_entry)
            _write_entries(self.path, entries)
            logger.info(
                "bot_pool[%s]: added @%s (token suffix ...%s)",
                self.platform.value, username, token[-6:] if len(token) > 6 else token,
            )
            return new_entry

    # ------------------------------------------------------------------ #
    # File locking — mirrors harness/memory/store.py:204-236 exactly
    # ------------------------------------------------------------------ #

    @contextmanager
    def _file_lock(self):
        """Acquire an exclusive flock on a sidecar ``.lock`` file.

        Separate lock file so the yaml itself can still be replaced via
        ``os.replace``. Vendored pattern from
        ``harness/memory/store.py:204-236``.
        """
        lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)

        if fcntl is None and msvcrt is None:
            yield
            return

        fd = open(lock_path, "a+", encoding="utf-8")
        try:
            if fcntl:
                fcntl.flock(fd, fcntl.LOCK_EX)
            else:
                fd.seek(0)
                msvcrt.locking(fd.fileno(), msvcrt.LK_LOCK, 1)
            yield
        finally:
            if fcntl:
                fcntl.flock(fd, fcntl.LOCK_UN)
            elif msvcrt:
                try:
                    fd.seek(0)
                    msvcrt.locking(fd.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            fd.close()


# ---------------------------------------------------------------------------
# Internal yaml helpers — kept module-private; tests reach for BotPool methods.
# ---------------------------------------------------------------------------


def _read_entries(path: Path) -> list[BotEntry]:
    """Parse the yaml and return a list of :class:`BotEntry`.

    Empty / missing file → ``[]``. Malformed rows are logged + skipped —
    one bad row doesn't block the rest, same posture as the owner
    registry loader.
    """
    if not path.exists():
        return []
    try:
        with open(path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    except yaml.YAMLError as exc:
        logger.error("bot_pool yaml at %s is malformed: %s", path, exc)
        return []

    if not isinstance(data, dict):
        logger.warning("bot_pool yaml at %s has unexpected top-level type", path)
        return []

    raw = data.get("bots") or []
    if not isinstance(raw, list):
        logger.warning("bot_pool yaml 'bots' is not a list at %s", path)
        return []

    entries: list[BotEntry] = []
    for idx, row in enumerate(raw):
        if not isinstance(row, dict):
            logger.warning("bot_pool yaml row %d is not a mapping; skipping", idx)
            continue
        token = str(row.get("token", "")).strip()
        username = str(row.get("username", "")).strip()
        if not token or not username:
            logger.warning("bot_pool yaml row %d missing token/username; skipping", idx)
            continue
        application_id = row.get("application_id")
        if application_id is not None:
            application_id = str(application_id).strip() or None
        assigned_to = row.get("assigned_to")
        if assigned_to is not None:
            assigned_to = str(assigned_to).strip() or None
        entries.append(
            BotEntry(
                token=token,
                username=username,
                application_id=application_id,
                assigned_to=assigned_to,
            )
        )
    return entries


def _entry_to_dict(entry: BotEntry) -> dict:
    """Drop None-valued application_id when serializing Telegram pools.

    Keeps Telegram pool files visually clean (no ``application_id: null``
    lines) while preserving Discord's field when set.
    """
    row = asdict(entry)
    if row.get("application_id") is None:
        row.pop("application_id", None)
    return row


def _write_entries(path: Path, entries: list[BotEntry]) -> None:
    """Replace the pool file atomically via temp + os.rename.

    Mirrors ``harness/memory/store.py:497-527`` — writers always see
    either the previous complete file or the new complete one.
    """
    _write_yaml(path, [_entry_to_dict(e) for e in entries])


def _write_yaml(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = yaml.safe_dump({"bots": rows}, sort_keys=False)
    fd, tmp_path = tempfile.mkstemp(
        dir=str(path.parent), suffix=".tmp", prefix=".pool_"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        _atomic_replace(tmp_path, str(path))
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


__all__ = ["BotEntry", "BotPool", "BotPoolExhausted"]

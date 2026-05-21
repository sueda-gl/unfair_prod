# Tier 4 (greenfield).
# Hermes has no equivalent — its WhatsApp adapter runs one socket per process
# and reads a single session path from env. We're holding N WhatsApp accounts
# in one Node process (per role spec) and need to know which agents are paired
# and assigned. The shape diverges from BotPool because WhatsApp doesn't have
# tokens (Baileys pairs via QR + persisted creds), so the pool is keyed by
# (account_id, session_dir, paired, assigned_to).
"""Per-agent WhatsApp account pool — one entry per paired WhatsApp identity.

Pool file: ``<TILEGAME_HOME>/bot_pool/whatsapp.yaml``::

    accounts:
      - account_id: "sue_alex"
        session_dir: "/abs/path/to/session"   # auto-derived if absent
        paired: false                          # set true after QR scan
        paired_at: null                        # ISO timestamp
        assigned_to: null                      # or agent_id (often == account_id)

Atomic IO mirrors :mod:`harness.gateway.bot_pool` and
:mod:`harness.memory.store` exactly — fcntl flock on a sidecar lock
file + ``tempfile + os.rename``. Many concurrent ``add_account`` /
``mark_paired`` calls cannot corrupt the yaml.

The pool diverges from :class:`harness.gateway.bot_pool.BotPool` because:

1. WhatsApp has no bot token — pairing produces a Baileys credentials
   directory on disk, not an OAuth secret we can hand around in yaml.
2. The 1:1 relationship is ``agent_id == account_id`` in v1 — there is no
   pool of pre-created identities to allocate; the operator pairs one
   WhatsApp account per agent via :mod:`scripts.pair_whatsapp`.

The interface follows BotPool where it makes sense (lookup_for_agent,
release) but adds shape-specific verbs (mark_paired, list_pending_pair).
"""

from __future__ import annotations

import datetime
import logging
import os
import tempfile
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

import yaml

from harness.state.db import get_tilegame_home

# fcntl is Unix-only; on Windows use msvcrt for file locking — same
# import dance as harness/gateway/bot_pool.py:43-54.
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


@dataclass(frozen=True)
class WhatsAppAccount:
    """One row in the whatsapp.yaml pool.

    ``session_dir`` is always absolute. ``paired`` flips to True after a
    successful QR pairing in :mod:`scripts.pair_whatsapp`; ``paired_at``
    is the ISO-8601 UTC timestamp of the pairing. ``assigned_to`` carries
    the agent_id when the account is bound to an agent — v1 always sets
    this to ``account_id`` (1:1 relationship), but the field exists so
    we can model many-to-one in v2 (one agent juggles multiple numbers).
    """

    account_id: str
    session_dir: str
    paired: bool = False
    paired_at: str | None = None
    assigned_to: str | None = None


def _atomic_replace(tmp_path: str, target: str) -> str:
    """Mirror ``harness/memory/store.py:124-133`` — atomic rename preserving symlinks."""
    real_path = os.path.realpath(target) if os.path.islink(target) else target
    os.replace(tmp_path, real_path)
    return real_path


class WhatsAppAccountPool:
    """Owns the WhatsApp account yaml.

    Construct with a path or let the constructor derive
    ``<TILEGAME_HOME>/bot_pool/whatsapp.yaml``. The file is created empty
    (``accounts: []``) on first construction so callers never special-case
    missing files.

    Concurrency: every mutation reads + writes inside an exclusive file
    lock on a separate ``.lock`` sidecar. ``mark_paired`` / ``assign`` /
    ``release`` are atomic — concurrent calls cannot corrupt the file.
    """

    def __init__(self, path: Path | None = None):
        if path is None:
            path = get_tilegame_home() / "bot_pool" / "whatsapp.yaml"
        self.path = path
        # Create an empty pool on first construction so subsequent reads
        # don't have to special-case "file missing".
        if not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _write_yaml(self.path, [])

    # ------------------------------------------------------------------ #
    # Lookups (no lock — reads are atomic via atomic-rename writes)
    # ------------------------------------------------------------------ #

    def list_entries(self) -> list[WhatsAppAccount]:
        """Return every entry in file order."""
        return _read_entries(self.path)

    def list_paired(self) -> list[WhatsAppAccount]:
        """Every entry whose ``paired`` is True. Ready-to-use accounts."""
        return [e for e in self.list_entries() if e.paired]

    def list_pending_pair(self) -> list[WhatsAppAccount]:
        """Every entry whose ``paired`` is False. Awaiting QR scan."""
        return [e for e in self.list_entries() if not e.paired]

    def list_assigned(self) -> list[WhatsAppAccount]:
        """Every entry with a non-empty ``assigned_to``."""
        return [e for e in self.list_entries() if e.assigned_to]

    def lookup(self, account_id: str) -> WhatsAppAccount | None:
        """First entry matching ``account_id`` (or None)."""
        for entry in self.list_entries():
            if entry.account_id == account_id:
                return entry
        return None

    def lookup_for_agent(self, agent_id: str) -> WhatsAppAccount | None:
        """First entry assigned to ``agent_id`` (or None)."""
        for entry in self.list_entries():
            if entry.assigned_to == agent_id:
                return entry
        return None

    # ------------------------------------------------------------------ #
    # Mutations (under lock)
    # ------------------------------------------------------------------ #

    def add_account(
        self,
        account_id: str,
        session_dir: Path | None = None,
    ) -> WhatsAppAccount:
        """Append a new unpaired entry for ``account_id``.

        If ``session_dir`` is None, derives a default path under
        ``<TILEGAME_HOME>/whatsapp/sessions/<account_id>``. The directory
        itself is NOT created here — :mod:`scripts.pair_whatsapp` creates
        it just before spawning the bridge so failed pairings can clean
        up cleanly.

        Idempotent — if ``account_id`` already exists, returns the
        existing entry unchanged.
        """
        if not account_id:
            raise ValueError("account_id is required")

        if session_dir is None:
            session_dir = get_tilegame_home() / "whatsapp" / "sessions" / account_id
        session_dir_str = str(session_dir.expanduser().resolve())

        with self._file_lock():
            entries = _read_entries(self.path)
            for entry in entries:
                if entry.account_id == account_id:
                    return entry
            new_entry = WhatsAppAccount(
                account_id=account_id,
                session_dir=session_dir_str,
                paired=False,
                paired_at=None,
                assigned_to=None,
            )
            entries.append(new_entry)
            _write_entries(self.path, entries)
            logger.info(
                "whatsapp_pool: added account_id=%s session_dir=%s",
                account_id, session_dir_str,
            )
            return new_entry

    def mark_paired(self, account_id: str) -> bool:
        """Flip ``paired=True`` + stamp ``paired_at`` for ``account_id``.

        Returns True if the entry was found and updated. Re-marking an
        already-paired entry is a no-op that still returns True
        (idempotent) but refreshes ``paired_at`` only if it was None.
        """
        if not account_id:
            return False
        with self._file_lock():
            entries = _read_entries(self.path)
            for idx, entry in enumerate(entries):
                if entry.account_id != account_id:
                    continue
                # Refresh paired_at only if it was never set. Re-pairing
                # an account replaces creds but we keep the original
                # timestamp for the audit trail.
                new_paired_at = entry.paired_at or datetime.datetime.now(
                    datetime.timezone.utc
                ).isoformat(timespec="seconds")
                entries[idx] = WhatsAppAccount(
                    account_id=entry.account_id,
                    session_dir=entry.session_dir,
                    paired=True,
                    paired_at=new_paired_at,
                    assigned_to=entry.assigned_to,
                )
                _write_entries(self.path, entries)
                logger.info(
                    "whatsapp_pool: marked %s as paired at %s",
                    account_id, new_paired_at,
                )
                return True
            return False

    def assign(self, account_id: str, agent_id: str) -> bool:
        """Bind ``account_id`` to ``agent_id``. Atomic.

        Returns True on success, False if the account is not in the pool.
        ``agent_id`` is set without further validation — the caller (the
        pair script) checks that the agent exists. Re-assigning is
        allowed (e.g., transferring an account to a new agent_id);
        previous assignment is overwritten.
        """
        if not account_id:
            return False
        if not agent_id:
            raise ValueError("agent_id is required")
        with self._file_lock():
            entries = _read_entries(self.path)
            for idx, entry in enumerate(entries):
                if entry.account_id != account_id:
                    continue
                entries[idx] = WhatsAppAccount(
                    account_id=entry.account_id,
                    session_dir=entry.session_dir,
                    paired=entry.paired,
                    paired_at=entry.paired_at,
                    assigned_to=agent_id,
                )
                _write_entries(self.path, entries)
                logger.info(
                    "whatsapp_pool: assigned %s to %s",
                    account_id, agent_id,
                )
                return True
            return False

    def release(self, agent_id: str) -> bool:
        """Clear ``assigned_to`` for every entry currently held by ``agent_id``.

        Returns True if any row changed.
        """
        if not agent_id:
            return False
        with self._file_lock():
            entries = _read_entries(self.path)
            changed = False
            for idx, entry in enumerate(entries):
                if entry.assigned_to == agent_id:
                    entries[idx] = WhatsAppAccount(
                        account_id=entry.account_id,
                        session_dir=entry.session_dir,
                        paired=entry.paired,
                        paired_at=entry.paired_at,
                        assigned_to=None,
                    )
                    changed = True
            if changed:
                _write_entries(self.path, entries)
                logger.info("whatsapp_pool: released %s from all accounts", agent_id)
            return changed

    # ------------------------------------------------------------------ #
    # File locking — mirrors harness/gateway/bot_pool.py:238-269 exactly
    # ------------------------------------------------------------------ #

    @contextmanager
    def _file_lock(self):
        """Acquire an exclusive flock on a sidecar ``.lock`` file."""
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
# Internal yaml helpers
# ---------------------------------------------------------------------------


def _read_entries(path: Path) -> list[WhatsAppAccount]:
    """Parse the yaml and return a list of :class:`WhatsAppAccount`."""
    if not path.exists():
        return []
    try:
        with open(path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    except yaml.YAMLError as exc:
        logger.error("whatsapp_pool yaml at %s is malformed: %s", path, exc)
        return []

    if not isinstance(data, dict):
        logger.warning("whatsapp_pool yaml at %s has unexpected top-level type", path)
        return []

    raw = data.get("accounts") or []
    if not isinstance(raw, list):
        logger.warning("whatsapp_pool yaml 'accounts' is not a list at %s", path)
        return []

    entries: list[WhatsAppAccount] = []
    for idx, row in enumerate(raw):
        if not isinstance(row, dict):
            logger.warning("whatsapp_pool yaml row %d is not a mapping; skipping", idx)
            continue
        account_id = str(row.get("account_id", "")).strip()
        session_dir = str(row.get("session_dir", "")).strip()
        if not account_id or not session_dir:
            logger.warning(
                "whatsapp_pool yaml row %d missing account_id/session_dir; skipping",
                idx,
            )
            continue
        paired_raw = row.get("paired", False)
        paired = bool(paired_raw)
        paired_at_raw = row.get("paired_at")
        paired_at = str(paired_at_raw).strip() if paired_at_raw else None
        if paired_at == "":
            paired_at = None
        assigned_to_raw = row.get("assigned_to")
        assigned_to = str(assigned_to_raw).strip() if assigned_to_raw else None
        if assigned_to == "":
            assigned_to = None
        entries.append(
            WhatsAppAccount(
                account_id=account_id,
                session_dir=session_dir,
                paired=paired,
                paired_at=paired_at,
                assigned_to=assigned_to,
            )
        )
    return entries


def _write_entries(path: Path, entries: list[WhatsAppAccount]) -> None:
    """Replace the pool file atomically via temp + os.rename."""
    _write_yaml(path, [asdict(e) for e in entries])


def _write_yaml(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = yaml.safe_dump({"accounts": rows}, sort_keys=False)
    fd, tmp_path = tempfile.mkstemp(
        dir=str(path.parent), suffix=".tmp", prefix=".wa_pool_"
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


__all__ = ["WhatsAppAccount", "WhatsAppAccountPool"]

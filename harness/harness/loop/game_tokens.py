"""Per-agent game action tokens — file-backed registry with plaintext at rest.

Mirror of :mod:`harness.loop.webhook_tokens` but in the OPPOSITE direction:
the **game issues** tokens; the **harness uses** them to act AS each agent
on outbound :func:`http_call` requests targeting the game server. Section
8 of ``docs/security/LAYER2-CONTRACT.md`` is the authoritative spec.

Key differences from :class:`WebhookTokenStore` (per contract §8):

* **Plaintext at rest.** The harness must SEND the token to the game on
  every request, so it can't hash-at-rest. File permissions (``chmod 600``)
  are the only defense.
* **No ``token_id`` concept.** Operators reference tokens by ``agent_id``
  alone. To replace a token: ``remove`` then ``add`` (only one active
  token per agent in practice — the contract's per-agent list can hold
  multiple but the helpers below treat the most-recently-added as
  canonical).
* **No ``verify`` API.** Only the game verifies. The harness's job is
  to *attach* the token on outbound requests.
* **No ``revoke`` API.** Revocation happens game-side. The harness-side
  CLI just removes rows from the YAML.

Storage format (``<TILEGAME_HOME>/game_tokens.yaml``)::

    tokens:
      - agent_id: alex
        token: agt_alex_aZ8s2k1NXkP9rW3qHwQ7DvY2bU8nE4fL5tM6vS1kO9bC3hG2jD…
        added_at: "2026-05-21T10:00:00Z"
        description: "issued by game 2026-05-21"

Concurrency: every mutation acquires an exclusive flock on a sidecar
``.lock`` file and writes via ``tempfile.mkstemp`` + ``os.replace``.
Mirrors :class:`harness.loop.webhook_tokens.WebhookTokenStore` lines
252-281 (lock helper) and 352-372 (write helper).
"""

from __future__ import annotations

import logging
import os
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import yaml

from harness.state.db import get_tilegame_home

# fcntl is Unix-only; on Windows use msvcrt for file locking — same
# import dance as harness/loop/webhook_tokens.py:60-70.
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
class GameToken:
    """One row in the YAML — public surface for listing.

    ``token`` is the PLAINTEXT secret (the harness must send it on every
    request). NEVER log it. ``description`` and ``agent_id`` are safe
    to log.
    """

    agent_id: str
    token: str
    added_at: str
    description: str | None = None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_replace(tmp_path: str, target: str) -> str:
    real_path = os.path.realpath(target) if os.path.islink(target) else target
    os.replace(tmp_path, real_path)
    return real_path


class GameTokenStore:
    """Owns ``<TILEGAME_HOME>/game_tokens.yaml``.

    Construct once per process; share with the :func:`register_http_tool`
    boot path (one store, many per-agent closures).
    """

    def __init__(self, path: Path | None = None):
        if path is None:
            path = get_tilegame_home() / "game_tokens.yaml"
        self.path = path
        if not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _write_yaml(self.path, [])
            # Plaintext at rest → owner-only perms are the only defense.
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass

    # ------------------------------------------------------------------ #
    # Lookups (no lock — reads safe via atomic-rename writes)
    # ------------------------------------------------------------------ #

    def list_all(self) -> list[GameToken]:
        """Every token entry across all agents."""
        return _read_tokens(self.path)

    def list_for(self, agent_id: str) -> list[GameToken]:
        """Tokens for a specific agent, in insertion order."""
        return [t for t in self.list_all() if t.agent_id == agent_id]

    def get_active(self, agent_id: str) -> GameToken | None:
        """Return the most-recently-added token for ``agent_id``, or ``None``.

        Returns ``None`` when the store has no token for the agent. The
        most-recently-added wins so that ``add`` followed by another
        ``add`` "replaces" the previous in practice (the older row stays
        in the file for audit).
        """
        if not agent_id:
            return None
        tokens = self.list_for(agent_id)
        return tokens[-1] if tokens else None

    # ------------------------------------------------------------------ #
    # Mutations
    # ------------------------------------------------------------------ #

    def add(
        self,
        agent_id: str,
        token: str,
        description: str | None = None,
    ) -> GameToken:
        """Append a token row for ``agent_id``.

        The caller is responsible for validating the token format (the
        CLI in :mod:`scripts.add_game_token` checks the
        ``agt_<agent_id>_`` prefix). Empty inputs raise ``ValueError``.
        """
        if not agent_id:
            raise ValueError("agent_id is required")
        if not token:
            raise ValueError("token is required")

        entry = GameToken(
            agent_id=agent_id,
            token=token,
            added_at=_now_iso(),
            description=description,
        )
        with self._file_lock():
            tokens = self.list_all()
            tokens.append(entry)
            _write_yaml(self.path, tokens)

        # Log the agent_id + description only — NEVER the plaintext.
        logger.info(
            "added game token: agent_id=%s description=%r",
            agent_id, description,
        )
        return entry

    def remove(self, agent_id: str) -> int:
        """Drop every token for ``agent_id``. Returns the count removed.

        No-op (returns 0) when the agent has no tokens. Used by the CLI's
        ``remove`` subcommand to wipe + re-add when rotating.
        """
        if not agent_id:
            return 0
        with self._file_lock():
            tokens = self.list_all()
            kept = [t for t in tokens if t.agent_id != agent_id]
            dropped = len(tokens) - len(kept)
            if dropped:
                _write_yaml(self.path, kept)
        if dropped:
            logger.info("removed %d game token(s) for agent_id=%s", dropped, agent_id)
        return dropped

    # ------------------------------------------------------------------ #
    # File locking — mirrors harness/loop/webhook_tokens.py:255-281
    # ------------------------------------------------------------------ #

    @contextmanager
    def _file_lock(self):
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
# Internal yaml helpers — same shape as webhook_tokens._read_tokens/_write_yaml.
# ---------------------------------------------------------------------------


def _read_tokens(path: Path) -> list[GameToken]:
    if not path.exists():
        return []
    try:
        with open(path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    except yaml.YAMLError as exc:
        logger.error("game_tokens yaml at %s is malformed: %s", path, exc)
        return []
    if not isinstance(data, dict):
        return []
    raw = data.get("tokens") or []
    if not isinstance(raw, list):
        return []

    out: list[GameToken] = []
    for idx, row in enumerate(raw):
        if not isinstance(row, dict):
            logger.warning("game_tokens row %d not a mapping; skipping", idx)
            continue
        agent_id = str(row.get("agent_id", "")).strip()
        token = str(row.get("token", "")).strip()
        added_at = str(row.get("added_at", "")).strip()
        if not (agent_id and token and added_at):
            logger.warning("game_tokens row %d missing required field; skipping", idx)
            continue
        description = row.get("description")
        if description is not None:
            description = str(description)
        out.append(
            GameToken(
                agent_id=agent_id,
                token=token,
                added_at=added_at,
                description=description,
            )
        )
    return out


def _token_to_dict(token: GameToken) -> dict:
    d = {
        "agent_id": token.agent_id,
        "token": token.token,
        "added_at": token.added_at,
    }
    if token.description is not None:
        d["description"] = token.description
    return d


def _write_yaml(path: Path, tokens: list[GameToken]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".game_tokens.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            yaml.safe_dump(
                {"tokens": [_token_to_dict(t) for t in tokens]},
                fh,
                sort_keys=False,
            )
        _atomic_replace(tmp_path, str(path))
        # Plaintext at rest → keep file owner-only on every write.
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


__all__ = ["GameToken", "GameTokenStore"]

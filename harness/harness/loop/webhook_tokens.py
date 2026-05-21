# Tier 4 (greenfield).
# Hermes runs one webhook listener per process with one shared bearer
# token in env. The harness is multi-tenant — one process serves many
# agents, and we want per-agent tokens so a leak of one token doesn't
# blast the whole gateway and rotation is targeted to one user. The
# token's plaintext is only visible once (at mint time); we store only
# its SHA-256 hash on disk so disk leakage doesn't immediately give an
# attacker working tokens — same pattern as password storage.
#
# Format: ``wht_<agent_id>_<32-byte-base64url>``. The prefix is
# attribution: a leaked token in a log file is immediately traceable
# back to which agent's token leaked.
"""Per-agent webhook tokens — file-backed registry with hashed-at-rest secrets.

Storage: ``<TILEGAME_HOME>/webhook_tokens.yaml``::

    tokens:
      - agent_id: alex
        token_id: "aZ8s2k1N"                # first 8 chars of random — for revoke-by-name
        token_hash: "sha256:c5d2..."         # SHA-256 of the full plaintext
        created_at: "2026-05-20T18:00:00Z"
        description: "issued to game.example.com"
        revoked: false
        revoked_at: null

Lifecycle:
  - ``mint(agent_id, description)`` generates a random 32-byte secret,
    persists only the hash, returns the plaintext to the caller. **The
    plaintext is never seen again** — the operator must save it on the
    spot (the CLI prints it once).
  - ``verify(agent_id, presented)`` hashes the presented token, walks
    active tokens for that agent, ``hmac.compare_digest`` against each.
    Constant time relative to the number of active tokens; that's small
    (typically 1-2 per agent) so the timing leak is bounded.
  - ``revoke(agent_id, token_id)`` flips ``revoked=true`` on the matching
    entry. Old tokens never get deleted — kept for audit.

Concurrency: every mutation acquires an exclusive flock on a sidecar
``.lock`` and writes via temp-file + ``os.replace``. Mirrors
:mod:`harness.gateway.bot_pool` and :mod:`harness.memory.store`.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import yaml

from harness.state.db import get_tilegame_home

# fcntl is Unix-only; on Windows use msvcrt for file locking — same
# import dance as harness/gateway/bot_pool.py:42-52.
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

_HASH_PREFIX = "sha256:"
_TOKEN_ID_LEN = 8  # short human-readable handle for revoke-by-name


@dataclass(frozen=True)
class WebhookToken:
    """One row in the yaml — public surface for listing.

    ``token_hash`` is the SHA-256 hex of the plaintext, prefixed with
    ``sha256:`` so future hash-algo upgrades can coexist. ``token_id`` is
    a short prefix of the random suffix that operators can use to revoke
    a specific token without copying the full secret around.
    """

    agent_id: str
    token_id: str
    token_hash: str
    created_at: str
    description: str | None = None
    revoked: bool = False
    revoked_at: str | None = None


def _hash_token(plaintext: str) -> str:
    """SHA-256 hex of the plaintext, prefixed with ``sha256:``."""
    return _HASH_PREFIX + hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_replace(tmp_path: str, target: str) -> str:
    real_path = os.path.realpath(target) if os.path.islink(target) else target
    os.replace(tmp_path, real_path)
    return real_path


class WebhookTokenStore:
    """Owns ``<TILEGAME_HOME>/webhook_tokens.yaml``.

    Construct once per process; share with the :class:`WebhookListener`.
    """

    def __init__(self, path: Path | None = None):
        if path is None:
            path = get_tilegame_home() / "webhook_tokens.yaml"
        self.path = path
        if not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _write_yaml(self.path, [])
            # Restrict perms — file may eventually carry sensitive context
            # (descriptions, revoke history) even though the secret itself
            # is hashed. Same posture as MEMORY.md / OWNER.md.
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass

    # ------------------------------------------------------------------ #
    # Lookups (no lock — reads safe via atomic-rename writes)
    # ------------------------------------------------------------------ #

    def list_all(self) -> list[WebhookToken]:
        """Every token entry, including revoked ones."""
        return _read_tokens(self.path)

    def list_active(self, agent_id: str | None = None) -> list[WebhookToken]:
        """Non-revoked tokens; optionally filtered by agent."""
        tokens = [t for t in self.list_all() if not t.revoked]
        if agent_id is not None:
            tokens = [t for t in tokens if t.agent_id == agent_id]
        return tokens

    # ------------------------------------------------------------------ #
    # Verification — the hot path
    # ------------------------------------------------------------------ #

    def verify(self, agent_id: str, presented: str) -> bool:
        """True iff ``presented`` matches any active token for ``agent_id``.

        Constant-time compare against each candidate hash. Iterates every
        active token for the agent — there are typically 1-2, so the
        loop cost is negligible. Walks the full list even on match (no
        short-circuit) to keep the timing constant in the number of
        active tokens.
        """
        if not presented or not agent_id:
            return False
        candidate = _hash_token(presented)
        matched = False
        for token in self.list_active(agent_id):
            # hmac.compare_digest does the constant-time work; OR-ing
            # the result avoids the short-circuit.
            matched = hmac.compare_digest(candidate, token.token_hash) or matched
        return matched

    # ------------------------------------------------------------------ #
    # Mutations
    # ------------------------------------------------------------------ #

    def mint(self, agent_id: str, description: str | None = None) -> tuple[str, WebhookToken]:
        """Generate a new token for ``agent_id``. Returns ``(plaintext, entry)``.

        The plaintext is the ONLY chance to see the secret — it isn't
        stored. The caller (typically a CLI) MUST print it for the
        operator to copy into their game server's config.
        """
        if not agent_id:
            raise ValueError("agent_id is required")

        random_suffix = secrets.token_urlsafe(32)
        plaintext = f"wht_{agent_id}_{random_suffix}"
        token_id = random_suffix[:_TOKEN_ID_LEN]
        entry = WebhookToken(
            agent_id=agent_id,
            token_id=token_id,
            token_hash=_hash_token(plaintext),
            created_at=_now_iso(),
            description=description,
            revoked=False,
            revoked_at=None,
        )

        with self._file_lock():
            tokens = self.list_all()
            tokens.append(entry)
            _write_yaml(self.path, tokens)

        logger.info(
            "minted webhook token: agent_id=%s token_id=%s",
            agent_id, token_id,
        )
        return plaintext, entry

    def revoke(self, agent_id: str, token_id: str) -> bool:
        """Mark a specific token revoked. Returns True iff a row was changed.

        Matching is by ``(agent_id, token_id)`` — both must agree. The
        row stays in the file (audit trail); just ``revoked=true`` +
        ``revoked_at`` are set.
        """
        if not agent_id or not token_id:
            return False
        with self._file_lock():
            tokens = self.list_all()
            changed = False
            new_tokens: list[WebhookToken] = []
            for t in tokens:
                if (
                    t.agent_id == agent_id
                    and t.token_id == token_id
                    and not t.revoked
                ):
                    new_tokens.append(
                        WebhookToken(
                            agent_id=t.agent_id,
                            token_id=t.token_id,
                            token_hash=t.token_hash,
                            created_at=t.created_at,
                            description=t.description,
                            revoked=True,
                            revoked_at=_now_iso(),
                        )
                    )
                    changed = True
                else:
                    new_tokens.append(t)
            if changed:
                _write_yaml(self.path, new_tokens)
        if changed:
            logger.info(
                "revoked webhook token: agent_id=%s token_id=%s",
                agent_id, token_id,
            )
        return changed

    # ------------------------------------------------------------------ #
    # File locking — mirrors harness/gateway/bot_pool.py:236-273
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
# Internal yaml helpers
# ---------------------------------------------------------------------------


def _read_tokens(path: Path) -> list[WebhookToken]:
    if not path.exists():
        return []
    try:
        with open(path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    except yaml.YAMLError as exc:
        logger.error("webhook_tokens yaml at %s is malformed: %s", path, exc)
        return []
    if not isinstance(data, dict):
        return []
    raw = data.get("tokens") or []
    if not isinstance(raw, list):
        return []

    out: list[WebhookToken] = []
    for idx, row in enumerate(raw):
        if not isinstance(row, dict):
            logger.warning("webhook_tokens row %d not a mapping; skipping", idx)
            continue
        agent_id = str(row.get("agent_id", "")).strip()
        token_id = str(row.get("token_id", "")).strip()
        token_hash = str(row.get("token_hash", "")).strip()
        created_at = str(row.get("created_at", "")).strip()
        if not (agent_id and token_id and token_hash and created_at):
            logger.warning("webhook_tokens row %d missing required field; skipping", idx)
            continue
        description = row.get("description")
        if description is not None:
            description = str(description)
        revoked = bool(row.get("revoked", False))
        revoked_at = row.get("revoked_at")
        if revoked_at is not None:
            revoked_at = str(revoked_at)
        out.append(
            WebhookToken(
                agent_id=agent_id,
                token_id=token_id,
                token_hash=token_hash,
                created_at=created_at,
                description=description,
                revoked=revoked,
                revoked_at=revoked_at,
            )
        )
    return out


def _token_to_dict(token: WebhookToken) -> dict:
    d = {
        "agent_id": token.agent_id,
        "token_id": token.token_id,
        "token_hash": token.token_hash,
        "created_at": token.created_at,
        "revoked": token.revoked,
    }
    if token.description is not None:
        d["description"] = token.description
    if token.revoked_at is not None:
        d["revoked_at"] = token.revoked_at
    return d


def _write_yaml(path: Path, tokens: list[WebhookToken]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".webhook_tokens.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            yaml.safe_dump(
                {"tokens": [_token_to_dict(t) for t in tokens]},
                fh,
                sort_keys=False,
            )
        _atomic_replace(tmp_path, str(path))
        # Tokens hash is non-secret but the description / agent topology
        # leaks deployment shape — keep file owner-only.
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


__all__ = ["WebhookToken", "WebhookTokenStore"]

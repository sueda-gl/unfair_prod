# Tier 4 (greenfield).
# Hermes has no per-platform owner→agent map because it runs one agent per
# process and uses platform-specific allowlists (DISCORD_ALLOWED_USERS,
# TELEGRAM_ALLOWED_USERS) to gate access. The harness is multi-agent in a
# single process, so we need a routing table: incoming DM from (platform,
# user_id) maps to which agent_id this owner belongs to.
"""Owner-to-agent mapping loaded from ``~/.tilegame/owner_map.yaml``.

The yaml format::

    owners:
      - platform: telegram
        user_id: "12345"
        agent_id: alex
      - platform: discord
        user_id: "67890"
        agent_id: sam

Lookup is ``(platform, user_id) -> agent_id | None``. An empty / missing
file is a legitimate state (no owners configured yet) — the registry
returns ``None`` for every lookup. Adapters then treat ``None`` as
"unmapped owner, drop the message"; the runner uses
``GatewayConfig.allowed_owners`` for the orthogonal allowlist check.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

import yaml

from harness.gateway.config import Platform

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OwnerEntry:
    """One row in the owner map.

    Equality is structural — useful for tests that build expected lists.

    ``bot_token`` is optional and carries the token of the per-user bot
    allocated for this agent (when the bot pool is populated). The
    registry doesn't *use* the token — the gateway runner reads it from
    the bot pool yaml at startup — but persisting it on the owner row
    keeps the audit trail readable ("this user maps to this agent on
    this bot").
    """

    platform: Platform
    user_id: str
    agent_id: str
    bot_token: str | None = None


class OwnerRegistry:
    """In-memory copy of the owner map yaml.

    Construct with a path; the registry loads eagerly so import-time
    errors are immediate. Use :meth:`reload` to pick up edits to the
    yaml without restarting the process — tests use it; production
    gateways re-create the runner on config changes.
    """

    def __init__(self, path: Path):
        self.path = path
        self._entries: list[OwnerEntry] = []
        self.reload()

    def reload(self) -> None:
        """Re-read the yaml from disk. Missing file → empty registry."""
        self._entries = _load_entries(self.path)

    def lookup_agent(self, platform: Platform, user_id: str) -> str | None:
        """Return the ``agent_id`` for ``(platform, user_id)`` or ``None``.

        Comparison is exact string match on ``user_id`` — Telegram and
        Discord both pass IDs as strings via their SDKs.
        """
        for entry in self._entries:
            if entry.platform == platform and entry.user_id == user_id:
                return entry.agent_id
        return None

    def lookup_owner_for_agent(
        self, agent_id: str, platform: Platform | None = None
    ) -> OwnerEntry | None:
        """Return the first owner entry for ``agent_id``, optionally filtered by *platform*.

        Reverse of :meth:`lookup_agent` — given an agent we want to know
        *which* contact endpoint reaches the owner. Used by the messaging
        tool (``send_message_to_owner``) to resolve a :class:`DeliveryTarget`
        from the agent's perspective.

        v1 expects at most one owner per agent per platform, but the yaml
        schema doesn't enforce that — if multiple rows match, returns the
        first in file order (the same order :meth:`list_owners` returns).

        Args:
            agent_id: The agent identifier to find an owner for.
            platform: When set, only return an entry on that platform.
                When ``None`` (the default), the first matching entry on
                any platform wins — useful for "send via whatever channel
                the owner uses" scenarios. The tool layer uses this to
                pick a default when the LLM doesn't specify a platform.

        Returns:
            The matching :class:`OwnerEntry` or ``None`` when no owner is
            configured for *agent_id* (on *platform* if specified).
        """
        for entry in self._entries:
            if entry.agent_id != agent_id:
                continue
            if platform is not None and entry.platform != platform:
                continue
            return entry
        return None

    def list_owners(self) -> list[OwnerEntry]:
        """Return a fresh copy of every entry (no internal mutation risk)."""
        return list(self._entries)

    def agents(self) -> set[str]:
        """Return the set of distinct ``agent_id`` values present.

        Useful for the runner to pre-warm its agent cache (heartbeat
        scheduler registration, build_runtime priming) at startup.
        """
        return {e.agent_id for e in self._entries}


def _load_entries(path: Path) -> list[OwnerEntry]:
    """Parse the yaml and return a list of OwnerEntry.

    Returns ``[]`` on missing/empty file. Malformed rows are logged at
    warning and skipped — one bad row never blocks the rest. Unknown
    platforms (e.g. ``whatsapp`` before we ship the adapter) are
    skipped with a clear log so an operator can debug why their owner
    isn't being routed.
    """
    if not path.exists():
        logger.info("owner_map.yaml not found at %s — no owners configured", path)
        return []

    try:
        with open(path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    except yaml.YAMLError as exc:
        logger.error("owner_map.yaml at %s is malformed: %s", path, exc)
        return []

    if not isinstance(data, dict):
        logger.warning("owner_map.yaml at %s has unexpected top-level type", path)
        return []

    raw_owners = data.get("owners") or []
    if not isinstance(raw_owners, list):
        logger.warning("owner_map.yaml 'owners' field is not a list at %s", path)
        return []

    entries: list[OwnerEntry] = []
    for idx, row in enumerate(raw_owners):
        if not isinstance(row, dict):
            logger.warning("owner_map.yaml row %d is not a mapping; skipping", idx)
            continue
        platform_str = str(row.get("platform", "")).lower().strip()
        user_id = str(row.get("user_id", "")).strip()
        agent_id = str(row.get("agent_id", "")).strip()
        if not platform_str or not user_id or not agent_id:
            logger.warning(
                "owner_map.yaml row %d missing required field (platform/user_id/agent_id); skipping",
                idx,
            )
            continue
        try:
            platform = Platform(platform_str)
        except ValueError:
            logger.warning(
                "owner_map.yaml row %d: unknown platform '%s' (supported: telegram/discord/whatsapp); skipping",
                idx, platform_str,
            )
            continue
        raw_token = row.get("bot_token")
        bot_token: str | None = None
        if raw_token is not None:
            stripped = str(raw_token).strip()
            bot_token = stripped or None
        entries.append(
            OwnerEntry(
                platform=platform,
                user_id=user_id,
                agent_id=agent_id,
                bot_token=bot_token,
            )
        )
    return entries


__all__ = ["OwnerEntry", "OwnerRegistry"]

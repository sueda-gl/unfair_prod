# Tier 4 (greenfield).
# Hermes' gateway/config.py is 90KB — it owns yaml schema validation, display
# config, per-platform reset policy, mirror config, pairing, slash access,
# memory monitor, channel directory, runtime footer, and dozens of toggles
# the harness doesn't need. v1 gateway config is small: which bot tokens to
# load, which owner IDs to allowlist, the path to the owner map yaml, plus
# the small set of WhatsApp bridge knobs (port + bridge dir + reply prefix).
"""Gateway-specific config: bot tokens, allowlists, owner map path,
WhatsApp bridge settings.

All read from process environment (``.env`` is sourced once at
``Config.from_env()``-time in :mod:`harness.config`). The
:class:`GatewayConfig` is a thin frozen snapshot — no schema validation,
no live reload, no per-platform reset policies. Things we don't need in
v1 don't appear here.

Platform enum members cover Telegram, Discord, and WhatsApp. WhatsApp
has no bot token (it pairs via QR code, not OAuth) — ``token_for`` and
``allowed_owners`` return ``None``/``[]`` for it.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path


class Platform(StrEnum):
    """The messaging platforms this gateway supports.

    String-valued so members round-trip through JSON / YAML / logs cleanly
    and ``Platform("telegram")`` works as a coercion.
    """

    TELEGRAM = "telegram"
    DISCORD = "discord"
    WHATSAPP = "whatsapp"


def _default_whatsapp_bridge_dir() -> Path:
    """Default to the repo's ``scripts/whatsapp-bridge`` dir.

    Resolved relative to this file so a fresh checkout works without
    setting ``WHATSAPP_BRIDGE_DIR``: harness/gateway/config.py → repo root.
    """
    return Path(__file__).resolve().parents[2] / "scripts" / "whatsapp-bridge"


@dataclass(frozen=True)
class GatewayConfig:
    """Process-wide gateway config snapshot.

    Loaded by :meth:`from_env`. All fields are optional — an agent that
    only uses Telegram leaves Discord blank, and vice versa. The runner
    creates adapters only for platforms whose token is present.

    Attributes:
        telegram_bot_token: PTB bot token. Required to start the
            Telegram adapter.
        discord_bot_token: discord.py bot token. Required to start the
            Discord adapter.
        telegram_allowed_owners: Comma-separated Telegram user IDs that
            may DM the bot. Empty list means "no one is allowed" —
            fail-closed, matches the loop webhook listener's posture.
        discord_allowed_owners: Same for Discord.
        owner_map_path: Where the owner map yaml lives. Defaults to
            ``~/.tilegame/owner_map.yaml``.
        whatsapp_bridge_port: TCP port the shared multi-account Node
            bridge listens on. Default 3001 to avoid colliding with
            Hermes' default 3000 if both products share a host.
        whatsapp_bridge_dir: Directory containing ``bridge.js`` and
            ``package.json`` (vendored from Hermes + refactored for
            multi-account). Defaults to the repo's
            ``scripts/whatsapp-bridge``.
        whatsapp_reply_prefix: Optional override for the per-message
            prefix the bridge prepends in self-chat mode. ``None``
            means the bridge uses its compiled-in default.
    """

    telegram_bot_token: str | None = None
    discord_bot_token: str | None = None
    telegram_allowed_owners: list[str] = field(default_factory=list)
    discord_allowed_owners: list[str] = field(default_factory=list)
    owner_map_path: Path = field(default_factory=lambda: Path.home() / ".tilegame" / "owner_map.yaml")
    whatsapp_bridge_port: int = 3001
    whatsapp_bridge_dir: Path = field(default_factory=_default_whatsapp_bridge_dir)
    whatsapp_reply_prefix: str | None = None

    @classmethod
    def from_env(cls) -> GatewayConfig:
        """Read the gateway env vars into a frozen snapshot.

        Process env is the only source — :mod:`harness.config` already
        sourced ``.env`` so by the time anyone constructs a runner the
        env vars are present.
        """
        home_str = (os.environ.get("TILEGAME_HOME") or "").strip()
        home = Path(home_str).expanduser() if home_str else Path.home() / ".tilegame"
        bridge_dir_str = _read("WHATSAPP_BRIDGE_DIR")
        bridge_dir = (
            Path(bridge_dir_str).expanduser() if bridge_dir_str else _default_whatsapp_bridge_dir()
        )
        port_str = _read("WHATSAPP_BRIDGE_PORT")
        try:
            port = int(port_str) if port_str else 3001
        except ValueError:
            port = 3001
        return cls(
            telegram_bot_token=_read("TELEGRAM_BOT_TOKEN") or None,
            discord_bot_token=_read("DISCORD_BOT_TOKEN") or None,
            telegram_allowed_owners=_split_csv(_read("TELEGRAM_ALLOWED_OWNERS")),
            discord_allowed_owners=_split_csv(_read("DISCORD_ALLOWED_OWNERS")),
            owner_map_path=home / "owner_map.yaml",
            whatsapp_bridge_port=port,
            whatsapp_bridge_dir=bridge_dir,
            whatsapp_reply_prefix=_read("WHATSAPP_REPLY_PREFIX") or None,
        )

    def allowed_owners(self, platform: Platform) -> list[str]:
        """Return the allowlist for ``platform`` (empty list = nobody).

        WhatsApp has no token-based allowlist — the bridge gates inbound
        via self-chat-mode + the JS allowlist. Adapter-level enforcement
        is the DM allowlist resolved per agent from the WhatsApp pool.
        """
        if platform == Platform.TELEGRAM:
            return list(self.telegram_allowed_owners)
        if platform == Platform.DISCORD:
            return list(self.discord_allowed_owners)
        return []

    def token_for(self, platform: Platform) -> str | None:
        """Return the bot token for ``platform`` (None if unconfigured).

        WhatsApp doesn't use tokens (pairs via QR code) — always None.
        """
        if platform == Platform.TELEGRAM:
            return self.telegram_bot_token
        if platform == Platform.DISCORD:
            return self.discord_bot_token
        return None


def _read(key: str) -> str:
    return os.environ.get(key, "").strip()


def _split_csv(raw: str) -> list[str]:
    """Split a comma-separated env var; treat empty entries as missing.

    ``"a,,b"`` → ``["a", "b"]``. Returns ``[]`` for empty input. Owner
    IDs are not coerced to int — Telegram and Discord both expose them
    as strings in their SDK callbacks, and string comparison avoids the
    "negative-number group ID" quirk in Telegram.
    """
    if not raw:
        return []
    return [p.strip() for p in raw.split(",") if p.strip()]


__all__ = ["Platform", "GatewayConfig"]

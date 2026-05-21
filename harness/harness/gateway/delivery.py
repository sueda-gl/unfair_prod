# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/gateway/delivery.py
# Modifications:
#   - Stripped Hermes-specific "local" delivery (markdown files under
#     ``~/.hermes/cron/output/``); the harness has no cron-output equivalent.
#   - Stripped Hermes' truncation-to-file fallback (oversized cron output
#     saved to disk, gateway sends a "see file at <path>" link). The harness'
#     outbound messages are owner-facing turns, not cron job outputs — the
#     adapter's own chunking handles oversized content.
#   - DeliveryTarget.parse no longer falls back to ``Platform.LOCAL`` for
#     unknown platforms; it raises ValueError instead so misconfigured targets
#     surface loudly.
#   - Platform enum is our trimmed two-member version (no whatsapp/signal/etc).
#   - Uses our SessionSource for origin resolution; ``DeliveryRouter.adapters``
#     is keyed by our :class:`harness.gateway.config.Platform`.
"""Outbound message routing — the primitive that turns an
``(agent_id, target, content)`` triple into an actual platform send.

The router holds a small registry of :class:`BasePlatformAdapter`
instances and dispatches :class:`DeliveryTarget` requests to the right
one. Pattern preserved from Hermes' gateway/delivery.py: the message-
sending tool (``messaging_tool`` in :mod:`harness.tools`) calls
:meth:`DeliveryRouter.deliver`, the router resolves the target, the
adapter does the actual ``bot.send_message`` call.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from harness.gateway.config import Platform
from harness.gateway.session import SessionSource

logger = logging.getLogger(__name__)


@dataclass
class DeliveryTarget:
    """A single outbound destination.

    Parsed from string form by :meth:`parse`. Five shapes accepted:

    - ``"origin"``                — back to the session origin
    - ``"telegram"``              — the agent's "home" Telegram chat
                                     (currently equivalent to "origin"
                                     because v1 has no separate home
                                     channel config; documented as
                                     forward-compat)
    - ``"telegram:12345"``        — specific Telegram chat
    - ``"telegram:12345:67890"``  — chat + thread
    - ``"discord:111"``           — Discord channel
    - ``"discord:111:222"``       — Discord channel + thread

    ``is_origin`` is True when the target was ``"origin"`` — adapters
    use this signal to fill in chat_id from the SessionSource when
    sending. ``is_explicit`` is True when chat_id was specified — used
    for logs and for the "agent picked a different chat" code path.
    """

    platform: Platform
    chat_id: str | None = None
    thread_id: str | None = None
    is_origin: bool = False
    is_explicit: bool = False

    @classmethod
    def parse(cls, target: str, origin: SessionSource | None = None) -> DeliveryTarget:
        """Parse a delivery target string. Raises ``ValueError`` on unknown platform.

        Hermes' implementation falls back to local-file delivery when
        the platform isn't recognized; v1 raises instead so we don't
        silently drop messages to a typo'd platform.
        """
        target_stripped = target.strip()
        if not target_stripped:
            raise ValueError("empty delivery target")

        target_lower = target_stripped.lower()
        if target_lower == "origin":
            if origin is None:
                raise ValueError("'origin' target requires a SessionSource")
            return cls(
                platform=origin.platform,
                chat_id=origin.chat_id,
                thread_id=origin.thread_id,
                is_origin=True,
            )

        if ":" in target_stripped:
            parts = target_stripped.split(":", 2)
            platform_str = parts[0].lower()
            chat_id = parts[1] if len(parts) > 1 else None
            thread_id = parts[2] if len(parts) > 2 else None
            platform = Platform(platform_str)  # raises ValueError on unknown
            return cls(
                platform=platform,
                chat_id=chat_id,
                thread_id=thread_id,
                is_explicit=True,
            )

        # Bare platform name — caller must supply chat_id via origin or fail.
        platform = Platform(target_lower)
        return cls(platform=platform)

    def to_string(self) -> str:
        """Convert back to string form (round-trips through parse())."""
        if self.is_origin:
            return "origin"
        if self.chat_id and self.thread_id:
            return f"{self.platform.value}:{self.chat_id}:{self.thread_id}"
        if self.chat_id:
            return f"{self.platform.value}:{self.chat_id}"
        return self.platform.value


class DeliveryRouter:
    """Owns the (platform, agent_id) → adapter mapping and dispatches sends.

    Per-user bot pool: each user gets their own pre-created bot identity,
    so the router needs to send via the right bot for the right agent.
    Adapters are keyed by ``(platform, agent_id)`` with ``agent_id=None``
    reserved for the shared/legacy fallback slot. :meth:`deliver` resolves
    per-agent first, then falls back to the shared slot.

    Backwards compat: callers that don't pass ``agent_id`` still work —
    the default keyword routes to the shared slot, matching legacy
    single-bot behavior.

    Failure model: per-target — if Telegram is down and Discord works,
    the Discord delivery still succeeds and the result dict carries
    the Telegram error separately. No exceptions propagate out of
    :meth:`deliver`; callers inspect the result dict.
    """

    def __init__(self, adapters: dict[Platform, Any] | None = None):
        # Internal map: ``(platform, agent_id | None) -> adapter``. The
        # ``None`` slot is the shared/legacy fallback.
        self.adapters: dict[tuple[Platform, str | None], Any] = {}
        for platform, adapter in (adapters or {}).items():
            self.adapters[(platform, None)] = adapter

    def register_adapter(
        self,
        platform: Platform,
        adapter: Any,
        *,
        agent_id: str | None = None,
    ) -> None:
        """Register an adapter for ``(platform, agent_id)``. ``agent_id=None`` = shared slot.

        Replaces any prior binding under the same key.
        """
        self.adapters[(platform, agent_id)] = adapter

    def unregister_adapter(
        self,
        platform: Platform,
        *,
        agent_id: str | None = None,
    ) -> None:
        """Remove the adapter for ``(platform, agent_id)`` (no-op if absent)."""
        self.adapters.pop((platform, agent_id), None)

    async def deliver(
        self,
        content: str,
        targets: list[DeliveryTarget],
        metadata: dict[str, Any] | None = None,
        *,
        agent_id: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Send ``content`` to every target. Returns ``{target_str: result_dict}``.

        ``agent_id`` picks the per-agent adapter when registered; falls
        back to the shared slot when not. Each result is
        ``{"success": bool, "result": ..., "error": ...}``. Failures
        don't abort the loop — every target is attempted.
        """
        results: dict[str, dict[str, Any]] = {}
        for target in targets:
            key = target.to_string()
            try:
                result = await self._deliver_to_platform(
                    target, content, metadata, agent_id=agent_id
                )
                results[key] = {"success": True, "result": result}
            except Exception as exc:  # noqa: BLE001 — adapter errors are diverse
                logger.warning("delivery to %s failed: %s", key, exc)
                results[key] = {"success": False, "error": str(exc)}
        return results

    async def _deliver_to_platform(
        self,
        target: DeliveryTarget,
        content: str,
        metadata: dict[str, Any] | None,
        *,
        agent_id: str | None,
    ) -> Any:
        adapter = self._resolve_adapter(target.platform, agent_id)
        if adapter is None:
            raise ValueError(f"No adapter registered for {target.platform.value}")
        if not target.chat_id:
            raise ValueError(f"No chat_id for {target.platform.value} delivery")

        send_metadata = dict(metadata or {})
        if target.thread_id and "thread_id" not in send_metadata:
            send_metadata["thread_id"] = target.thread_id
        return await adapter.send(target.chat_id, content, metadata=send_metadata or None)

    def _resolve_adapter(self, platform: Platform, agent_id: str | None) -> Any | None:
        """Pick the per-agent adapter if present, else the shared-slot adapter."""
        if agent_id is not None:
            adapter = self.adapters.get((platform, agent_id))
            if adapter is not None:
                return adapter
        return self.adapters.get((platform, None))


__all__ = ["DeliveryTarget", "DeliveryRouter"]

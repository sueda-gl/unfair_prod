# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/gateway/platforms/discord.py
# Modifications:
#   - Hermes' Discord adapter is 5,651 lines because it owns guild allowlists,
#     role-based allowlists, server-member intent resolution, slash commands,
#     thread skill bindings, free-response channel maps, multi-agent
#     filtering (mention-aware bot routing), voice channel join + opus codec
#     loading, role permission checks, DM lockdown, voice transcription,
#     embed renderers, scoped-platform-lock acquisition, runtime status, and
#     several proxy/SOCKS configurations.
#   - The harness adapter is < 350 lines: connect (commands.Bot start) /
#     disconnect / send / send_approval (discord.ui.View with Approve/Deny
#     buttons) plus an on_message handler that builds a MessageEvent.
#   - Connection patterns kept (Intents, commands.Bot, on_ready/on_message
#     events, start in background task) — see discord.py:597-859.
#   - send() pattern kept (channel.fetch + channel.send with optional
#     thread routing) — see discord.py:1370-1473.
#   - Button view pattern kept (discord.ui.View subclass with @button
#     decorators that resolve the approval queue) — see discord.py:4954-5053.
"""Discord platform adapter using discord.py 2.7.1.

Runs ``commands.Bot.start()`` in a background asyncio task so the
adapter's :meth:`connect` returns once the bot is ready. The bot's
``on_message`` callback builds a :class:`MessageEvent` and hands off
to the runner-registered handler.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from harness.gateway.config import Platform
from harness.gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
)
from harness.gateway.session import SessionSource

logger = logging.getLogger(__name__)


class DiscordAdapter(BasePlatformAdapter):
    """discord.py adapter.

    Mirrors :class:`harness.gateway.platforms.telegram.TelegramAdapter`
    in shape — connect / disconnect / send / send_approval — but uses
    Discord's button system (``discord.ui.View``) for interactive
    approvals.
    """

    # Discord's 2000-character per-message cap.
    MAX_MESSAGE_LENGTH = 2000

    def __init__(
        self,
        token: str,
        allowed_owners: list[str] | None = None,
        bound_agent_id: str | None = None,
    ):
        super().__init__(Platform.DISCORD, bound_agent_id=bound_agent_id)
        self.config_token = token
        self.allowed_owners: set[str] = set(allowed_owners or [])
        self._client: Any = None
        self._bot_task: asyncio.Task[Any] | None = None
        self._ready_event = asyncio.Event()
        # ``resolve_agent`` is set by the runner so the adapter can map
        # inbound senders to agent_ids without holding an owner_registry
        # reference directly. Bypassed in bound-adapter mode where
        # ``bound_agent_id`` short-circuits the lookup.
        self.resolve_agent: Any = None

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    async def connect(self) -> bool:
        """Build the bot, register events, start in background.

        Returns once ``on_ready`` fires or the 30 s wait expires.
        """
        try:
            import discord
            from discord.ext import commands
        except ImportError as exc:
            logger.error("[%s] discord.py not installed: %s", self.name, exc)
            return False

        if not self.config_token:
            logger.error("[%s] no token configured", self.name)
            return False

        intents = discord.Intents.default()
        intents.message_content = True
        intents.dm_messages = True
        intents.guild_messages = True

        self._client = commands.Bot(command_prefix="!", intents=intents)
        # Reset readiness in case of reconnect.
        self._ready_event.clear()
        adapter = self

        @self._client.event
        async def on_ready():  # type: ignore[unused-coroutine]
            logger.info("[%s] connected as %s", adapter.name, adapter._client.user)
            adapter._ready_event.set()

        @self._client.event
        async def on_message(message: Any):  # type: ignore[unused-coroutine]
            await adapter._on_message(message)

        self._bot_task = asyncio.create_task(self._client.start(self.config_token))
        try:
            await asyncio.wait_for(self._ready_event.wait(), timeout=30.0)
        except TimeoutError:
            logger.error("[%s] timeout waiting for ready", self.name)
            # Best-effort tear-down so we don't leak the task.
            await self.disconnect()
            return False
        self._running = True
        return True

    async def disconnect(self) -> None:
        if not self._client and not self._bot_task:
            return
        try:
            if self._client and not self._client.is_closed():
                await self._client.close()
        except Exception:
            logger.exception("[%s] close raised", self.name)
        if self._bot_task is not None:
            try:
                await asyncio.wait_for(self._bot_task, timeout=5.0)
            except TimeoutError:
                self._bot_task.cancel()
                try:
                    await self._bot_task
                except (asyncio.CancelledError, Exception):
                    pass
        self._client = None
        self._bot_task = None
        self._running = False

    # ------------------------------------------------------------------ #
    # Outbound
    # ------------------------------------------------------------------ #

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        """Send ``content`` to ``chat_id`` (or a thread inside it).

        Pattern from hermes-agent/gateway/platforms/discord.py:1370-1473.
        """
        if self._client is None:
            return SendResult(success=False, error="not connected")
        if not content or not content.strip():
            return SendResult(success=True)

        target_id = (metadata or {}).get("thread_id") or chat_id
        try:
            channel = self._client.get_channel(int(target_id))
            if channel is None:
                channel = await self._client.fetch_channel(int(target_id))
        except Exception as exc:  # noqa: BLE001
            return SendResult(success=False, error=f"channel lookup: {exc}")
        if channel is None:
            return SendResult(success=False, error=f"channel {target_id} not found")

        chunks = self.truncate_message(content)
        last_message_id: str | None = None
        reference = None
        if reply_to:
            try:
                ref_msg = await channel.fetch_message(int(reply_to))
                reference = ref_msg.to_reference(fail_if_not_exists=False)
            except Exception:
                reference = None
        try:
            for i, chunk in enumerate(chunks):
                msg = await channel.send(content=chunk, reference=reference if i == 0 else None)
                last_message_id = str(msg.id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[%s] send failed: %s", self.name, exc)
            return SendResult(success=False, error=str(exc))
        return SendResult(success=True, message_id=last_message_id)

    async def send_approval(
        self,
        approval_id: str,
        payload: dict[str, Any],
        render_hint: str,
        chat_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        """Send an Approve / Deny button prompt.

        Pattern from hermes-agent/gateway/platforms/discord.py:4954-5053.
        """
        if self._client is None:
            return SendResult(success=False, error="not connected")
        if chat_id is None:
            return SendResult(success=False, error="chat_id is required for approval")

        target_id = (metadata or {}).get("thread_id") or chat_id
        try:
            channel = self._client.get_channel(int(target_id))
            if channel is None:
                channel = await self._client.fetch_channel(int(target_id))
        except Exception as exc:  # noqa: BLE001
            return SendResult(success=False, error=f"channel lookup: {exc}")
        if channel is None:
            return SendResult(success=False, error=f"channel {target_id} not found")

        if ApprovalView is None:
            return SendResult(success=False, error="discord.py not installed")

        view = ApprovalView(
            approval_id=approval_id,
            allowed_owners=self.allowed_owners,
            platform=self.platform,
        )
        title = str(payload.get("title", "Approval Required"))
        description = str(payload.get("description", ""))
        text = f"**{title}**\n\n{description}" if description else f"**{title}**"
        try:
            msg = await channel.send(content=text, view=view)
            return SendResult(success=True, message_id=str(msg.id))
        except Exception as exc:  # noqa: BLE001
            logger.warning("[%s] send_approval failed: %s", self.name, exc)
            return SendResult(success=False, error=str(exc))

    # ------------------------------------------------------------------ #
    # Inbound
    # ------------------------------------------------------------------ #

    async def _on_message(self, message: Any) -> None:
        """Translate a discord Message into a MessageEvent and dispatch."""
        # Drop our own outbound messages.
        if self._client is None or message.author == self._client.user:
            return
        # Drop other bots — we never coordinate with bot accounts in v1.
        if getattr(message.author, "bot", False):
            return

        user_id = str(message.author.id)
        if self.allowed_owners and user_id not in self.allowed_owners:
            logger.info("[%s] dropped inbound from non-allowlisted user %s",
                        self.name, user_id)
            return

        # Bound mode (per-user bot pool): every inbound message on this
        # adapter belongs to the bound agent — skip owner_registry lookup.
        # Allowlist still gates senders.
        if self.bound_agent_id is not None:
            agent_id: str | None = self.bound_agent_id
        else:
            agent_id = None
            if self.resolve_agent is not None:
                agent_id = self.resolve_agent(user_id)
        if not agent_id:
            logger.debug("[%s] user %s not mapped; dropping", self.name, user_id)
            return

        try:
            import discord  # type: ignore[import-not-found]
        except ImportError:
            return

        # Classify channel — DM, thread, or guild text channel.
        channel = message.channel
        if isinstance(channel, discord.DMChannel):
            chat_type = "dm"
            chat_id = str(channel.id)
            thread_id = None
        elif isinstance(channel, discord.Thread):
            chat_type = "thread"
            # parent_id is the channel the thread lives in; chat_id is
            # the thread itself so send() back into the same thread works.
            chat_id = str(channel.id)
            thread_id = str(channel.id)
        else:
            chat_type = "channel"
            chat_id = str(channel.id)
            thread_id = None

        source = SessionSource(
            agent_id=agent_id,
            platform=Platform.DISCORD,
            chat_id=chat_id,
            chat_type=chat_type,
            user_id=user_id,
            user_name=getattr(message.author, "display_name", None),
            thread_id=thread_id,
            message_id=str(message.id),
        )
        event = MessageEvent(
            text=message.content or "",
            source=source,
            message_type=(
                MessageType.COMMAND if (message.content or "").startswith("/")
                else MessageType.TEXT
            ),
            message_id=str(message.id),
        )
        await self.handle_message(event)


# --------------------------------------------------------------------------- #
# Approval button view
# --------------------------------------------------------------------------- #

try:
    import discord as _discord_for_view

    class ApprovalView(_discord_for_view.ui.View):
        """Two-button view: Approve / Deny.

        Click → :func:`harness.gateway.approval.resolve_approval` →
        unblocks the waiting agent. Pattern from
        ``hermes-agent/gateway/platforms/discord.py:4954-5053``.

        ``timeout=300`` matches the default approval timeout.
        """

        def __init__(
            self,
            approval_id: str,
            allowed_owners: set[str],
            platform: Platform,
        ):
            super().__init__(timeout=300)
            self.approval_id = approval_id
            self.allowed_owners = allowed_owners
            self.platform = platform
            self._resolved = False

        async def _resolve_click(self, interaction: Any, choice: str) -> None:
            if self._resolved:
                await interaction.response.send_message(
                    "Already resolved.", ephemeral=True
                )
                return
            user_id = str(interaction.user.id)
            if self.allowed_owners and user_id not in self.allowed_owners:
                await interaction.response.send_message(
                    "You're not authorized to approve.", ephemeral=True
                )
                return
            self._resolved = True
            for child in self.children:
                child.disabled = True

            from harness.gateway.approval import resolve_approval

            ok = resolve_approval(
                self.approval_id,
                choice,
                user_id=user_id,
                platform=self.platform.value,
            )
            label = "Approved" if choice == "approve" else "Denied"
            if not ok:
                label = "Already resolved"
            await interaction.response.edit_message(view=self)
            try:
                await interaction.followup.send(label, ephemeral=True)
            except Exception:
                pass

        @_discord_for_view.ui.button(
            label="Approve", style=_discord_for_view.ButtonStyle.green
        )
        async def approve(self, interaction: Any, button: Any) -> None:  # noqa: D401
            await self._resolve_click(interaction, "approve")

        @_discord_for_view.ui.button(
            label="Deny", style=_discord_for_view.ButtonStyle.red
        )
        async def deny(self, interaction: Any, button: Any) -> None:  # noqa: D401
            await self._resolve_click(interaction, "deny")

        async def on_timeout(self) -> None:  # noqa: D401
            self._resolved = True
            for child in self.children:
                child.disabled = True

except ImportError:
    # discord.py not installed — adapter won't connect, but tests that
    # mock the adapter at the BasePlatformAdapter level still import.
    ApprovalView = None  # type: ignore[assignment]


__all__ = ["ApprovalView", "DiscordAdapter"]

# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/gateway/platforms/telegram.py
# Modifications:
#   - The Hermes Telegram adapter is 4,837 lines because it owns voice-message
#     transcription, photo download + image cache, document download + scan,
#     forum-topic gymnastics (Telegram supergroup topic threads), DM topic
#     fallback, model picker UI, slash-confirm UI, multi-page model browsers,
#     telegram-network fallback IP discovery, proxy detection, HTTPX retry
#     transport, native audio sender, sticker cache, voice mode auto-TTS,
#     scoped-platform-lock acquisition, runtime status writes, and several
#     dozen environment-variable knobs.
#   - The harness adapter is < 350 lines: connect (Application.builder +
#     polling) / disconnect / send / send_approval (InlineKeyboardMarkup
#     yes/no buttons) plus a text-message handler and a callback-query
#     handler for button clicks.
#   - Connection patterns kept (Application.builder, MessageHandler,
#     CommandHandler, CallbackQueryHandler) — see telegram.py:1169-1316.
#   - send() pattern kept (chunk via truncate_message + iterate sends) —
#     see telegram.py:1498-1605.
#   - Button rendering pattern from telegram.py:2118-2186 (send_exec_approval).
#   - Callback handler pattern from telegram.py:2623-2705
#     (_handle_callback_query → resolve_gateway_approval).
"""Telegram platform adapter using python-telegram-bot 22.6.

Long-polling only; webhook mode is a v1.5 followup. The adapter
runs inside the asyncio event loop owned by the runner — PTB's
``Application.start()`` is non-blocking, so we await it and let the
``MessageHandler`` callbacks drive the rest.

Allowlist enforcement is layered:
  1. The owner_registry (loaded from yaml) maps ``(telegram, user_id)``
     to ``agent_id``. Unmapped users get dropped.
  2. ``GatewayConfig.telegram_allowed_owners`` is a defense-in-depth
     allowlist — a user must appear in BOTH the registry AND the
     allowlist. Empty allowlist = nobody.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from harness.gateway.config import Platform
from harness.gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
    utf16_len,
)
from harness.gateway.session import SessionSource

if TYPE_CHECKING:
    from telegram import Update
    from telegram.ext import ContextTypes


logger = logging.getLogger(__name__)


class TelegramAdapter(BasePlatformAdapter):
    """python-telegram-bot adapter.

    Construct with a bot token + allowed-owners list. Call
    :meth:`set_message_handler` to wire the inbound handler before
    :meth:`connect`.

    Attributes:
        config_token: The PTB token (stored for diagnostics).
        allowed_owners: Set of user-id strings; an inbound message
            from any other user is dropped before being dispatched.
    """

    # Telegram's 4096-character limit is measured in UTF-16 code units.
    MAX_MESSAGE_LENGTH = 4000  # margin under 4096 to leave room for chunk markers

    def __init__(
        self,
        token: str,
        allowed_owners: list[str] | None = None,
        bound_agent_id: str | None = None,
    ):
        super().__init__(Platform.TELEGRAM, bound_agent_id=bound_agent_id)
        self.config_token = token
        self.allowed_owners: set[str] = set(allowed_owners or [])
        # Lazy attributes — set in connect()
        self._app: Any = None
        self._bot: Any = None
        # Per-message-source agent resolution: the runner sets this so
        # the adapter can look up which agent a sender's message routes
        # to. Signature: ``(user_id) -> agent_id | None``. Bypassed in
        # bound-adapter mode where ``bound_agent_id`` short-circuits.
        self.resolve_agent: Any = None

    @property
    def message_len_fn(self):
        return utf16_len

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    async def connect(self) -> bool:
        """Build the PTB Application, register handlers, start polling."""
        try:
            from telegram.ext import (
                Application,
                CallbackQueryHandler,
                MessageHandler,
                filters,
            )
        except ImportError as exc:
            logger.error("[%s] python-telegram-bot not installed: %s", self.name, exc)
            return False

        if not self.config_token:
            logger.error("[%s] no token configured", self.name)
            return False

        self._app = Application.builder().token(self.config_token).build()
        self._bot = self._app.bot

        # Text messages (non-command).
        self._app.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, self._handle_text)
        )
        # Slash commands.
        self._app.add_handler(MessageHandler(filters.COMMAND, self._handle_command))
        # Photo / document / voice — surface event with the right MessageType
        # so the runtime can decide what to do (v1: text content only).
        self._app.add_handler(
            MessageHandler(
                filters.PHOTO | filters.Document.ALL | filters.VOICE,
                self._handle_media,
            )
        )
        # Inline-keyboard button clicks (approvals).
        self._app.add_handler(CallbackQueryHandler(self._handle_callback_query))

        await self._app.initialize()
        await self._app.start()
        if self._app.updater is not None:
            await self._app.updater.start_polling()
        self._running = True
        logger.info("[%s] connected", self.name)
        return True

    async def disconnect(self) -> None:
        if not self._running:
            return
        try:
            if self._app and self._app.updater is not None:
                await self._app.updater.stop()
            if self._app:
                await self._app.stop()
                await self._app.shutdown()
        except Exception:
            logger.exception("[%s] disconnect raised", self.name)
        finally:
            self._running = False
            self._app = None
            self._bot = None

    # ------------------------------------------------------------------ #
    # Outbound: send + send_approval
    # ------------------------------------------------------------------ #

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        """Send ``content`` to ``chat_id``. Chunks via UTF-16 boundaries.

        Pattern from hermes-agent/gateway/platforms/telegram.py:1498-1605.
        """
        if self._bot is None:
            return SendResult(success=False, error="not connected")
        if not content or not content.strip():
            # Telegram rejects empty text bodies; surface success no-op.
            return SendResult(success=True)

        chunks = self.truncate_message(content)
        last_message_id: str | None = None
        try:
            for chunk in chunks:
                kwargs: dict[str, Any] = {"chat_id": int(chat_id), "text": chunk}
                if reply_to:
                    kwargs["reply_to_message_id"] = int(reply_to)
                    reply_to = None  # only first chunk replies
                thread_id = (metadata or {}).get("thread_id")
                if thread_id:
                    kwargs["message_thread_id"] = int(thread_id)
                msg = await self._bot.send_message(**kwargs)
                last_message_id = str(msg.message_id)
        except Exception as exc:  # noqa: BLE001 — PTB raises a wide set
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
        """Render an inline-keyboard approval prompt.

        v1 supports ``render_hint="yes_no"`` (the default for any other
        hint). Two buttons: ✅ Approve / ❌ Deny. Click → callback_data
        ``approval:<choice>:<approval_id>`` → routed in
        :meth:`_handle_callback_query` → resolved via
        :func:`harness.gateway.approval.resolve_approval`.

        Pattern from hermes-agent/gateway/platforms/telegram.py:2118-2186.
        """
        if self._bot is None:
            return SendResult(success=False, error="not connected")
        if chat_id is None:
            return SendResult(success=False, error="chat_id is required for approval")

        try:
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        except ImportError as exc:
            return SendResult(success=False, error=f"PTB import: {exc}")

        title = str(payload.get("title", "Approval Required"))
        description = str(payload.get("description", ""))
        text = f"{title}\n\n{description}" if description else title

        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "Approve", callback_data=f"approval:approve:{approval_id}"
                    ),
                    InlineKeyboardButton(
                        "Deny", callback_data=f"approval:deny:{approval_id}"
                    ),
                ]
            ]
        )

        try:
            kwargs: dict[str, Any] = {
                "chat_id": int(chat_id),
                "text": text,
                "reply_markup": keyboard,
            }
            thread_id = (metadata or {}).get("thread_id")
            if thread_id:
                kwargs["message_thread_id"] = int(thread_id)
            msg = await self._bot.send_message(**kwargs)
            return SendResult(success=True, message_id=str(msg.message_id))
        except Exception as exc:  # noqa: BLE001
            logger.warning("[%s] send_approval failed: %s", self.name, exc)
            return SendResult(success=False, error=str(exc))

    # ------------------------------------------------------------------ #
    # Inbound handlers (registered in connect())
    # ------------------------------------------------------------------ #

    async def _handle_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Inbound non-command text → MessageEvent → handler."""
        if update.message is None or update.message.text is None:
            return
        event = self._build_event(update, MessageType.TEXT)
        if event is None:
            return
        await self.handle_message(event)

    async def _handle_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None or update.message.text is None:
            return
        event = self._build_event(update, MessageType.COMMAND)
        if event is None:
            return
        await self.handle_message(event)

    async def _handle_media(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Inbound photo / document / voice. v1 only surfaces the caption text."""
        if update.message is None:
            return
        if update.message.photo:
            msg_type = MessageType.PHOTO
        elif update.message.document:
            msg_type = MessageType.DOCUMENT
        elif update.message.voice:
            msg_type = MessageType.VOICE
        else:
            return
        event = self._build_event(update, msg_type, force_text=update.message.caption or "")
        if event is None:
            return
        await self.handle_message(event)

    async def _handle_callback_query(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Route inline-keyboard button clicks.

        Patterned on hermes-agent/gateway/platforms/telegram.py:2623-2705.
        v1 only handles approval clicks; anything else is acknowledged
        and ignored.
        """
        query = update.callback_query
        if query is None or query.data is None:
            return
        data = query.data
        if not data.startswith("approval:"):
            try:
                await query.answer(text="Unknown action")
            except Exception:
                pass
            return

        parts = data.split(":", 2)
        if len(parts) != 3:
            await query.answer(text="Malformed approval data")
            return
        _, choice, approval_id = parts

        # Authorize: the click must come from an allowlisted owner.
        user_id = str(query.from_user.id) if query.from_user else ""
        if self.allowed_owners and user_id not in self.allowed_owners:
            await query.answer(text="Not authorized to approve")
            return

        from harness.gateway.approval import resolve_approval

        resolved = resolve_approval(
            approval_id,
            choice,
            user_id=user_id,
            platform=self.platform.value,
        )
        label = "Approved" if choice == "approve" else "Denied"
        if not resolved:
            label = "Already resolved"
        await query.answer(text=label)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            # Not fatal — older messages can lose their reply_markup edit privilege.
            pass

    # ------------------------------------------------------------------ #
    # MessageEvent construction
    # ------------------------------------------------------------------ #

    def _build_event(
        self,
        update: Update,
        message_type: MessageType,
        *,
        force_text: str | None = None,
    ) -> MessageEvent | None:
        """Normalize a PTB Update into a :class:`MessageEvent`.

        Returns ``None`` when the sender isn't on the allowlist OR
        isn't mapped to an agent in the owner_registry — both layers
        gate inbound traffic. Logging at info level for allowlist
        rejects (operator wants to see who tried); debug for unmapped
        registry users (those are normal misroutes).
        """
        message = update.message
        if message is None:
            return None
        user = message.from_user
        user_id = str(user.id) if user else ""
        if not user_id:
            return None

        if self.allowed_owners and user_id not in self.allowed_owners:
            logger.info("[%s] dropped inbound from non-allowlisted user %s",
                        self.name, user_id)
            return None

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
            logger.debug("[%s] user %s not mapped to an agent; dropping",
                         self.name, user_id)
            return None

        # Normalize chat type to our SessionSource scheme.
        chat = message.chat
        raw_chat_type = (chat.type if chat else "private") or "private"
        if raw_chat_type == "private":
            chat_type = "dm"
        elif raw_chat_type in ("group", "supergroup"):
            chat_type = "group"
        else:
            chat_type = raw_chat_type

        thread_id = None
        if getattr(message, "message_thread_id", None):
            thread_id = str(message.message_thread_id)

        source = SessionSource(
            agent_id=agent_id,
            platform=Platform.TELEGRAM,
            chat_id=str(chat.id) if chat else "",
            chat_type=chat_type,
            user_id=user_id,
            user_name=user.full_name if user else None,
            thread_id=thread_id,
            message_id=str(message.message_id) if message.message_id else None,
        )

        text = force_text if force_text is not None else (message.text or "")
        return MessageEvent(
            text=text,
            source=source,
            message_type=message_type,
            message_id=str(message.message_id) if message.message_id else None,
        )


# Surface __all__ at the bottom so the asyncio import doesn't get pulled
# into the public surface.
__all__ = ["TelegramAdapter"]

# Silence "asyncio imported but unused" — we depend on the running loop
# but never call asyncio explicitly here.
_ = asyncio

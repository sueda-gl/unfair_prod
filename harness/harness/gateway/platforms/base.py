# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/gateway/platforms/base.py
# Modifications:
#   - Hermes' base.py is 3,778 lines because it owns proxy detection (SOCKS,
#     macOS scutil, NO_PROXY tokenization, SSRF redirect guard), platform-
#     registry lookup, status writes, scoped platform locks, IP fallback
#     transports, draft streaming, voice-mode state, busy-session handlers,
#     PII redaction, channel-skill bindings, pending-message buffers,
#     post-delivery callbacks, fatal-error escalation, runtime status
#     monitoring, and more. The v1 harness only needs the small abstract
#     adapter contract — ``connect`` / ``disconnect`` / ``send`` plus the
#     UTF-16 chunking helper and a couple of dataclasses (MessageEvent,
#     SendResult, MessageType).
#   - utf16_len() and _prefix_within_utf16_limit() vendored verbatim from
#     gateway/platforms/base.py:112-143. Telegram's 4096-character limit is
#     measured in UTF-16 code units — a vendored bug, not a feature we want
#     to re-derive.
#   - MessageEvent dataclass kept the v1-essential fields (text, message_type,
#     source, message_id, reply_to_message_id, timestamp). Dropped Hermes-
#     specific fields (auto_skill, channel_prompt, channel_context, internal,
#     platform_update_id, raw_message of unbounded type, media_urls/types,
#     reply_to_text).
#   - BasePlatformAdapter is a tiny ABC with three abstract methods
#     (connect, disconnect, send), a chunking helper, and a slot for the
#     incoming-message handler. Dropped 3,500+ lines of Hermes infrastructure
#     that the v1 harness either replaces (process-wide platform lock → not
#     needed in v1 single-process), removes (auto-tts, voice-mode), or defers
#     (streaming drafts → followup).
"""Abstract platform adapter + the shared dataclasses adapters return.

Concrete adapters (Telegram, Discord) inherit from
:class:`BasePlatformAdapter` and implement ``connect`` / ``disconnect`` /
``send``. Incoming messages arrive via the platform SDK's own
callbacks; the adapter normalizes them into a :class:`MessageEvent` and
hands them to its registered ``message_handler`` (which the runner sets
at startup — see :mod:`harness.gateway.runner`).
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any

from harness.gateway.config import Platform
from harness.gateway.session import SessionSource

logger = logging.getLogger(__name__)

# Vendored from hermes-agent/gateway/platforms/base.py:112-143.
# Telegram counts message length in UTF-16 code units (4096 max). Characters
# outside the Basic Multilingual Plane (emoji, CJK Ext B, musical symbols)
# encode as surrogate pairs and consume 2 code units each — Python ``len()``
# would over-count.

def utf16_len(s: str) -> int:
    """Count UTF-16 code units in ``s`` (Telegram's chunk-length unit)."""
    return len(s.encode("utf-16-le")) // 2


def _prefix_within_utf16_limit(s: str, limit: int) -> str:
    """Return the longest prefix of ``s`` whose UTF-16 length ≤ ``limit``.

    Binary-search the boundary so we never slice a surrogate pair in half.
    """
    if utf16_len(s) <= limit:
        return s
    lo, hi = 0, len(s)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if utf16_len(s[:mid]) <= limit:
            lo = mid
        else:
            hi = mid - 1
    return s[:lo]


class MessageType(Enum):
    """Coarse classification of an incoming message.

    Dropped Hermes' STICKER / LOCATION / VIDEO / AUDIO / VOICE granularity —
    v1 doesn't dispatch on them. PHOTO and DOCUMENT remain because adapters
    surface those as discrete events even if the runtime doesn't yet act
    on them (the runtime's ``synthesize_user_message`` for OWNER_MESSAGE
    just uses ``event.text``).
    """

    TEXT = "text"
    PHOTO = "photo"
    DOCUMENT = "document"
    VOICE = "voice"
    COMMAND = "command"


@dataclass
class MessageEvent:
    """Normalized incoming-message envelope.

    Adapters build this in their SDK callbacks and pass it to
    :meth:`BasePlatformAdapter.handle_message`. The runner then maps it
    to a Trigger via the owner_registry lookup.
    """

    text: str
    source: SessionSource
    message_type: MessageType = MessageType.TEXT
    message_id: str | None = None
    reply_to_message_id: str | None = None
    timestamp: datetime = field(default_factory=datetime.now)

    def is_command(self) -> bool:
        return self.text.startswith("/")

    def get_command(self) -> str | None:
        """Return the command word (lowercased, without leading slash) or None."""
        if not self.is_command():
            return None
        parts = self.text.split(maxsplit=1)
        if not parts:
            return None
        raw = parts[0][1:].lower()
        # Strip @botname suffix (Telegram group-chat convention).
        if "@" in raw:
            raw = raw.split("@", 1)[0]
        # File-path-shaped tokens aren't commands.
        if "/" in raw:
            return None
        return raw or None

    def get_command_args(self) -> str:
        """Return the text after the command word."""
        if not self.is_command():
            return self.text
        parts = self.text.split(maxsplit=1)
        return parts[1] if len(parts) > 1 else ""


@dataclass
class SendResult:
    """Result of a single ``send`` call.

    Dropped Hermes' ``continuation_message_ids`` (only relevant for the
    streaming-draft edit path we don't ship) and ``retryable`` (the v1
    transport-retry layer lives at the LLMClient, not the adapter).
    """

    success: bool
    message_id: str | None = None
    error: str | None = None


MessageHandler = Callable[[MessageEvent], Awaitable[Any]]


class BasePlatformAdapter(ABC):
    """Abstract per-platform adapter.

    Three abstract methods:

    - :meth:`connect` — open the platform connection; register SDK
      callbacks that ultimately call :meth:`handle_message`.
    - :meth:`disconnect` — close cleanly.
    - :meth:`send` — push one outbound message.

    Concrete adapters also expose interactive-approval methods
    (``send_approval``) which are not part of the ABC because they
    have platform-specific render hints.
    """

    # Per-platform message chunking limits. Override in subclasses.
    # Telegram uses UTF-16 code units; Discord and most others use Python's
    # default str length. See ``message_len_fn`` for the unit override.
    MAX_MESSAGE_LENGTH: int = 4000

    def __init__(self, platform: Platform, bound_agent_id: str | None = None):
        self.platform = platform
        # When set, the adapter serves exactly that agent — inbound events
        # use ``bound_agent_id`` directly instead of consulting
        # ``resolve_agent`` (per-user bot pool mode). When ``None``, the
        # adapter is shared (current single-bot behavior).
        self.bound_agent_id = bound_agent_id
        self._message_handler: MessageHandler | None = None
        self._running = False

    # ------------------------------------------------------------------ #
    # Public properties / handler wiring
    # ------------------------------------------------------------------ #

    @property
    def name(self) -> str:
        return self.platform.value.title()

    @property
    def is_connected(self) -> bool:
        return self._running

    @property
    def message_len_fn(self) -> Callable[[str], int]:
        """Length function used by :meth:`truncate_message`.

        Override in adapters whose platform counts UTF-16 units (Telegram).
        """
        return len

    def set_message_handler(self, handler: MessageHandler) -> None:
        """Register the callback the adapter invokes for each inbound message."""
        self._message_handler = handler

    async def handle_message(self, event: MessageEvent) -> Any:
        """Dispatch ``event`` to the registered handler.

        Called by the adapter's SDK callbacks once they've built a
        normalized :class:`MessageEvent`. The runner's handler routes
        to the right agent and calls ``inject_owner_message``.
        """
        if self._message_handler is None:
            logger.warning("[%s] message handler not set; dropping inbound", self.name)
            return None
        try:
            return await self._message_handler(event)
        except Exception:
            logger.exception("[%s] message handler raised", self.name)
            return None

    # ------------------------------------------------------------------ #
    # Chunking helper
    # ------------------------------------------------------------------ #

    def truncate_message(self, content: str, limit: int | None = None) -> list[str]:
        """Split ``content`` into chunks at most ``limit`` units long.

        Splits on newlines first, then on spaces if a single line is too
        long. Pattern from hermes-agent/gateway/platforms/base.py — kept
        small because the gateway's outbound texts are usually short.

        Returns a list of chunks. Empty input → empty list (caller decides
        whether to drop or send a placeholder).
        """
        limit = limit or self.MAX_MESSAGE_LENGTH
        len_fn = self.message_len_fn
        if not content:
            return []
        if len_fn(content) <= limit:
            return [content]

        chunks: list[str] = []
        remaining = content
        while remaining:
            if len_fn(remaining) <= limit:
                chunks.append(remaining)
                break
            # UTF-16-aware boundary search (works for the default `len` too).
            if len_fn is utf16_len:
                head = _prefix_within_utf16_limit(remaining, limit)
            else:
                head = remaining[:limit]
            # Prefer a clean break at the last newline / space in the head.
            split_at = max(head.rfind("\n"), head.rfind(" "))
            if split_at <= 0 or split_at < len(head) // 2:
                # No good break point — hard-cut at the prefix boundary.
                split_at = len(head)
            chunks.append(remaining[:split_at])
            remaining = remaining[split_at:].lstrip()
        return chunks

    # ------------------------------------------------------------------ #
    # Abstract API — concrete adapters implement these.
    # ------------------------------------------------------------------ #

    @abstractmethod
    async def connect(self) -> bool:
        """Connect to the platform. Return True on success."""

    @abstractmethod
    async def disconnect(self) -> None:
        """Disconnect cleanly. Idempotent."""

    @abstractmethod
    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        """Send ``content`` to ``chat_id``. ``metadata`` may carry ``thread_id``."""


__all__ = [
    "BasePlatformAdapter",
    "MessageEvent",
    "MessageHandler",
    "MessageType",
    "SendResult",
    "_prefix_within_utf16_limit",
    "utf16_len",
]

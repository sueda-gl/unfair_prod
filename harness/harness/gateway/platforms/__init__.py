"""Per-platform adapter implementations.

The :class:`BasePlatformAdapter` (in :mod:`harness.gateway.platforms.base`)
is the abstract interface; concrete adapters live in ``telegram.py``,
``discord.py``, and ``whatsapp.py``.
"""

from harness.gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
    utf16_len,
)
from harness.gateway.platforms.whatsapp import (
    WhatsAppAccountConfig,
    WhatsAppAdapter,
    WhatsAppBridgeManager,
)

__all__ = [
    "BasePlatformAdapter",
    "MessageEvent",
    "MessageType",
    "SendResult",
    "WhatsAppAccountConfig",
    "WhatsAppAdapter",
    "WhatsAppBridgeManager",
    "utf16_len",
]

"""Messaging gateway for the tilegame-harness.

Phase 3 owner messaging via Telegram + Discord; Phase B added WhatsApp
via a shared multi-account Node bridge (see proposed ADR-012). The
public surface:

  - :class:`GatewayRunner` — the orchestrator.
  - :class:`DeliveryRouter` / :class:`DeliveryTarget` — outbound API.
  - :class:`SessionStore` / :class:`SessionSource` /
    :func:`build_session_key` — session bookkeeping.
  - :class:`OwnerRegistry` / :class:`OwnerEntry` — owner→agent map.
  - :class:`BotPool` / :class:`BotEntry` — Telegram/Discord bot pool.
  - :class:`WhatsAppAccountPool` / :class:`WhatsAppAccount` — WhatsApp
    account pool (diverges in shape — no tokens, just session dirs).
  - :class:`GatewayConfig` / :class:`Platform` — config / enum.
  - :func:`request_approval` — interactive owner approvals.
"""

from harness.gateway.approval import (
    DEFAULT_APPROVAL_TIMEOUT_SECONDS,
    ApprovalRequest,
    cancel_approval,
    list_pending,
    request_approval,
    resolve_approval,
)
from harness.gateway.bot_pool import BotEntry, BotPool, BotPoolExhausted
from harness.gateway.config import GatewayConfig, Platform
from harness.gateway.delivery import DeliveryRouter, DeliveryTarget
from harness.gateway.owner_registry import OwnerEntry, OwnerRegistry
from harness.gateway.runner import GatewayRunner
from harness.gateway.session import SessionSource, SessionStore, build_session_key
from harness.gateway.whatsapp_pool import WhatsAppAccount, WhatsAppAccountPool

__all__ = [
    "ApprovalRequest",
    "BotEntry",
    "BotPool",
    "BotPoolExhausted",
    "DEFAULT_APPROVAL_TIMEOUT_SECONDS",
    "DeliveryRouter",
    "DeliveryTarget",
    "GatewayConfig",
    "GatewayRunner",
    "OwnerEntry",
    "OwnerRegistry",
    "Platform",
    "SessionSource",
    "SessionStore",
    "WhatsAppAccount",
    "WhatsAppAccountPool",
    "build_session_key",
    "cancel_approval",
    "list_pending",
    "request_approval",
    "resolve_approval",
]

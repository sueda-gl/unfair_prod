# Tier 4 (greenfield with no precedent)
# Hermes has no trigger-type taxonomy because conversation_loop.py is reactive
# (waits for one input source: a user message). Per ADR-005 the harness loop
# is proactive multi-source — heartbeat / game-webhook / owner-message /
# peer-message all enter the same loop via this typed envelope.
"""Trigger envelope passed through :class:`harness.loop.AgentRuntime`.
8
Every entry into the loop carries a :class:`Trigger` describing what woke
the agent. The :class:`TriggerType` is the only enum the rest of the loop
branches on (and only for synthesizing the user-side payload string;
context loading is uniform). Keeping this small and explicit means a
new trigger source in v2 (e.g. ``GAME_PROPOSAL`` for the v2 world-extension
feature) is a one-line addition without touching downstream code.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


class TriggerType(Enum):
    """The four trigger sources that wake the agent (ADR-005).

    Members are stable strings so they round-trip through JSON (webhook
    payload logs, session metadata) cleanly. New sources append; never
    rename existing members.
    """

    HEARTBEAT = "heartbeat"
    GAME_WEBHOOK = "game_webhook"
    OWNER_MESSAGE = "owner_message"
    PEER_MESSAGE = "peer_message"
    SCHEDULED_WAKE = "scheduled_wake"


@dataclass(frozen=True)
class Trigger:
    """Immutable envelope describing one entry into the agent loop.

    Attributes:
        type: Which source woke the agent.
        agent_id: The agent the trigger targets. Always set — the
            scheduler / webhook listener fixes this at construction.
        payload: Source-specific dict. The runtime treats it as opaque
            except where it synthesizes a user-side message (see
            :meth:`AgentRuntime._synthesize_user_message`). Common keys:
            HEARTBEAT: empty.
            GAME_WEBHOOK: arbitrary game-server JSON.
            OWNER_MESSAGE: ``{"content": "<owner text>", "source": {...}}``.
            PEER_MESSAGE: ``{"from_agent_id": "...", "content": "..."}``.
            SCHEDULED_WAKE: ``{"wake_id": "...", "note": "...",
                "scheduled_at": <ts>, "wake_at": <ts>}``.
        received_at: When the trigger arrived (UTC). Used for logs and
            for the per-turn ``trigger_context`` block surfaced to the
            model so it knows how stale the wake is.
    """

    type: TriggerType
    agent_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    received_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


__all__ = ["Trigger", "TriggerType"]

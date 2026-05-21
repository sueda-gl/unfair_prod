"""Trigger-routing loop subsystem.

Replaces Hermes' reactive ``conversation_loop.py`` with a proactive
multi-trigger runtime (ADR-005). One entry point —
:meth:`AgentRuntime.handle_trigger` — accepts a :class:`Trigger` of any
of four types (heartbeat, game webhook, owner message, peer message)
and drives the same context-loading / LLM-call / tool-dispatch loop
regardless of trigger source.

Public surface:

  - :class:`AgentRuntime`         — the runtime; one per agent.
  - :class:`HeartbeatScheduler`   — per-agent heartbeats.
  - :class:`WebhookListener`      — HTTP webhook surface (and in-process
                                    injection methods for the gateway / peer bus).
  - :class:`Trigger`,
    :class:`TriggerType`          — the envelope passed through the runtime.
  - :class:`IterationBudget`      — per-turn iteration cap.
  - :func:`fork_agent`            — spawn a child runtime with restricted
                                    toolset + appended system prompt.
"""

from harness.loop.budget import DEFAULT_MAX_ITERATIONS, IterationBudget
from harness.loop.fork import ForkedRuntime, fork_agent, run_in_task
from harness.loop.heartbeat import (
    DEFAULT_HEARTBEAT_INTERVAL,
    HeartbeatScheduler,
)
from harness.loop.runtime import AgentRuntime
from harness.loop.triggers import Trigger, TriggerType
from harness.loop.webhook import (
    AUTH_HEADER,
    DEFAULT_HOST,
    DEFAULT_PORT,
    TOKEN_ENV,
    WebhookListener,
)

__all__ = [
    "AUTH_HEADER",
    "AgentRuntime",
    "DEFAULT_HEARTBEAT_INTERVAL",
    "DEFAULT_HOST",
    "DEFAULT_MAX_ITERATIONS",
    "DEFAULT_PORT",
    "ForkedRuntime",
    "HeartbeatScheduler",
    "IterationBudget",
    "TOKEN_ENV",
    "Trigger",
    "TriggerType",
    "WebhookListener",
    "fork_agent",
    "run_in_task",
]

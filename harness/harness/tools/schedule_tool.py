# Tier 3 (new code mirroring Hermes' approach).
# Hermes' cron tools (tools/cronjob_tools.py) expose a single compressed
# action-oriented tool with verbs (create_job / pause_job / remove_job / etc.).
# We split into three focused tools (schedule_wake / list_scheduled_wakes /
# cancel_scheduled_wake) because the v1 surface is simpler (no recurring
# expressions, no pause/resume), and three single-purpose schemas are clearer
# to the LLM than one with a verb enum.
#
# Patterns mirrored from the existing tool surface:
#   - Closure-over-deps registration: ``register_schedule_tool(store, agent_id)``
#     mirrors ``register_memory_tool(provider)`` (harness/tools/memory_tool.py:39-72)
#     and ``register_messaging_tool(...)`` (harness/tools/messaging_tool.py:235-290).
#   - Hand-written JSON schemas (per the no-schema-sanitization decision).
#   - Errors return as ``tool_error(...)`` strings, never raised exceptions —
#     the dispatch layer's sanitizer handles unhandled exceptions but tools
#     should return clean errors for known failure modes.
"""Agent-self-scheduling tools.

Three tools registered for a single agent via one closure:

  * ``schedule_wake(in_seconds, note="")`` — schedule a future wake-up.
    Returns ``{"wake_id": ..., "wake_at": <ISO timestamp>}``.

  * ``list_scheduled_wakes()`` — list this agent's pending wakes
    (cancelled and fired wakes are excluded).

  * ``cancel_scheduled_wake(wake_id)`` — cancel one of this agent's
    pending wakes. Only this agent's wakes can be cancelled (the store
    enforces ownership).

Per ADR-010: one-shot only, no cron expressions, no subprocess
execution, no owner-side scheduling. The agent schedules itself; the
:class:`ScheduledWakeScheduler` claims due wakes and fires them as
:class:`Trigger(type=SCHEDULED_WAKE)`.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from harness.loop.scheduled_wake import (
    MAX_NOTE_LENGTH,
    ScheduledWakeStore,
    ScheduledWakeStoreError,
)
from harness.tools.registry import registry, tool_error, tool_result

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Caps
# ---------------------------------------------------------------------------
# 1-year forward cap on schedules — accidental year-3000 schedules (the model
# misreading "in 60 days" as "in 60 years") are silently expensive without
# this. Anything legitimately further out should be re-scheduled closer to
# the time anyway.
_MAX_IN_SECONDS = 31_536_000  # 365 * 24 * 3600


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

SCHEDULE_WAKE_SCHEMA: dict[str, Any] = {
    "name": "schedule_wake",
    "description": (
        "Schedule a future wake-up for yourself. When the scheduled time "
        "arrives, a new turn begins with your note replayed back as "
        "context ('you scheduled this earlier; your note was X'). Use "
        "this when you want to check on something later, follow up with "
        "your owner after a delay, or revisit a decision when more info "
        "should be available. Returns the wake_id and the ISO-formatted "
        "wake_at timestamp."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "in_seconds": {
                "type": "integer",
                "description": (
                    "How long to wait before the wake-up fires, in "
                    "seconds. Must be positive and at most 31536000 "
                    "(1 year). Examples: 60 = one minute, 3600 = one "
                    "hour, 86400 = one day."
                ),
            },
            "note": {
                "type": "string",
                "description": (
                    "Optional note to your future self. Replayed as "
                    "user-side context when the wake fires. Cap: "
                    f"{MAX_NOTE_LENGTH} characters."
                ),
            },
        },
        "required": ["in_seconds"],
    },
}


LIST_SCHEDULED_WAKES_SCHEMA: dict[str, Any] = {
    "name": "list_scheduled_wakes",
    "description": (
        "List your pending scheduled wake-ups (those still waiting to "
        "fire). Returns up to 50 entries, each with wake_id, "
        "wake_at (ISO), and note. Use this to check what you've already "
        "scheduled before adding another wake."
    ),
    "parameters": {
        "type": "object",
        "properties": {},
    },
}


CANCEL_SCHEDULED_WAKE_SCHEMA: dict[str, Any] = {
    "name": "cancel_scheduled_wake",
    "description": (
        "Cancel one of your pending scheduled wake-ups. You can only "
        "cancel wakes you scheduled yourself; already-fired wakes can't "
        "be cancelled. Returns {cancelled: true} on success, "
        "{cancelled: false} if the wake_id was unknown, already fired, "
        "or owned by a different agent."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "wake_id": {
                "type": "string",
                "description": "The wake_id returned by schedule_wake.",
            },
        },
        "required": ["wake_id"],
    },
}


# Per-tool max result sizes are tiny — the result is metadata only.
_LIST_MAX_ENTRIES = 50


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------


def _iso(ts: float) -> str:
    """Render a Unix timestamp as a UTC ISO 8601 string."""
    return datetime.fromtimestamp(ts, tz=UTC).isoformat().replace("+00:00", "Z")


def _schedule_wake_handler(
    args: dict[str, Any],
    *,
    store: ScheduledWakeStore,
    agent_id: str,
) -> str:
    in_seconds = args.get("in_seconds")
    if in_seconds is None:
        return tool_error("schedule_wake: 'in_seconds' is required")
    if isinstance(in_seconds, bool) or not isinstance(in_seconds, (int, float)):
        return tool_error(
            f"schedule_wake: 'in_seconds' must be a number "
            f"(got {type(in_seconds).__name__})"
        )
    if in_seconds <= 0:
        return tool_error(
            f"schedule_wake: 'in_seconds' must be > 0 (got {in_seconds})"
        )
    if in_seconds > _MAX_IN_SECONDS:
        return tool_error(
            f"schedule_wake: 'in_seconds' must be <= {_MAX_IN_SECONDS} "
            f"(1 year); got {in_seconds}"
        )

    note = args.get("note", "") or ""
    if not isinstance(note, str):
        return tool_error(
            f"schedule_wake: 'note' must be a string "
            f"(got {type(note).__name__})"
        )
    if len(note) > MAX_NOTE_LENGTH:
        return tool_error(
            f"schedule_wake: 'note' length {len(note)} exceeds cap "
            f"{MAX_NOTE_LENGTH}"
        )

    import time

    wake_at = time.time() + float(in_seconds)
    try:
        wake_id = store.add_wake(agent_id=agent_id, wake_at=wake_at, note=note)
    except ScheduledWakeStoreError as exc:
        return tool_error(f"schedule_wake: {exc}")

    return tool_result(wake_id=wake_id, wake_at=_iso(wake_at))


def _list_scheduled_wakes_handler(
    args: dict[str, Any],
    *,
    store: ScheduledWakeStore,
    agent_id: str,
) -> str:
    pending = store.list_pending(agent_id)[:_LIST_MAX_ENTRIES]
    return tool_result(
        pending=[
            {
                "wake_id": w.id,
                "wake_at": _iso(w.wake_at),
                "note": w.note,
            }
            for w in pending
        ]
    )


def _cancel_scheduled_wake_handler(
    args: dict[str, Any],
    *,
    store: ScheduledWakeStore,
    agent_id: str,
) -> str:
    wake_id = args.get("wake_id")
    if not wake_id or not isinstance(wake_id, str):
        return tool_error(
            "cancel_scheduled_wake: 'wake_id' is required and must be a string"
        )
    cancelled = store.cancel(wake_id=wake_id, agent_id=agent_id)
    return tool_result(cancelled=cancelled)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def register_schedule_tool(store: ScheduledWakeStore, agent_id: str) -> None:
    """Register the three schedule tools bound to (store, agent_id).

    Re-registering for a different agent (e.g. multiple agents in one
    process) replaces the previous binding for that name — the registry
    logs at INFO. The handler closes over ``agent_id`` so each agent can
    only schedule/cancel/list its own wakes (the store enforces
    ownership too).

    Args:
        store: The process-wide :class:`ScheduledWakeStore`.
        agent_id: The agent identifier — used as the ownership key for
            every wake scheduled through this binding.
    """
    if store is None:
        raise ValueError("register_schedule_tool requires a ScheduledWakeStore")
    if not agent_id:
        raise ValueError("register_schedule_tool requires a non-empty agent_id")

    def _schedule_handler(args: dict[str, Any], **_context: Any) -> str:
        if not isinstance(args, dict):
            return tool_error("schedule_wake requires a dict of arguments")
        return _schedule_wake_handler(args, store=store, agent_id=agent_id)

    def _list_handler(args: dict[str, Any], **_context: Any) -> str:
        if not isinstance(args, dict):
            return tool_error(
                "list_scheduled_wakes requires a dict of arguments"
            )
        return _list_scheduled_wakes_handler(args, store=store, agent_id=agent_id)

    def _cancel_handler(args: dict[str, Any], **_context: Any) -> str:
        if not isinstance(args, dict):
            return tool_error(
                "cancel_scheduled_wake requires a dict of arguments"
            )
        return _cancel_scheduled_wake_handler(args, store=store, agent_id=agent_id)

    registry.register(
        name="schedule_wake",
        toolset="schedule",
        schema=SCHEDULE_WAKE_SCHEMA,
        handler=_schedule_handler,
        check_fn=None,
        is_async=False,
        emoji="⏰",
    )
    registry.register(
        name="list_scheduled_wakes",
        toolset="schedule",
        schema=LIST_SCHEDULED_WAKES_SCHEMA,
        handler=_list_handler,
        check_fn=None,
        is_async=False,
        emoji="📋",
    )
    registry.register(
        name="cancel_scheduled_wake",
        toolset="schedule",
        schema=CANCEL_SCHEDULED_WAKE_SCHEMA,
        handler=_cancel_handler,
        check_fn=None,
        is_async=False,
        emoji="❌",
    )


__all__ = [
    "CANCEL_SCHEDULED_WAKE_SCHEMA",
    "LIST_SCHEDULED_WAKES_SCHEMA",
    "SCHEDULE_WAKE_SCHEMA",
    "register_schedule_tool",
]

# Tier 3 (new code mirroring Hermes' approach).
#
# Hermes has no direct equivalent of ``send_message_to_owner`` as a single
# small wrapper. Its closest analogs:
#   - ``hermes-agent/tools/send_message_tool.py`` (959 lines) — a sprawling
#     multi-platform sender that knows about Telegram topics, Feishu open
#     IDs, Slack conversation-ID shapes, WhatsApp / Signal E.164, weixin
#     chatroom IDs, tencent yuanbao groups, image/video/audio detection,
#     bearer rotation, retry policy, etc. We deliberately don't vendor any
#     of that: the harness layer already abstracts "the agent's owner" via
#     :class:`harness.gateway.OwnerRegistry`, and the per-platform
#     transport details live behind :class:`harness.gateway.DeliveryRouter`.
#     The agent doesn't pick platforms or chat IDs — it says "tell my
#     owner X" and the registry/router resolves the rest.
#   - ``hermes-agent/tools/discord_tool.py`` (959 lines) — manages full
#     Discord guild/channel/message ops. Way out of scope for a single
#     "send a message to my owner" primitive.
#
# Patterns mirrored from existing harness tools:
#   - Closure-over-subsystems registration: ``register_messaging_tool(
#     delivery_router, owner_registry, agent_id)`` mirrors
#     ``register_http_tool(config)`` (harness/tools/http_tool.py:308-347)
#     and ``register_memory_tool(provider)`` (harness/tools/memory_tool.py:39-72).
#     Each tool gets a single registration function that captures the
#     per-agent dependencies in a closure — the LLM-facing dispatch never
#     sees the wiring.
#   - Hand-written JSON schema in the tool module per the no-schema-
#     sanitization decision (docs/FOLLOWUPS.md "tools: schema sanitization
#     for llama.cpp / GBNF"). Same single-source-of-truth shape as
#     :data:`harness.tools.http_tool.HTTP_CALL_SCHEMA`.
#   - Async handler bridged via :func:`harness.tools.dispatch._run_async`.
#     ``DeliveryRouter.deliver`` is async (the platform SDKs are async),
#     so the handler is async — the dispatch layer absorbs the sync→async
#     bridging cost.
#   - Errors return as strings, not raised exceptions
#     (:func:`harness.tools.registry.tool_error`). Same contract as every
#     other tool — the dispatch layer's ``_sanitize_tool_error`` runs on
#     unhandled exceptions but the tool should never let one escape for a
#     normal "no owner contact configured" path.
"""Owner-messaging tool — ``send_message_to_owner``.

The agent's perspective on owner contact is "tell my owner X" — the tool
does NOT take chat IDs or platform-specific routing flags. Resolution
happens inside the handler via :class:`harness.gateway.OwnerRegistry`:

  * Default target: the first :class:`OwnerEntry` registered for the
    agent (any platform). The :attr:`OwnerEntry.user_id` is used as the
    Telegram / Discord chat ID — DMs on both platforms address the user
    by their user_id, so this is a one-to-one map.
  * Explicit ``platform`` override: only that platform's contact is
    used; if the owner has no entry on that platform, the tool returns
    a clear error.

The ``urgent`` flag is carried in the delivery metadata for downstream
adapters that support priority rendering (e.g. Telegram silent vs notify,
Discord push priority). v1 adapters don't read it; it lives in metadata
forward-compat.

Registration is closure-based — ``register_messaging_tool(delivery_router,
owner_registry, agent_id)`` captures the three pieces of agent-specific
context the handler needs (where to send, who the owner is, which agent
this is). Symmetric with the rest of the v1 tool surface.
"""

from __future__ import annotations

import dataclasses
import logging
from typing import Any

from harness.gateway.config import Platform
from harness.gateway.delivery import DeliveryRouter, DeliveryTarget
from harness.gateway.owner_registry import OwnerRegistry
from harness.tools.registry import registry, tool_error, tool_result

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------
# Hand-written. The dispatch layer's ``coerce_tool_args`` handles the
# open-weight-LLM "urgent": "true" / "urgent": "false" string-encoded
# boolean case before the handler runs (see harness/tools/dispatch.py:422-432).
# Platform enum is restricted to the v1 set (telegram, discord) — keeping
# the schema in sync with :class:`harness.gateway.config.Platform`.
SEND_MESSAGE_TO_OWNER_SCHEMA: dict[str, Any] = {
    "name": "send_message_to_owner",
    "description": (
        "Send a message to your owner via their configured messaging "
        "platform. The platform and chat are resolved automatically "
        "from the owner registry — you don't pick chat IDs. Use this "
        "to surface status updates, ask the owner a question, or report "
        "an outcome that the owner should see promptly. Returns the "
        "delivery result per platform: {target: {success: bool, ...}}."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "content": {
                "type": "string",
                "description": (
                    "The message to send. Plain text; the gateway adapter "
                    "handles chunking for platform length limits."
                ),
            },
            "platform": {
                "type": "string",
                "description": (
                    "Optional. Pick a specific messaging platform when "
                    "the owner has contacts on more than one. Defaults "
                    "to the owner's primary platform (the first entry "
                    "registered in the owner map)."
                ),
                "enum": [p.value for p in Platform],
            },
            "urgent": {
                "type": "boolean",
                "description": (
                    "When true, the delivery metadata is tagged urgent. "
                    "Platforms that support it (push priority on Discord, "
                    "notify-vs-silent on Telegram) may render it more "
                    "prominently. Default false."
                ),
            },
        },
        "required": ["content"],
    },
}


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------


async def _send_message_to_owner_handler(
    args: dict[str, Any],
    *,
    delivery_router: DeliveryRouter,
    owner_registry: OwnerRegistry,
    agent_id: str,
    **_context: Any,
) -> str:
    """Async handler — dispatched through the registry's ``_run_async`` bridge.

    Returns a JSON string per the tool contract. Errors return as
    ``{"error": "..."}`` strings (sanitized at the dispatch layer for
    structural framing; this handler returns clean message strings).
    """
    content = args.get("content")
    if not content or not isinstance(content, str):
        return tool_error(
            "send_message_to_owner: 'content' is required and must be a string"
        )

    platform_arg = args.get("platform")
    urgent = bool(args.get("urgent", False))

    # Resolve the platform filter if the LLM specified one. Unknown
    # platform strings (typos) are caught here rather than at the
    # registry — clearer error to the LLM.
    platform_filter: Platform | None = None
    if platform_arg is not None:
        if not isinstance(platform_arg, str):
            return tool_error(
                f"send_message_to_owner: 'platform' must be a string "
                f"(got {type(platform_arg).__name__})"
            )
        try:
            platform_filter = Platform(platform_arg.lower())
        except ValueError:
            supported = ", ".join(p.value for p in Platform)
            return tool_error(
                f"send_message_to_owner: unknown platform "
                f"{platform_arg!r}; supported platforms: {supported}"
            )

    owner = owner_registry.lookup_owner_for_agent(
        agent_id, platform=platform_filter
    )
    if owner is None:
        if platform_filter is not None:
            return tool_error(
                f"send_message_to_owner: no owner contact configured on "
                f"{platform_filter.value} for agent {agent_id!r}"
            )
        return tool_error(
            f"send_message_to_owner: no owner registered for agent {agent_id!r}"
        )

    # DMs on Telegram and Discord both address the user by their
    # user_id (Telegram: send_message(chat_id=user_id); Discord:
    # bot.fetch_user(user_id).send(...)). The harness OwnerRegistry
    # stores the user_id, so it's directly usable as a chat_id here.
    target = DeliveryTarget(
        platform=owner.platform,
        chat_id=owner.user_id,
        is_explicit=True,
    )

    metadata: dict[str, Any] = {"urgent": urgent}
    results = await delivery_router.deliver(
        content, [target], metadata=metadata, agent_id=agent_id
    )

    # Normalize for JSON: ``DeliveryRouter.deliver`` wraps the adapter's
    # native return value in ``{"success": ..., "result": <adapter_obj>}``
    # and the adapter return is a :class:`SendResult` dataclass (frozen
    # at the gateway base.py level) which json.dumps can't serialize.
    # Walk the per-target envelope, asdict() any dataclasses we find,
    # leave the dict structure intact. This isn't recursive past one
    # level because the router only nests adapter results one level deep.
    serializable: dict[str, dict[str, Any]] = {}
    for target_key, entry in results.items():
        new_entry: dict[str, Any] = {}
        for k, v in entry.items():
            if dataclasses.is_dataclass(v) and not isinstance(v, type):
                new_entry[k] = dataclasses.asdict(v)
            else:
                new_entry[k] = v
        serializable[target_key] = new_entry

    # Pass the per-target result dict through to the LLM — it sees the
    # success/error structure per target. v1 only has one target per
    # call, but the shape stays consistent with the router's contract.
    return tool_result(results=serializable)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def register_messaging_tool(
    delivery_router: DeliveryRouter,
    owner_registry: OwnerRegistry,
    agent_id: str,
) -> None:
    """Register the ``send_message_to_owner`` tool for *agent_id*.

    The handler closes over the three dependencies so each agent's tool
    invocation routes through its own owner registry + delivery router.
    Re-registering for a different agent (e.g. in a multi-agent process
    where ``build_runtime`` runs per agent) replaces the previous binding
    (logged at INFO by the registry).

    Args:
        delivery_router: The gateway's :class:`DeliveryRouter` instance,
            with adapters already registered by the
            :class:`harness.gateway.GatewayRunner`.
        owner_registry: The gateway's :class:`OwnerRegistry`, loaded from
            ``~/.tilegame/owner_map.yaml``.
        agent_id: The agent identifier — used to look up the owner.
    """
    if delivery_router is None:
        raise ValueError("register_messaging_tool requires a DeliveryRouter")
    if owner_registry is None:
        raise ValueError("register_messaging_tool requires an OwnerRegistry")
    if not agent_id:
        raise ValueError("register_messaging_tool requires a non-empty agent_id")

    async def _handler(args: dict[str, Any], **context: Any) -> str:
        if not isinstance(args, dict):
            return tool_error(
                "send_message_to_owner requires a dict of arguments"
            )
        return await _send_message_to_owner_handler(
            args,
            delivery_router=delivery_router,
            owner_registry=owner_registry,
            agent_id=agent_id,
            **context,
        )

    registry.register(
        name="send_message_to_owner",
        toolset="messaging",
        schema=SEND_MESSAGE_TO_OWNER_SCHEMA,
        handler=_handler,
        # No availability probe — the router/registry are constructed
        # objects (not external services); availability errors surface
        # per-call as tool errors with clear messages. Matches the
        # http_tool pattern.
        check_fn=None,
        is_async=True,
        emoji="📨",
        # The delivery router result dict is tiny (one target × a small
        # success/error envelope). 64KB default is more than enough.
    )


__all__ = ["SEND_MESSAGE_TO_OWNER_SCHEMA", "register_messaging_tool"]

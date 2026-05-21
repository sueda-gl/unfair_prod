"""Tool subsystem — registry, dispatch, and the v1 tool set.

Explicit registration is the model:

* :mod:`harness.tools.registry` exports the ``ToolRegistry`` singleton and
  helpers (``tool_error``, ``tool_result``).
* :mod:`harness.tools.dispatch` exports ``get_tool_definitions`` (OpenAI
  schemas) and ``dispatch`` / ``handle_function_call`` (the dispatch entry
  point with async bridging, ``coerce_tool_args`` pre-handler, and
  ``_sanitize_tool_error`` on errors).
* :mod:`harness.tools.memory_tool` exposes ``register_memory_tool(provider)`` —
  Phase 1's memory wrapper.
* :mod:`harness.tools.http_tool` exposes ``register_http_tool(config)`` —
  Phase 2's generic HTTP tool, gated by ``Config.allowed_hosts``.
* :mod:`harness.tools.messaging_tool` exposes
  ``register_messaging_tool(delivery_router, owner_registry, agent_id)`` —
  Phase 3's owner-facing messaging tool, wrapping the gateway's
  :class:`harness.gateway.DeliveryRouter`.

This module deliberately does **not** auto-register the memory, http,
or messaging tools. The agent needs a per-agent
:class:`BuiltinMemoryProvider`, a process-wide :class:`Config`, and a
gateway-builder-provided :class:`DeliveryRouter` + :class:`OwnerRegistry`;
the wiring layer (``harness.agent.build_runtime``) is the right place
for those calls.

Typical setup (sketch — actual wiring is ``harness.agent.build_runtime``'s
responsibility)::

    from harness.config import Config
    from harness.memory import BuiltinMemoryProvider, MemoryStore
    from harness.tools import (
        register_http_tool, register_memory_tool, register_messaging_tool,
        dispatch, get_tool_definitions,
    )

    config = Config.from_env()
    store = MemoryStore(agent_id="alex")
    store.load_from_disk()
    provider = BuiltinMemoryProvider(store)
    register_memory_tool(provider)
    register_http_tool(config)
    # Optional: messaging tool (requires gateway wiring).
    # register_messaging_tool(delivery_router, owner_registry, "alex")

    schemas = get_tool_definitions()
    # ... LLM call ...
    result = dispatch("http_call", {"url": "http://game/state", "method": "GET"})
"""

from harness.tools.dispatch import (
    coerce_tool_args,
    dispatch,
    get_tool_definitions,
    handle_function_call,
)
from harness.tools.http_tool import HTTP_CALL_SCHEMA, register_http_tool
from harness.tools.memory_tool import MEMORY_SCHEMA, register_memory_tool
from harness.tools.messaging_tool import (
    SEND_MESSAGE_TO_OWNER_SCHEMA,
    register_messaging_tool,
)
from harness.tools.registry import (
    ToolEntry,
    ToolRegistry,
    register,
    registry,
    tool_error,
    tool_result,
)
from harness.tools.schedule_tool import (
    CANCEL_SCHEDULED_WAKE_SCHEMA,
    LIST_SCHEDULED_WAKES_SCHEMA,
    SCHEDULE_WAKE_SCHEMA,
    register_schedule_tool,
)

__all__ = [
    "CANCEL_SCHEDULED_WAKE_SCHEMA",
    "HTTP_CALL_SCHEMA",
    "LIST_SCHEDULED_WAKES_SCHEMA",
    "MEMORY_SCHEMA",
    "SCHEDULE_WAKE_SCHEMA",
    "SEND_MESSAGE_TO_OWNER_SCHEMA",
    "ToolEntry",
    "ToolRegistry",
    "coerce_tool_args",
    "dispatch",
    "get_tool_definitions",
    "handle_function_call",
    "register",
    "register_http_tool",
    "register_memory_tool",
    "register_messaging_tool",
    "register_schedule_tool",
    "registry",
    "tool_error",
    "tool_result",
]

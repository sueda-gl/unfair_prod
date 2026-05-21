# Tier 3 (new code mirroring Hermes' approach).
# Hermes registers ``memory`` with the global tool registry directly in
# hermes/tools/memory_tool.py:565-579, where the handler closes over a
# ``store`` kwarg passed in from run_agent.py. Our memory subsystem already
# wraps the store in a :class:`BuiltinMemoryProvider` (see
# harness/memory/builtin_provider.py); this module wires that provider into
# the tool registry so the same single-``memory``-tool-with-action-param
# contract reaches the LLM via :mod:`harness.tools.dispatch`.
"""Memory tool — bridges :class:`BuiltinMemoryProvider` into the tool registry.

Thin wrapper. The provider already implements the OpenAI schema
(``BuiltinMemoryProvider.get_tool_schemas``) and dispatch
(``BuiltinMemoryProvider.handle_tool_call``); this file:

  1. Re-exports the schema for explicit registration in
     :mod:`harness.tools.__init__`.
  2. Defines :func:`register_memory_tool(provider)` — the entry point a
     wiring layer (loop-builder, eventually) calls once a provider exists
     for the running agent. Re-registration replaces the previous handler
     (matches the registry's overwrite-with-info-log contract), so
     swapping providers between sessions is safe.

The handler signature follows the registry's ``(args, **context)``
convention. Context is ignored by the built-in provider but reserved for
future tools (HTTP body, agent_id-aware dispatch, etc.).
"""

from __future__ import annotations

import logging
from typing import Any

from harness.memory.builtin_provider import MEMORY_SCHEMA, BuiltinMemoryProvider
from harness.tools.registry import registry, tool_error

logger = logging.getLogger(__name__)


def register_memory_tool(provider: BuiltinMemoryProvider) -> None:
    """Register the ``memory`` tool bound to *provider*.

    Call this once per agent during wiring. Re-registering with a
    different provider replaces the previous binding (logged at INFO by
    the registry).
    """
    if provider is None:
        raise ValueError("register_memory_tool requires a BuiltinMemoryProvider")

    def _handler(args: dict[str, Any], **_context: Any) -> str:
        """Forward to the provider; the provider already returns JSON."""
        if not isinstance(args, dict):
            return tool_error("memory tool requires a dict of arguments")
        try:
            return provider.handle_tool_call("memory", args)
        except Exception as e:
            logger.exception("memory tool dispatch failed: %s", e)
            return tool_error(f"memory tool failed: {type(e).__name__}: {e}")

    registry.register(
        name="memory",
        toolset="memory",
        schema=MEMORY_SCHEMA,
        handler=_handler,
        # Provider has no external requirements (file-backed); the
        # registry's check_fn slot stays empty so the tool is always
        # listed in get_definitions().
        check_fn=None,
        is_async=False,
        emoji="🧠",
        # Memory responses are small (entries list + usage summary);
        # 64KB default is plenty.
    )


__all__ = ["MEMORY_SCHEMA", "register_memory_tool"]

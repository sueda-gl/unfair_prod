# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/tools/registry.py
# Modifications:
#   - Dropped AST-based ``discover_builtin_tools`` (hermes/tools/registry.py:29-74).
#     We use explicit registration in ``harness/tools/__init__.py`` instead — the
#     v1 tool set is small enough that AST-scanning every module on import is
#     pure overhead.
#   - Dropped toolset partitioning. Hermes' ``_toolset_checks`` /
#     ``_toolset_aliases`` machinery (hermes/tools/registry.py:179-228, 460-540)
#     supports mode-switching between enabled/disabled toolsets; we don't have
#     modes in v1 and loop-builder will add this back when it introduces them.
#     ``ToolEntry.toolset`` is kept as a tag (used in error messages) but the
#     registry no longer indexes by it.
#   - Dropped ``check_fn`` TTL caching (hermes/tools/registry.py:121-148). Our
#     v1 tools have no expensive availability probes (no Docker daemon poll, no
#     Playwright binary check). Hermes' 30-second TTL only matters when probes
#     hit external state.
#   - Dropped MCP-toolset overwrite branch + the ``override=True`` opt-in
#     (hermes/tools/registry.py:262-289). We don't have MCP or plugins in v1;
#     duplicate registration just logs an INFO and overwrites.
#   - Dropped the generation counter + the ``get_definitions`` memoization seam.
#     Phase 1 has at most ~5 registered tools; the per-call cost is microseconds.
#   - Kept verbatim in spirit:
#       * ``ToolEntry`` dataclass shape (name, toolset, schema, handler,
#         check_fn, is_async, description, emoji, max_result_size_chars).
#       * ``ToolRegistry`` singleton with threading.RLock.
#       * ``get_definitions`` returns OpenAI-format ``{"type": "function",
#         "function": <schema>}`` wrappers.
#       * ``dispatch`` catches handler exceptions and returns ``{"error": ...}``
#         JSON; async handlers route through the dispatch module's
#         ``_run_async`` bridge.
#       * ``tool_error`` / ``tool_result`` helpers — same JSON contract.
"""Central registry for tilegame-harness tools.

Tools live in ``harness/tools/<name>_tool.py`` and self-register against
the module-level ``registry`` singleton at import time via
:meth:`ToolRegistry.register`. The dispatch module (:mod:`harness.tools.dispatch`)
queries the registry for schemas and routes function calls to the
registered handlers.

The v1 set is small enough (memory, eventually http_call + messaging)
that explicit registration in ``harness/tools/__init__.py`` is cleaner
than AST-discovery; Hermes' ``discover_builtin_tools`` is dropped.
Toolset partitioning is also dropped — re-added when loop-builder
introduces mode-switching.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)


class ToolEntry:
    """Metadata for a single registered tool.

    Mirrors :class:`hermes.tools.registry.ToolEntry` (file:77-106) without
    the ``dynamic_schema_overrides`` hook (v1 tools have static schemas)
    and without the ``requires_env`` list (v1 has no env-gated tools yet).
    """

    __slots__ = (
        "name",
        "toolset",
        "schema",
        "handler",
        "check_fn",
        "is_async",
        "description",
        "emoji",
        "max_result_size_chars",
    )

    def __init__(
        self,
        name: str,
        toolset: str,
        schema: dict[str, Any],
        handler: Callable[..., Any],
        check_fn: Callable[[], bool] | None = None,
        is_async: bool = False,
        description: str = "",
        emoji: str = "",
        max_result_size_chars: int | float | None = None,
    ):
        self.name = name
        self.toolset = toolset
        self.schema = schema
        self.handler = handler
        self.check_fn = check_fn
        self.is_async = is_async
        self.description = description or schema.get("description", "")
        self.emoji = emoji
        self.max_result_size_chars = max_result_size_chars


class ToolRegistry:
    """Singleton registry that collects tool schemas + handlers from tool files."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolEntry] = {}
        # RLock so a handler that re-enters the registry from the same thread
        # (e.g. a dispatched tool calling list_tools introspectively) doesn't
        # deadlock.
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ #
    # Registration
    # ------------------------------------------------------------------ #

    def register(
        self,
        name: str,
        toolset: str,
        schema: dict[str, Any],
        handler: Callable[..., Any],
        check_fn: Callable[[], bool] | None = None,
        is_async: bool = False,
        description: str = "",
        emoji: str = "",
        max_result_size_chars: int | float | None = None,
    ) -> None:
        """Register a tool. Called explicitly from ``harness.tools.__init__``.

        Duplicate names overwrite (with an INFO log). The v1 harness has
        no plugins or MCP servers, so the override-protection logic in
        Hermes (hermes/tools/registry.py:258-289) is unnecessary.
        """
        with self._lock:
            if name in self._tools:
                existing = self._tools[name]
                logger.info(
                    "Tool '%s' re-registered (toolset '%s' replacing '%s')",
                    name, toolset, existing.toolset,
                )
            self._tools[name] = ToolEntry(
                name=name,
                toolset=toolset,
                schema=schema,
                handler=handler,
                check_fn=check_fn,
                is_async=is_async,
                description=description,
                emoji=emoji,
                max_result_size_chars=max_result_size_chars,
            )

    def deregister(self, name: str) -> None:
        """Remove a tool from the registry. Used by tests to keep state clean."""
        with self._lock:
            self._tools.pop(name, None)

    def clear(self) -> None:
        """Drop every registered tool. Test fixture helper."""
        with self._lock:
            self._tools.clear()

    # ------------------------------------------------------------------ #
    # Lookup
    # ------------------------------------------------------------------ #

    def get_entry(self, name: str) -> ToolEntry | None:
        """Return a registered tool entry by name, or ``None``."""
        with self._lock:
            return self._tools.get(name)

    def list_tools(self) -> list[str]:
        """Return sorted list of all registered tool names."""
        with self._lock:
            return sorted(self._tools.keys())

    def _snapshot_entries(self) -> list[ToolEntry]:
        """Return a stable snapshot of registered tool entries."""
        with self._lock:
            return list(self._tools.values())

    # ------------------------------------------------------------------ #
    # Schema retrieval
    # ------------------------------------------------------------------ #

    def get_definitions(
        self, tool_names: set[str] | None = None
    ) -> list[dict[str, Any]]:
        """Return OpenAI-format tool schemas.

        If ``tool_names`` is None, returns every registered tool. Otherwise
        returns only the named tools. Tools whose ``check_fn()`` returns
        False are excluded. Each result is wrapped as
        ``{"type": "function", "function": <schema>}`` per the OpenAI
        function-calling spec (mirrors hermes/tools/registry.py:383).
        """
        result: list[dict[str, Any]] = []
        entries = self._snapshot_entries()
        for entry in sorted(entries, key=lambda e: e.name):
            if tool_names is not None and entry.name not in tool_names:
                continue
            if entry.check_fn is not None:
                try:
                    if not entry.check_fn():
                        continue
                except Exception as exc:
                    logger.debug(
                        "Tool '%s' check_fn raised %s; skipping", entry.name, exc,
                    )
                    continue
            # Ensure schema always has the "name" field (mirrors
            # hermes/tools/registry.py:366).
            schema_with_name = {**entry.schema, "name": entry.name}
            result.append({"type": "function", "function": schema_with_name})
        return result

    def get_schema(self, name: str) -> dict[str, Any] | None:
        """Return a tool's raw schema dict (without OpenAI wrapping)."""
        entry = self.get_entry(name)
        return entry.schema if entry else None

    def get_max_result_size(
        self, name: str, default: int | float = 64_000
    ) -> int | float:
        """Return per-tool max result size in chars, or *default*.

        Default of ~64KB mirrors Hermes' guidance; large tool results
        balloon the LLM context window.
        """
        entry = self.get_entry(name)
        if entry and entry.max_result_size_chars is not None:
            return entry.max_result_size_chars
        return default

    def get_emoji(self, name: str, default: str = "⚡") -> str:
        """Return the emoji for a tool, or *default* if unset."""
        entry = self.get_entry(name)
        return entry.emoji if entry and entry.emoji else default


# Module-level singleton — referenced by handler modules and the dispatch layer.
registry = ToolRegistry()


# Convenience function: lets callers do ``from harness.tools import register``
# instead of reaching into the singleton.
def register(*args, **kwargs) -> None:
    """Shortcut for ``registry.register(...)``."""
    registry.register(*args, **kwargs)


# ---------------------------------------------------------------------------
# Helpers for tool response serialization
# ---------------------------------------------------------------------------
# Every tool handler must return a JSON string.  These helpers eliminate the
# boilerplate ``json.dumps({"error": msg}, ensure_ascii=False)`` that appears
# in every tool file. Mirrors hermes/tools/registry.py:563-589.


def tool_error(message: Any, **extra: Any) -> str:
    """Return a JSON error string for tool handlers.

    >>> tool_error("file not found")
    '{"error": "file not found"}'
    >>> tool_error("bad input", success=False)
    '{"error": "bad input", "success": false}'
    """
    result: dict[str, Any] = {"error": str(message)}
    if extra:
        result.update(extra)
    return json.dumps(result, ensure_ascii=False)


def tool_result(data: dict[str, Any] | None = None, **kwargs: Any) -> str:
    """Return a JSON result string for tool handlers.

    Accepts a dict positional arg *or* keyword arguments (not both):

    >>> tool_result(success=True, count=42)
    '{"success": true, "count": 42}'
    >>> tool_result({"key": "value"})
    '{"key": "value"}'
    """
    if data is not None:
        return json.dumps(data, ensure_ascii=False)
    return json.dumps(kwargs, ensure_ascii=False)

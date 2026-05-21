# Tier 3 (new code mirroring Hermes' approach).
# Hermes wires the built-in MEMORY.md/USER.md store into MemoryManager
# via the global ``tools.registry`` (see hermes/tools/memory_tool.py:565-579
# and hermes/agent/memory_manager.py callers in run_agent.py). We don't have
# that registry yet, so we wrap the store in a :class:`MemoryProvider`
# subclass directly. The tool schema mirrors hermes/tools/memory_tool.py:512-561,
# the dispatch shape mirrors hermes/tools/memory_tool.py:462-500.
"""Built-in memory provider — wraps :class:`MemoryStore` as a :class:`MemoryProvider`.

This is what every agent gets by default. External providers (Honcho,
Mem0, etc.) can be added through :meth:`MemoryManager.add_provider`
later (one at a time, per the manager's one-external rule).

Exposes a single ``memory`` tool with an ``action`` parameter
(``add`` / ``replace`` / ``remove``) so the model sees one tool, not
three. The schema description carries the behavioral guidance the
model needs to decide *when* to write.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

from harness.memory.provider import MemoryProvider
from harness.memory.store import MemoryStore

logger = logging.getLogger(__name__)


# =============================================================================
# OpenAI Function-Calling Schema
# =============================================================================
# Mirrored from hermes/tools/memory_tool.py:512-561. The only public
# difference is the description copy: we frame the "user" target as the
# agent's *owner* (matching the OWNER.md file rename) so the model
# treats it as a relationship store rather than a generic "user
# profile" store. Action / target / parameter shape stay identical.

MEMORY_SCHEMA: Dict[str, Any] = {
    "name": "memory",
    "description": (
        "Save durable information to persistent memory that survives across sessions. "
        "Memory is injected into future turns, so keep it compact and focused on facts "
        "that will still matter later.\n\n"
        "WHEN TO SAVE (do this proactively, don't wait to be asked):\n"
        "- Your owner corrects you or says 'remember this' / 'don't do that again'\n"
        "- Your owner shares a preference, habit, or personal detail (name, role, timezone, play style)\n"
        "- You discover something about the environment (game variant, conventions, tool quirks)\n"
        "- You learn a peer agent's tendencies or your shared history with them\n"
        "- You identify a stable fact that will be useful again in future sessions\n\n"
        "PRIORITY: Owner preferences and corrections > relationship facts > environment notes. "
        "The most valuable memory prevents your owner from having to repeat themselves.\n\n"
        "Do NOT save task progress, session outcomes, completed-work logs, or temporary state "
        "to memory; the conversation transcript already carries that.\n\n"
        "TWO TARGETS:\n"
        "- 'user': who your owner is — name, role, preferences, communication style, pet peeves\n"
        "- 'memory': your notes — environment facts, peer observations, conventions, lessons learned\n\n"
        "ACTIONS: add (new entry), replace (update existing — old_text identifies it), "
        "remove (delete — old_text identifies it).\n\n"
        "SKIP: trivial/obvious info, things easily re-discovered, raw data dumps, and temporary task state."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["add", "replace", "remove"],
                "description": "The action to perform.",
            },
            "target": {
                "type": "string",
                "enum": ["memory", "user"],
                "description": (
                    "Which memory store: 'memory' for personal notes, 'user' for owner profile."
                ),
            },
            "content": {
                "type": "string",
                "description": "The entry content. Required for 'add' and 'replace'.",
            },
            "old_text": {
                "type": "string",
                "description": "Short unique substring identifying the entry to replace or remove.",
            },
        },
        "required": ["action", "target"],
    },
}


class BuiltinMemoryProvider(MemoryProvider):
    """Provider that wraps a :class:`MemoryStore` for a single agent.

    The store is created externally and passed in so the same instance
    can be referenced by other subsystems (e.g. context-builder for the
    system prompt snapshot).
    """

    def __init__(self, store: MemoryStore):
        self._store = store

    @property
    def name(self) -> str:
        return "builtin"

    @property
    def store(self) -> MemoryStore:
        """Underlying store — exposed for context-builder + tests."""
        return self._store

    # -- Core lifecycle ------------------------------------------------------

    def is_available(self) -> bool:
        """Built-in memory has no external requirements — always available."""
        return True

    def initialize(self, session_id: str, **kwargs) -> None:
        """Load entries from disk and capture the frozen snapshot.

        Idempotent: safe to call again on session switch. Re-reads from
        disk so any out-of-band writes between sessions are picked up
        in the new frozen snapshot.
        """
        self._store.load_from_disk()

    def system_prompt_block(self) -> str:
        """Concatenate the MEMORY + OWNER blocks for the system prompt."""
        parts = []
        memory_block = self._store.format_for_system_prompt("memory")
        if memory_block:
            parts.append(memory_block)
        owner_block = self._store.format_for_system_prompt("user")
        if owner_block:
            parts.append(owner_block)
        return "\n\n".join(parts)

    def get_tool_schemas(self) -> List[Dict[str, Any]]:
        return [MEMORY_SCHEMA]

    def handle_tool_call(self, tool_name: str, args: Dict[str, Any], **kwargs) -> str:
        """Dispatch ``memory`` tool calls to the store. Returns JSON string."""
        if tool_name != "memory":
            return json.dumps({
                "success": False,
                "error": f"Unknown tool '{tool_name}' for builtin memory provider.",
            })

        action = args.get("action", "")
        target = args.get("target", "memory")
        content: Optional[str] = args.get("content")
        old_text: Optional[str] = args.get("old_text")

        if target not in {"memory", "user"}:
            return json.dumps({
                "success": False,
                "error": f"Invalid target '{target}'. Use 'memory' or 'user'.",
            })

        if action == "add":
            if not content:
                return json.dumps({
                    "success": False,
                    "error": "Content is required for 'add' action.",
                })
            result = self._store.add(target, content)

        elif action == "replace":
            if not old_text:
                return json.dumps({
                    "success": False,
                    "error": "old_text is required for 'replace' action.",
                })
            if not content:
                return json.dumps({
                    "success": False,
                    "error": "content is required for 'replace' action.",
                })
            result = self._store.replace(target, old_text, content)

        elif action == "remove":
            if not old_text:
                return json.dumps({
                    "success": False,
                    "error": "old_text is required for 'remove' action.",
                })
            result = self._store.remove(target, old_text)

        else:
            return json.dumps({
                "success": False,
                "error": f"Unknown action '{action}'. Use: add, replace, remove",
            })

        return json.dumps(result, ensure_ascii=False)

    def shutdown(self) -> None:
        """No-op — the store is file-backed, nothing to flush."""

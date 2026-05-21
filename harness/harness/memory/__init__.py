"""Memory subsystem — file-backed MEMORY.md / OWNER.md per agent.

Wires together:
- :class:`MemoryStore` — per-agent file-backed store with threat scanning,
  atomic writes, and frozen system-prompt snapshot.
- :class:`MemoryProvider` — ABC for pluggable backends.
- :class:`BuiltinMemoryProvider` — wraps ``MemoryStore`` as a provider.
- :class:`MemoryManager` — orchestrates the builtin + at most one external.
- :class:`StreamingContextScrubber` — fence/scrubber for memory-context
  blocks in streaming output (security-load-bearing).
"""

from harness.memory.builtin_provider import MEMORY_SCHEMA, BuiltinMemoryProvider
from harness.memory.manager import MemoryManager
from harness.memory.provider import MemoryProvider
from harness.memory.scrubber import (
    StreamingContextScrubber,
    build_memory_context_block,
    sanitize_context,
)
from harness.memory.store import ENTRY_DELIMITER, MemoryStore

__all__ = [
    "ENTRY_DELIMITER",
    "MEMORY_SCHEMA",
    "BuiltinMemoryProvider",
    "MemoryManager",
    "MemoryProvider",
    "MemoryStore",
    "StreamingContextScrubber",
    "build_memory_context_block",
    "sanitize_context",
]

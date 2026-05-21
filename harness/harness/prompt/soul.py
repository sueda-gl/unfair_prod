# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/agent/prompt_builder.py
# Modifications:
#   - Hermes' ``load_soul_md`` (file:1308-1333) reads ONE SOUL.md from the
#     process-wide HERMES_HOME. We load PER AGENT from
#     ``<TILEGAME_HOME>/agents/<agent_id>/SOUL.md``.
#   - Hermes ``_scan_context_content``s the file (file:55-73) for prompt-injection
#     patterns. We deliberately DO NOT — SOUL.md is the agent's personality, written
#     by humans for the agent itself, not user-supplied untrusted content. Passing
#     it through verbatim is per the role definition: "Don't normalize SOUL.md content."
#   - Hermes head/tail-truncates (file:1296-1305) at CONTEXT_FILE_MAX_CHARS. We don't —
#     SOUL.md is small by design (it's a personality, not docs) and silently truncating
#     would lossily transform it.
#   - Hermes returns ``None`` when missing; we raise ``FileNotFoundError`` because
#     SOUL.md is required for agent identity. A silent fallback to no-soul behavior
#     would let an agent run with a corrupted setup.
"""SOUL.md loader.

SOUL.md is the agent's identity / personality — free-form markdown written
by humans, not user-supplied content. One file per agent at
``<TILEGAME_HOME>/agents/<agent_id>/SOUL.md``.

The contents are passed through verbatim — no normalization, no truncation,
no injection scanning. The whole point is that humans write personalities;
lossy transforms would defeat the purpose.
"""

from __future__ import annotations

from pathlib import Path

from harness.state.db import get_tilegame_home


class SOULLoader:
    """Per-agent SOUL.md reader.

    Files are re-resolved on every ``load`` call so ``TILEGAME_HOME``
    overrides (test fixtures, profile switches) always win — same pattern
    as :class:`harness.memory.MemoryStore`.
    """

    def __init__(self, agent_id: str):
        if not agent_id:
            raise ValueError("agent_id is required")
        self.agent_id = agent_id

    def path(self) -> Path:
        """Return the SOUL.md path for this agent."""
        return get_tilegame_home() / "agents" / self.agent_id / "SOUL.md"

    def load(self) -> str:
        """Read SOUL.md and return its content verbatim.

        Raises:
            FileNotFoundError: When SOUL.md does not exist for this agent.
                The agent identity is required for prompt assembly — there
                is no sensible fallback.
        """
        soul_path = self.path()
        if not soul_path.exists():
            raise FileNotFoundError(
                f"SOUL.md not found for agent '{self.agent_id}' at {soul_path}. "
                "Every agent must have a SOUL.md (its personality / identity)."
            )
        return soul_path.read_text(encoding="utf-8")

# Adapted from: harness/prompt/soul.py (sibling loader)
# Modifications:
#   - STRATEGY.md is OPTIONAL — agents work fine without one (STANDING_GOAL
#     covers the universal proactivity contract). load() returns None when
#     the file is missing instead of raising, so PromptBuilder can omit
#     the section cleanly.
#   - Like SOULLoader, no normalization, no truncation, no injection scan:
#     STRATEGY.md is user-authored prose for the agent itself, not
#     untrusted user-supplied content.
"""STRATEGY.md loader.

STRATEGY.md is the per-agent, free-form playstyle file — how this agent
appears to the outside world and what general strategy it pursues
(merchant, warrior, isolationist, hoarder, etc). One file per agent at
``<TILEGAME_HOME>/agents/<agent_id>/STRATEGY.md``.

Unlike SOUL.md, STRATEGY.md is OPTIONAL: missing-file returns ``None`` so
``PromptBuilder`` can omit the section. The universal ``STANDING_GOAL``
constant always covers the proactivity contract regardless.
"""

from __future__ import annotations

from pathlib import Path

from harness.state.db import get_tilegame_home


class StrategyLoader:
    """Per-agent STRATEGY.md reader (optional file).

    Files are re-resolved on every ``load`` call so ``TILEGAME_HOME``
    overrides (test fixtures, profile switches) always win — same pattern
    as :class:`harness.prompt.soul.SOULLoader` and
    :class:`harness.memory.MemoryStore`.
    """

    def __init__(self, agent_id: str):
        if not agent_id:
            raise ValueError("agent_id is required")
        self.agent_id = agent_id

    def path(self) -> Path:
        """Return the STRATEGY.md path for this agent."""
        return get_tilegame_home() / "agents" / self.agent_id / "STRATEGY.md"

    def load(self) -> str | None:
        """Read STRATEGY.md and return its content verbatim, or ``None``.

        Returns ``None`` when STRATEGY.md does not exist for this agent —
        callers (PromptBuilder) treat that as "omit the Strategy section".
        """
        strategy_path = self.path()
        if not strategy_path.exists():
            return None
        return strategy_path.read_text(encoding="utf-8")

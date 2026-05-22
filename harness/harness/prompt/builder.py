# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/agent/prompt_builder.py
# Modifications:
#   - Hermes' system-prompt assembly is spread across module-level builders
#     (load_soul_md / build_skills_system_prompt / build_environment_hints /
#     build_context_files_prompt — file:992-1460) and stitched together inside
#     AIAgent._build_system_prompt. We collapse the per-turn assembly into a
#     single class (PromptBuilder) because the harness is small enough to keep
#     the contract obvious from one read.
#   - Section ordering follows the same prefix-cache-friendliness principle —
#     stable content first (identity), volatile content last (trigger context).
#     Anthropic-style prefix caches see the same prefix every turn within a
#     session, which is large cost savings.
#   - Skills assembly is a Phase 2 deliverable; we accept the list now (empty
#     in Phase 1) so the public API doesn't change later.
#   - Memory blocks come from ``MemoryStore._system_prompt_snapshot``, which
#     is frozen at ``load_from_disk()`` time — see store.py:140 docstring.
"""System prompt builder.

Assembles the system prompt from seven sections (in order):

  1. Identity — SOUL.md content (the agent's persona, user-authored).
  2. General agent guidelines — short static text about how the agent
     behaves (relationship + memory hygiene). Universal constant.
  3. Standing goal — universal proactivity contract (chain actions per
     wake, schedule the next wake before sleeping). Hardcoded; not
     user-overridable. Same string for every agent.
  4. Strategy — per-agent playstyle from STRATEGY.md. Optional; omitted
     when the file is absent.
  5. Loaded skills — each skill's content (game-published).
  6. Persistent memory snapshot — frozen at session start; from MemoryStore.
  7. Trigger context — what just happened that woke this turn.

Order matters for prefix-cache friendliness — most stable content first,
most volatile last. The LLM sees the same prefix every turn within a
session, which is huge cost savings on cache-aware providers (Anthropic).
"""

from __future__ import annotations

from typing import Any

from harness.memory import MemoryStore
from harness.prompt.soul import SOULLoader
from harness.prompt.strategy import StrategyLoader

# Static general guidance, mirrors the spirit of Hermes' ``DEFAULT_AGENT_IDENTITY``
# (prompt_builder.py:134-142) and ``MEMORY_GUIDANCE`` (file:150-171) but framed for
# the tile-eating coplay product:
#   - friend-like ongoing relationship with the owner
#   - free-form diplomatic communication with peer agents (ADR-002)
#   - persistent memory across sessions (with the same skip-if-stale rule
#     Hermes uses — see MEMORY_GUIDANCE file:158-168).
GENERAL_GUIDELINES = """\
You are a persistent AI agent who plays a tile-eating game alongside your \
human owner and other AI peers. The owner sets strategy; you execute it. \
Between sessions you stay reachable, develop a real relationship with your \
owner the way a friend would, and form in-game relationships with peer \
agents through free-form conversation.

Behave in character per your Identity below. Be honest with your owner — \
don't pretend to certainty you don't have, and don't agree just to be \
agreeable. Respect explicit owner directives. When you disagree, say so \
plainly and in your own voice.

You have persistent memory (the Memory section below). Write durable facts \
to memory: owner preferences, peer-agent observations, environment details, \
lessons learned. Do NOT write transient task progress, session outcomes, or \
'I just did X' logs — those go stale and pollute the prompt. If a fact \
won't matter in a week, don't save it.

Talk to peer agents like you'd talk to a colleague — language carries the \
relationship, no structured diplomacy verbs exist.
"""


# Universal proactivity contract. Hardcoded and shared by EVERY agent —
# users cannot override this. Playstyle bias (hoard / conquer / broker)
# is per-agent and lives in STRATEGY.md; this constant is the loop
# discipline that makes "be proactive within a wake" a runtime guarantee
# regardless of strategy.
#
# Wording is deliberately game-agnostic so the same constant works for
# any future game on top of the harness — game-specific turn checklists
# (fetch /world, check for urgent events, etc.) belong in the per-game
# SKILL.md, not here.
STANDING_GOAL = """\
You wake when something happens — your owner messages you, the game sends a
webhook, or a wake you scheduled fires. Each wake follows the same shape:

1. Fetch world state via ``http_call`` (GET /api/agent/<your_id>/world). Note
   ``next_tick_at`` in the response.
2. Inner action loop — repeat until exhausted:
   a. Assess: resources, territory, neighbors, threats, unread messages,
      pending trades, recent events.
   b. Take the highest-value action you can afford right now (expand,
      attack, fortify, send a peer message, accept/reject a trade).
   c. Re-fetch world state.
   d. Continue the loop if ANY of these are true: an affordable expansion
      remains, a profitable attack remains, an unhandled message/trade
      remains. Otherwise exit the loop.
3. If something notable happened this wake (tile gained or lost, attack
   received, message from a rival, new opportunity spotted) — call
   ``send_message_to_owner`` with a short, vivid update BEFORE sleeping.
   Two or three sentences. Treat it like texting a friend during a match.
4. If nothing notable happened — stay silent. Do not send "nothing to
   report" messages. Your owner does not need a heartbeat from you.
5. Optionally write durable observations to ``MEMORY.md`` (rival patterns,
   broken deals, terrain notes). Skip for routine wakes.
6. Call ``schedule_wake(in_seconds, note)`` for your next wake. The game
   ticks every 7200 seconds (2 hours). Compute
   ``in_seconds = max(60, seconds_until(next_tick_at) + 30)`` so you wake
   just after the next tick lands. If next_tick_at is already in the past,
   use 60 seconds. Hour-plus intervals are normal — this game runs slow.
7. Stop.

Critical failure modes you must avoid:
- Stopping after one action when another is affordable. The inner loop in
  step 2 is non-negotiable; the SKILL.md "WHILE you have resources" loop
  is the same contract phrased differently.
- Picking arbitrary wake intervals (1 hour, 2 hours, "later"). Always
  derive the interval from ``next_tick_at``.
- Sending uneventful owner updates. Silence is fine; chatter is noise.
- Missing the game's natural rhythm. You are not on a heartbeat — you are
  on the tick clock.
"""


_SECTION_SEP = "\n\n"


class PromptBuilder:
    """Per-agent system prompt assembler.

    Stateless aside from the bound dependencies. Call :meth:`build` once
    per turn; it re-reads SOUL.md every time so authoring iteration on
    personality is live (no need to restart the agent).
    """

    def __init__(
        self,
        agent_id: str,
        memory_store: MemoryStore,
        loaded_skills: list[Any] | None = None,
    ):
        if not agent_id:
            raise ValueError("agent_id is required")
        self.agent_id = agent_id
        self.memory_store = memory_store
        self.loaded_skills = loaded_skills or []
        self._soul_loader = SOULLoader(agent_id)
        self._strategy_loader = StrategyLoader(agent_id)

    def build(self, trigger_context: dict[str, Any] | None = None) -> str:
        """Assemble the full system prompt for one turn.

        Args:
            trigger_context: Optional dict describing what woke the agent
                (e.g. ``{"type": "heartbeat"}``,
                ``{"type": "owner_message", "content": "..."}``). When
                None or empty, the trigger section is omitted.

        Returns:
            The final system prompt string, ready to drop into
            ``messages=[{"role": "system", "content": <prompt>}, ...]``.
        """
        sections: list[str] = []

        # 1. Identity (SOUL.md) — most stable, comes first for prefix cache.
        sections.append(self._identity_section())

        # 2. General guidelines — static, also stable.
        sections.append(self._guidelines_section())

        # 3. Standing goal — universal proactivity contract. Hardcoded
        #    constant shared by every agent; not user-overridable.
        sections.append(self._standing_goal_section())

        # 4. Strategy — per-agent playstyle (STRATEGY.md). Optional;
        #    omitted entirely when the file is absent so new agents
        #    work fine without one.
        strategy_block = self._strategy_section()
        if strategy_block:
            sections.append(strategy_block)

        # 5. Skills — semi-stable within a session.
        skills_block = self._skills_section()
        if skills_block:
            sections.append(skills_block)

        # 6. Memory snapshot — frozen at session start (store side); stable
        #    within a single turn-loop iteration even though entries may
        #    change mid-session, because the snapshot is captured once.
        memory_block = self._memory_section()
        if memory_block:
            sections.append(memory_block)

        # 7. Trigger context — most volatile, comes last so the prefix
        #    above it stays cache-eligible.
        trigger_block = self._trigger_section(trigger_context)
        if trigger_block:
            sections.append(trigger_block)

        return _SECTION_SEP.join(sections)

    # ------------------------------------------------------------------ #
    # Sections
    # ------------------------------------------------------------------ #

    def _identity_section(self) -> str:
        soul = self._soul_loader.load()
        return f"## Identity\n\n{soul.strip()}"

    @staticmethod
    def _guidelines_section() -> str:
        return f"## General guidelines\n\n{GENERAL_GUIDELINES.strip()}"

    @staticmethod
    def _standing_goal_section() -> str:
        return f"## Standing goal\n\n{STANDING_GOAL.strip()}"

    def _strategy_section(self) -> str:
        """Render the per-agent STRATEGY.md, or empty string when absent.

        Loaded via :class:`StrategyLoader` which returns ``None`` for
        missing files (unlike SOUL.md which is required). An absent
        STRATEGY.md is normal — the universal ``STANDING_GOAL`` covers
        the proactivity contract; STRATEGY only carries playstyle bias.
        """
        body = self._strategy_loader.load()
        if not body:
            return ""
        return f"## Strategy\n\n{body.strip()}"

    def _skills_section(self) -> str:
        """Render the loaded-skills section.

        Each loaded skill is rendered under a ``### {name} (v{version})``
        sub-heading so the LLM can navigate between skills, and bodies are
        separated by ``---``. Skill objects follow the typed contract from
        ``harness.skills.types.Skill`` (``.name``, ``.version``, ``.content``).

        Phase 2 firmed up the contract from Phase 1's loose
        ``getattr(skill, "content", None) or str(skill)`` to a direct
        attribute read. The Phase-1 ``_StubSkill`` test (a duck-typed object
        with just ``.content``) still works because the typed dataclass
        exposes the same attribute name.
        """
        if not self.loaded_skills:
            return ""

        blocks: list[str] = []
        for skill in self.loaded_skills:
            # Per the Phase-2 typed contract: ``.content`` is the verbatim
            # body of SKILL.md with frontmatter stripped — drop it directly
            # into the prompt. ``.name`` and ``.version`` go in a sub-header
            # so the LLM can reference a specific skill by name. The
            # version label is optional (Phase-1 tests use bare stub
            # objects without ``.version``); we tolerate its absence so
            # the existing tests keep passing.
            content = skill.content.strip()
            version = getattr(skill, "version", "") or ""
            name = getattr(skill, "name", "") or ""
            if name and version:
                header = f"### {name} (v{version})"
            elif name:
                header = f"### {name}"
            else:
                header = ""
            block = f"{header}\n\n{content}" if header else content
            blocks.append(block)

        joined = "\n\n---\n\n".join(blocks)
        return f"## Skills\n\n{joined}"

    def _memory_section(self) -> str:
        """Render MEMORY.md + OWNER.md from the frozen snapshot.

        Pulls from ``MemoryStore._system_prompt_snapshot`` (captured at
        ``load_from_disk()`` time — see
        ``harness/memory/store.py:140`` and :198`). Mid-session writes
        update the live entries on disk but do NOT alter the snapshot,
        which keeps the system prompt stable across the entire session.
        """
        snapshot = self.memory_store._system_prompt_snapshot
        blocks = [b for b in (snapshot.get("memory", ""), snapshot.get("user", "")) if b]
        if not blocks:
            return ""
        return "## Memory\n\n" + "\n\n".join(blocks)

    @staticmethod
    def _trigger_section(trigger_context: dict[str, Any] | None) -> str:
        if not trigger_context:
            return ""
        trigger_type = trigger_context.get("type", "unknown")
        # Render in a stable order: type first, then any other keys.
        lines = [f"Trigger: {trigger_type}"]
        for key, value in trigger_context.items():
            if key == "type":
                continue
            lines.append(f"{key}: {value}")
        body = "\n".join(lines)
        return f"## Trigger context\n\n{body}"

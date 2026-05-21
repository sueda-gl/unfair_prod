# Tier 3 (new code mirroring Hermes' approach).
# Hermes' fork pattern lives in agent/background_review.py:309-475 — it
# spawns an ``AIAgent`` daemon thread, inherits the parent's live runtime
# (credentials, cached system prompt, base_url, api_mode), pins a tool
# whitelist for the fork, and runs the review prompt against the
# parent's conversation snapshot. We borrow the *shape* — spawn a child
# runtime with restricted toolset + appended system prompt + runs on a
# separate task — without the elaborate review-specific scaffolding
# (memory-write-origin pinning, suppressed status output, devnull-
# redirected teardown, etc.). v2 creative-mode subroutines will revisit
# this with the full Hermes pattern once the use case is concrete.
"""Fork primitive — spawn a child :class:`AgentRuntime`.

For v1 the fork primitive only has to *exist* and be testable — its real
consumers are v2 features (creative-mode subroutines, background
memory/skill curation, structured-payload proposals). Building it now
keeps the architectural commitment (ADR-005's forward-compat hooks)
honest without locking in details we don't yet need.

Fork shape:
  - Same ``agent_id``, same identity (same memory store, same SOUL.md).
  - Different system-prompt suffix (appended to whatever PromptBuilder
    produces — the fork can carry mode-specific instructions like
    "you are reviewing the conversation, save useful memory").
  - Restricted toolset (a name set passed at fork time; the fork's
    dispatch only sees those tools).
  - ``agent_context="subagent"`` propagated to memory hooks per the
    memory-builder followup.
  - Runs each ``handle_trigger`` on its own asyncio task (caller can
    ``await`` the returned task to wait for completion).

The fork inherits the parent's :class:`LLMClient` instance directly so
it hits the same prefix cache (Hermes' cost-saving rationale at
``background_review.py:411-420``). It does NOT clone the SessionDB —
the parent's DB is reused so the fork's transcript is queryable from
the parent's session lineage.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from harness.loop.runtime import AgentRuntime
from harness.loop.triggers import Trigger
from harness.prompt.builder import PromptBuilder

logger = logging.getLogger(__name__)


class ForkedRuntime(AgentRuntime):
    """A child :class:`AgentRuntime` with overridden prompt + toolset.

    Subclass so callers can ``isinstance(rt, ForkedRuntime)`` for
    introspection (logs, tests). Behavior is the same except for two
    overrides:
      - ``_inner_loop`` filters tool defs to ``self._toolset_whitelist``
        when set.
      - The system prompt always appends ``self._system_prompt_suffix``.
    """

    def __init__(
        self,
        parent: AgentRuntime,
        *,
        mode: str,
        toolset_override: list[str] | None,
        system_prompt_override: str | None,
    ):
        # Reuse the parent's bound deps. The child gets its own
        # PromptBuilder instance because we mutate ``loaded_skills`` on
        # it per turn — sharing the parent's would race with parallel
        # turns. The skill registry + memory store are immutable from
        # the runtime's POV, so they can be shared.
        child_prompt_builder = PromptBuilder(
            agent_id=parent.agent_id,
            memory_store=parent.memory_store,
            loaded_skills=list(parent.prompt_builder.loaded_skills),
        )
        super().__init__(
            agent_id=parent.agent_id,
            config=parent.config,
            llm_client=parent.llm_client,
            memory_manager=parent.memory_manager,
            memory_store=parent.memory_store,
            prompt_builder=child_prompt_builder,
            session_db=parent.session_db,
            skill_registry=parent.skill_registry,
            budget_factory=parent._budget_factory,
            agent_context="subagent",
        )
        self.mode = mode
        self._toolset_whitelist: set[str] | None = (
            set(toolset_override) if toolset_override is not None else None
        )
        self._system_prompt_suffix = system_prompt_override or ""

    # Override the trigger context so the system prompt knows this is a
    # forked execution mode — the prompt builder reads ``trigger_context``
    # and renders it in the prompt; carrying the fork mode there gives
    # the model a signal without us having to splice the suffix into
    # PromptBuilder's section order.
    def _build_trigger_context(self, trigger: Trigger) -> dict[str, Any]:  # type: ignore[override]
        base = super()._build_trigger_context(trigger)
        base["fork_mode"] = self.mode
        if self._system_prompt_suffix:
            base["fork_instructions"] = self._system_prompt_suffix
        return base

    def _tool_names_filter(self) -> set[str] | None:  # type: ignore[override]
        """Apply the fork's toolset whitelist when set."""
        return set(self._toolset_whitelist) if self._toolset_whitelist else None


def fork_agent(
    parent: AgentRuntime,
    *,
    mode: str,
    toolset_override: list[str] | None = None,
    system_prompt_override: str | None = None,
) -> ForkedRuntime:
    """Create a forked runtime for ``parent``.

    The fork does NOT auto-run — callers schedule the fork's trigger
    handling themselves (typically via :meth:`run_in_task`). Returning
    the runtime handle lets tests assert on the runtime independent of
    its event-loop scheduling.

    Args:
        parent: The parent :class:`AgentRuntime`.
        mode: Free-form mode label (e.g. ``"background_review"``,
            ``"creative_proposal"``). Surfaced to the model via
            ``trigger_context["fork_mode"]``.
        toolset_override: Optional list of tool names the fork is
            allowed to call. ``None`` means inherit the parent's full
            toolset (no restriction).
        system_prompt_override: Optional string appended to the
            trigger-context block in the system prompt. Lets the caller
            tell the fork "you are in review mode, save memory and
            exit" without rebuilding PromptBuilder.

    Returns:
        The :class:`ForkedRuntime` ready to receive a trigger.
    """
    return ForkedRuntime(
        parent,
        mode=mode,
        toolset_override=toolset_override,
        system_prompt_override=system_prompt_override,
    )


def run_in_task(
    fork: ForkedRuntime,
    trigger: Trigger,
) -> asyncio.Task:
    """Schedule ``fork.handle_trigger(trigger)`` as a separate asyncio task.

    Mirrors Hermes' ``threading.Thread + start()`` shape from
    ``background_review.py:_spawn_background_review`` (the actual thread
    construction is in run_agent.py; the worker lives in
    background_review.py). We use asyncio because the runtime is
    async-native — same isolation, no thread bridging.
    """
    return asyncio.create_task(fork.handle_trigger(trigger))


__all__ = ["ForkedRuntime", "fork_agent", "run_in_task"]

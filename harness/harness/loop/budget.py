# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/agent/iteration_budget.py
# Modifications:
#   - Default max_total = 25 (the role-file spec says "Default: 25 iterations
#     per turn"). Hermes' default is 90 for the parent agent and 50 for
#     subagents — the harness is one-shot per trigger so a tighter cap is the
#     right shape. Callers (loop-builder, eventually per-trigger overrides)
#     can pass a different cap.
#   - Dropped Hermes' ``refund()``-for-``execute_code``-only convention from
#     the docstring; we don't have ``execute_code`` in v1. The method itself
#     is kept (it's tiny and would still apply to any future "cheap" tool the
#     loop wants to refund).
#   - Otherwise vendored verbatim in spirit: thread-safe consume/used/remaining,
#     ``threading.Lock`` (not RLock — no callbacks re-enter from the same thread).
"""Per-turn iteration budget for the agent runtime.

Each trigger handled by :class:`harness.loop.AgentRuntime` instantiates a
fresh :class:`IterationBudget`. The budget is consumed once per LLM call
that produced tool calls (i.e. once per inner-loop round); a turn that
ends in a text response doesn't need to consume because the loop exits
anyway. When the budget is exhausted, the loop exits with
``exit_reason="budget_exhausted"`` and the partial transcript is still
persisted.
"""

from __future__ import annotations

import threading


# Default cap for a single trigger's tool-call rounds. Picked from the role
# spec ("Default: 25 iterations per turn"). Hermes' default is 90 for a parent
# turn — much higher because Hermes turns include the user's whole message
# stream; our trigger-driven turns are short by design.
DEFAULT_MAX_ITERATIONS = 25


class IterationBudget:
    """Thread-safe iteration counter for one trigger's inner loop.

    Allocate one per :class:`harness.loop.Trigger` (the runtime does this in
    :meth:`AgentRuntime.handle_trigger`). ``consume()`` returns False when
    the cap is hit; the loop must exit gracefully in that case.
    """

    def __init__(self, max_total: int = DEFAULT_MAX_ITERATIONS):
        if max_total <= 0:
            raise ValueError("max_total must be > 0")
        self.max_total = max_total
        self._used = 0
        self._lock = threading.Lock()

    def consume(self) -> bool:
        """Try to consume one iteration. Returns True on success.

        Returns False when ``used >= max_total`` — caller must exit the
        inner loop with ``exit_reason="budget_exhausted"``.
        """
        with self._lock:
            if self._used >= self.max_total:
                return False
            self._used += 1
            return True

    def refund(self) -> None:
        """Give back one iteration. Reserved for cheap tool rounds.

        Hermes uses this for ``execute_code`` (programmatic-only tool
        rounds). The harness has no such tool today; the method stays
        because adding it later is a one-line change at the call site.
        """
        with self._lock:
            if self._used > 0:
                self._used -= 1

    @property
    def used(self) -> int:
        with self._lock:
            return self._used

    @property
    def remaining(self) -> int:
        with self._lock:
            return max(0, self.max_total - self._used)


__all__ = ["DEFAULT_MAX_ITERATIONS", "IterationBudget"]

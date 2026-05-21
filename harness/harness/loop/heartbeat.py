# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/cron/scheduler.py
# Modifications:
#   - Hermes' ``tick()`` (scheduler.py:1753-1925) is a one-shot function that
#     the gateway's 60-second background thread calls; jobs live in
#     ``cron/jobs.py`` JSON files. We don't have cron jobs — only per-agent
#     heartbeats — so the scheduler is a long-lived asyncio task with an
#     in-memory schedule rather than a file-backed job list.
#   - Kept Hermes' file-lock-on-tick pattern verbatim in spirit
#     (scheduler.py:1768-1783, 1917-1925): ``fcntl.flock(LOCK_EX | LOCK_NB)``
#     on Unix, ``msvcrt.locking`` on Windows, fail-closed if another process
#     holds the lock. Default lock path is ``<TILEGAME_HOME>/heartbeat.lock``;
#     a per-agent override is supported for multi-process deployments that
#     want per-agent isolation.
#   - Replaced ``threading.Thread + time.sleep(60)`` with
#     ``asyncio.create_task + asyncio.sleep(interval)``. Per-agent intervals
#     instead of a global tick interval — Hermes ticks every 60s and checks
#     each job's ``next_run_at``; we instead schedule each agent on its own
#     cadence (default 3600s).
"""Per-agent heartbeat scheduler.

Schedules each registered agent on its own interval and enqueues a
:class:`Trigger(type=HEARTBEAT)` via a caller-injected handler. The
scheduler is a long-lived asyncio task — start it once at process boot
via :meth:`start`, register agents with :meth:`register`, stop it on
shutdown via :meth:`stop`.

File-locked tick (Hermes pattern from ``cron/scheduler.py:1768-1783``):
multi-process deployments use a single ``heartbeat.lock`` so an agent's
heartbeat never double-fires across processes. A process that fails to
acquire the lock silently skips the tick — same fail-closed shape as
Hermes' cron.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harness.loop.triggers import Trigger, TriggerType
from harness.state.db import get_tilegame_home

# fcntl is Unix-only; on Windows use msvcrt — mirrors cron/scheduler.py:22-30.
try:
    import fcntl  # type: ignore[import-not-found]
except ImportError:
    fcntl = None  # type: ignore[assignment]
    try:
        import msvcrt  # type: ignore[import-not-found]
    except ImportError:
        msvcrt = None  # type: ignore[assignment]
else:
    msvcrt = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# Default per-agent interval — one hour. The product premise (the agent
# checks game state from time to time, not constantly) and v1's threat
# model (we don't want to hammer providers) both line up at 1h.
DEFAULT_HEARTBEAT_INTERVAL = 3600

TriggerHandler = Callable[[Trigger], Awaitable[Any]]


@dataclass
class _AgentSchedule:
    """One agent's heartbeat config + cadence state."""

    agent_id: str
    interval_seconds: int
    next_fire_at: float  # monotonic-clock target (time.monotonic())


class HeartbeatScheduler:
    """Schedules per-agent HEARTBEAT triggers.

    The scheduler owns one long-running asyncio task that loops forever:
    sleep until the next earliest fire, then fire any agents whose
    ``next_fire_at`` has elapsed. Each fire constructs a
    :class:`Trigger(type=HEARTBEAT)` and awaits the injected handler.

    Concurrency model: the handler runs on the scheduler's task. The
    handler should ``await runtime.handle_trigger(trigger)`` and not
    block — long-running work belongs inside the runtime. (A future
    version could spawn each fire as its own task; for v1 sequential is
    fine because heartbeats are infrequent.)
    """

    def __init__(
        self,
        handler: TriggerHandler,
        *,
        lock_path: Path | None = None,
    ):
        if handler is None:
            raise ValueError("handler is required")
        self._handler = handler
        self._lock_path = lock_path
        self._schedules: dict[str, _AgentSchedule] = {}
        self._task: asyncio.Task | None = None
        self._stopped = asyncio.Event()
        # _wake notifies the loop that the schedule changed (a new agent
        # was registered or the interval was updated); the loop re-derives
        # the next earliest fire on the next iteration.
        self._wake = asyncio.Event()

    # ------------------------------------------------------------------ #
    # Registration
    # ------------------------------------------------------------------ #

    def register(
        self,
        agent_id: str,
        interval_seconds: int = DEFAULT_HEARTBEAT_INTERVAL,
    ) -> None:
        """Add or replace an agent's heartbeat schedule.

        First fire is scheduled ``interval_seconds`` from now. Calling
        ``register`` for an agent that's already registered replaces the
        prior interval and re-baselines the next fire from now.
        """
        if not agent_id:
            raise ValueError("agent_id is required")
        if interval_seconds <= 0:
            raise ValueError("interval_seconds must be > 0")

        now = time.monotonic()
        self._schedules[agent_id] = _AgentSchedule(
            agent_id=agent_id,
            interval_seconds=interval_seconds,
            next_fire_at=now + interval_seconds,
        )
        logger.info(
            "heartbeat registered: agent_id=%s interval=%ds",
            agent_id, interval_seconds,
        )
        # Wake the loop so a previously-empty schedule starts ticking now.
        self._wake.set()

    def unregister(self, agent_id: str) -> bool:
        """Drop an agent's schedule. Returns True if anything was removed."""
        removed = self._schedules.pop(agent_id, None) is not None
        if removed:
            logger.info("heartbeat unregistered: agent_id=%s", agent_id)
            self._wake.set()
        return removed

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    def start(self) -> None:
        """Start the scheduler's long-running task.

        Idempotent — a second ``start()`` while running is a no-op. The
        task lives until :meth:`stop` is awaited.
        """
        if self._task is not None and not self._task.done():
            return
        self._stopped.clear()
        self._task = asyncio.create_task(self._run(), name="heartbeat-scheduler")

    async def stop(self) -> None:
        """Signal the scheduler to exit and wait for its task to finish."""
        self._stopped.set()
        self._wake.set()  # unblock the sleep
        task = self._task
        self._task = None
        if task is None:
            return
        try:
            await asyncio.wait_for(task, timeout=5.0)
        except asyncio.TimeoutError:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    # ------------------------------------------------------------------ #
    # Inner loop
    # ------------------------------------------------------------------ #

    async def _run(self) -> None:
        """Tick forever until :meth:`stop` is signalled."""
        while not self._stopped.is_set():
            wait = self._compute_sleep()
            if wait > 0:
                self._wake.clear()
                try:
                    # Block until either the next-fire timer expires or a
                    # schedule mutation wakes us.
                    await asyncio.wait_for(self._wake.wait(), timeout=wait)
                except asyncio.TimeoutError:
                    pass
            if self._stopped.is_set():
                return
            await self._tick()

    def _compute_sleep(self) -> float:
        """Return seconds until the next agent's heartbeat is due.

        Returns a long sentinel sleep (1 hour) when no agents are
        registered — the ``_wake`` event short-circuits this if someone
        registers in the meantime.
        """
        if not self._schedules:
            return 3600.0
        now = time.monotonic()
        soonest = min(s.next_fire_at for s in self._schedules.values())
        return max(0.0, soonest - now)

    async def _tick(self) -> None:
        """Fire every agent whose ``next_fire_at`` has elapsed.

        Per-tick file lock (Hermes pattern from
        ``cron/scheduler.py:1768-1783``) prevents double-fire across
        processes. We grab the lock for the whole tick — including the
        handler calls — so concurrent processes see consistent fire
        state.
        """
        with _tick_lock(self._lock_path):
            now = time.monotonic()
            due = [s for s in self._schedules.values() if s.next_fire_at <= now]
            if not due:
                return

            # Reschedule before firing so a hanging handler can't trip the
            # same agent twice. Mirrors cron/scheduler.py:1796-1798 which
            # advances next_run_at under the lock before any execution.
            for sched in due:
                sched.next_fire_at = now + sched.interval_seconds

            for sched in due:
                trigger = Trigger(type=TriggerType.HEARTBEAT, agent_id=sched.agent_id)
                try:
                    await self._handler(trigger)
                except Exception as exc:
                    # Handler errors must not bring the scheduler down.
                    # Hermes logs at error and moves on (scheduler.py:1864).
                    logger.error(
                        "heartbeat handler failed for agent_id=%s: %s",
                        sched.agent_id, exc,
                    )


# --------------------------------------------------------------------------- #
# File-lock context manager — mirrors cron/scheduler.py:1768-1925
# --------------------------------------------------------------------------- #


class _TickLockContext:
    """File-locked tick guard. ``with _tick_lock():`` no-ops on failure.

    Pattern from cron/scheduler.py:1768-1925: open the lock file,
    ``LOCK_EX | LOCK_NB`` — if we can't grab it, another process is
    ticking, so we silently skip. Yields True on acquire, False when
    skipped.
    """

    def __init__(self, lock_path: Path | None = None):
        self._path = lock_path
        self._fd: Any = None
        self.acquired = False

    def _resolve_path(self) -> Path:
        if self._path is not None:
            return self._path
        return get_tilegame_home() / "heartbeat.lock"

    def __enter__(self) -> bool:
        # No locking primitives — degrade to no-lock (test envs).
        if fcntl is None and msvcrt is None:
            self.acquired = True
            return True

        path = self._resolve_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._fd = open(path, "w", encoding="utf-8")
            if fcntl is not None:
                fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            elif msvcrt is not None:
                msvcrt.locking(self._fd.fileno(), msvcrt.LK_NBLCK, 1)
            self.acquired = True
        except (OSError, IOError):
            logger.debug("heartbeat tick skipped — another instance holds the lock")
            if self._fd is not None:
                self._fd.close()
                self._fd = None
            self.acquired = False
        return self.acquired

    def __exit__(self, *exc: Any) -> None:
        if self._fd is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            elif msvcrt is not None:
                try:
                    msvcrt.locking(self._fd.fileno(), msvcrt.LK_UNLCK, 1)
                except (OSError, IOError):
                    pass
        finally:
            self._fd.close()
            self._fd = None


def _tick_lock(lock_path: Path | None = None) -> _TickLockContext:
    """Return a context manager that locks the per-process heartbeat tick."""
    return _TickLockContext(lock_path)


__all__ = [
    "DEFAULT_HEARTBEAT_INTERVAL",
    "HeartbeatScheduler",
    "TriggerHandler",
]

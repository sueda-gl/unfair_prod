# Tier 3 (new code mirroring Hermes' approach).
# Hermes' cron subsystem (cron/jobs.py + cron/scheduler.py) backs jobs with a
# JSON file + an in-process tick thread. We mirror the scheduler *shape*
# (long-running task, fail-closed handler exceptions, claim-then-fire) but
# back it with SQLite — BEGIN IMMEDIATE in :meth:`ScheduledWakeStore.get_due_wakes`
# gives cross-process atomicity, so two harness processes can share a state.db
# without double-firing a wake. No file lock needed (the heartbeat scheduler
# uses one because its schedule is in-memory; ours is persisted).
"""One-shot scheduled wake-ups for agents.

Two classes:

  - :class:`ScheduledWakeStore` — SQLite-backed CRUD over the
    ``scheduled_wakes`` table. Atomic claim-then-fire via BEGIN IMMEDIATE
    so two scheduler instances can run side-by-side safely. Per-agent
    rate limit (50 pending) + note length cap (2000 chars) prevent
    runaway agents.

  - :class:`ScheduledWakeScheduler` — long-lived asyncio task that polls
    the store every ``tick_interval_seconds`` (default 10s) and dispatches
    a :class:`Trigger(type=SCHEDULED_WAKE)` for each due wake. Handler
    exceptions are logged and swallowed so the tick loop never dies.

Scope decision (ADR-010 — to be appended after this lands): one-shot
wakes only. No cron expressions, no subprocess execution, no owner-side
scheduling, no per-job delivery target. The agent schedules its own
future via the tool (see :mod:`harness.tools.schedule_tool`); when the
time arrives a new trigger fires through the same proactive loop that
handles heartbeats and webhooks.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from harness.loop.triggers import Trigger, TriggerType
from harness.state.session import SessionDB

logger = logging.getLogger(__name__)

# Cap a single agent's pending wake-up backlog. Prevents a misbehaving agent
# (or one in a tight self-reschedule loop) from filling the table indefinitely.
MAX_PENDING_PER_AGENT = 50

# Cap a single wake's note length. Notes ride through the LLM context as
# user-side text on fire; 2000 chars is generous for a self-addressed memo
# without crowding out the rest of the prompt.
MAX_NOTE_LENGTH = 2000

# Default tick cadence. Wakes are scheduled in seconds-to-minutes so we don't
# need fast polling — 10s lag on fire is fine for a self-scheduled tickler.
DEFAULT_TICK_INTERVAL_SECONDS = 10.0


TriggerHandler = Callable[[Trigger], Awaitable[Any]]


# ---------------------------------------------------------------------------
# Row representation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScheduledWake:
    """One row of the ``scheduled_wakes`` table.

    Frozen so callers can't mutate a returned row in place. Status is one
    of ``"pending"``, ``"fired"``, ``"cancelled"``. ``fired_at`` is set
    only when the scheduler claims the row; ``cancelled_at`` is set only
    when the agent cancels via the tool.
    """

    id: str
    agent_id: str
    wake_at: float
    note: str
    status: str
    created_at: float
    fired_at: float | None
    cancelled_at: float | None


def _row_to_wake(row: Any) -> ScheduledWake:
    """Adapt a sqlite3.Row (mapping-like) into :class:`ScheduledWake`."""
    return ScheduledWake(
        id=row["id"],
        agent_id=row["agent_id"],
        wake_at=row["wake_at"],
        note=row["note"] or "",
        status=row["status"],
        created_at=row["created_at"],
        fired_at=row["fired_at"],
        cancelled_at=row["cancelled_at"],
    )


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


class ScheduledWakeStoreError(Exception):
    """Raised for input-validation failures inside the store.

    Caught by the tool layer and surfaced as a clean ``tool_error`` string.
    Tests assert the message text to verify the right rejection branch
    fired.
    """


class ScheduledWakeStore:
    """SQLite-backed storage for scheduled wake-ups.

    Constructed with the process-wide :class:`SessionDB`; reuses its
    connection (and lock) so writes share the same transaction
    serialization as the rest of state. No separate connection / pool —
    one DB, one lock, one writer at a time (matching the rest of the
    state subsystem).
    """

    def __init__(self, session_db: SessionDB):
        if session_db is None:
            raise ValueError("ScheduledWakeStore requires a SessionDB")
        self._db = session_db

    # ------------------------------------------------------------------ #
    # Create
    # ------------------------------------------------------------------ #

    def add_wake(self, agent_id: str, wake_at: float, note: str = "") -> str:
        """Insert a pending wake row. Returns the new wake_id (uuid4 hex).

        Validates:
          * ``agent_id`` non-empty.
          * ``wake_at`` strictly in the future.
          * ``note`` length within :data:`MAX_NOTE_LENGTH`.
          * The agent has fewer than :data:`MAX_PENDING_PER_AGENT`
            pending wakes (the rate limit).

        The rate-limit count + insert run inside one BEGIN IMMEDIATE so
        two concurrent ``add_wake`` calls can't both race past the cap.
        """
        if not agent_id:
            raise ScheduledWakeStoreError("agent_id is required")
        if not isinstance(wake_at, (int, float)):
            raise ScheduledWakeStoreError("wake_at must be a number")
        now = time.time()
        if wake_at <= now:
            raise ScheduledWakeStoreError(
                f"wake_at ({wake_at}) must be strictly after now ({now})"
            )
        note = note or ""
        if not isinstance(note, str):
            raise ScheduledWakeStoreError("note must be a string")
        if len(note) > MAX_NOTE_LENGTH:
            raise ScheduledWakeStoreError(
                f"note length {len(note)} exceeds cap {MAX_NOTE_LENGTH}"
            )

        wake_id = uuid.uuid4().hex
        created_at = now

        def _do(conn: Any) -> str:
            cursor = conn.execute(
                "SELECT COUNT(*) FROM scheduled_wakes "
                "WHERE agent_id = ? AND status = 'pending'",
                (agent_id,),
            )
            pending_count = cursor.fetchone()[0]
            if pending_count >= MAX_PENDING_PER_AGENT:
                raise ScheduledWakeStoreError(
                    f"agent {agent_id!r} already has {pending_count} pending "
                    f"wakes (cap: {MAX_PENDING_PER_AGENT})"
                )
            conn.execute(
                """
                INSERT INTO scheduled_wakes
                    (id, agent_id, wake_at, note, status, created_at)
                VALUES (?, ?, ?, ?, 'pending', ?)
                """,
                (wake_id, agent_id, wake_at, note, created_at),
            )
            return wake_id

        return self._db._write(_do)

    # ------------------------------------------------------------------ #
    # Claim-then-fire (the cross-process-safe primitive)
    # ------------------------------------------------------------------ #

    def get_due_wakes(self, now: float, limit: int = 100) -> list[ScheduledWake]:
        """Atomically claim every pending wake whose ``wake_at <= now``.

        Returns the claimed rows (now in ``status='fired'``). This is the
        cross-process-safety primitive: two scheduler instances can run
        side-by-side and each row fires exactly once. BEGIN IMMEDIATE
        acquires SQLite's write lock at transaction start, so the SELECT
        + UPDATE happen under a single exclusive write window.

        ``limit`` caps the per-tick batch size — even if a thousand wakes
        come due at once we don't claim+dispatch them all in one tick (a
        slow handler would starve other agents).
        """
        if limit <= 0:
            return []

        def _do(conn: Any) -> list[ScheduledWake]:
            rows = conn.execute(
                """
                SELECT * FROM scheduled_wakes
                WHERE status = 'pending' AND wake_at <= ?
                ORDER BY wake_at ASC
                LIMIT ?
                """,
                (now, limit),
            ).fetchall()
            if not rows:
                return []
            claimed: list[ScheduledWake] = []
            for row in rows:
                conn.execute(
                    "UPDATE scheduled_wakes SET status='fired', fired_at=? "
                    "WHERE id=? AND status='pending'",
                    (now, row["id"]),
                )
                wake = _row_to_wake(row)
                # Reflect the post-update state — the row object we return
                # should match what a subsequent SELECT would show.
                claimed.append(
                    ScheduledWake(
                        id=wake.id,
                        agent_id=wake.agent_id,
                        wake_at=wake.wake_at,
                        note=wake.note,
                        status="fired",
                        created_at=wake.created_at,
                        fired_at=now,
                        cancelled_at=wake.cancelled_at,
                    )
                )
            return claimed

        return self._db._write(_do)

    # ------------------------------------------------------------------ #
    # Reads + cancel
    # ------------------------------------------------------------------ #

    def list_pending(self, agent_id: str) -> list[ScheduledWake]:
        """Return this agent's pending wakes, ordered by fire time ascending."""
        if not agent_id:
            return []
        with self._db._lock:
            rows = self._db._conn.execute(
                """
                SELECT * FROM scheduled_wakes
                WHERE agent_id = ? AND status = 'pending'
                ORDER BY wake_at ASC
                """,
                (agent_id,),
            ).fetchall()
        return [_row_to_wake(r) for r in rows]

    def cancel(self, wake_id: str, agent_id: str) -> bool:
        """Cancel one of this agent's pending wakes. Returns True iff updated.

        Atomic: only flips ``pending → cancelled``. A row owned by a
        different agent, a row already fired, or a non-existent row all
        return False — the agent never silently cancels someone else's
        wake, and cancelling an already-fired wake is a no-op.
        """
        if not wake_id or not agent_id:
            return False
        cancelled_at = time.time()

        def _do(conn: Any) -> bool:
            cursor = conn.execute(
                """
                UPDATE scheduled_wakes
                SET status = 'cancelled', cancelled_at = ?
                WHERE id = ? AND agent_id = ? AND status = 'pending'
                """,
                (cancelled_at, wake_id, agent_id),
            )
            return cursor.rowcount > 0

        return self._db._write(_do)

    def get(self, wake_id: str) -> ScheduledWake | None:
        """Fetch a wake by id, regardless of status. ``None`` if missing."""
        if not wake_id:
            return None
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT * FROM scheduled_wakes WHERE id = ?",
                (wake_id,),
            ).fetchone()
        if row is None:
            return None
        return _row_to_wake(row)


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------


class ScheduledWakeScheduler:
    """Polls :class:`ScheduledWakeStore` and dispatches due wakes.

    Lifecycle mirrors :class:`harness.loop.heartbeat.HeartbeatScheduler`:
    construct → ``await start()`` once → ``await stop()`` on shutdown.
    Both ``start`` and ``stop`` are idempotent.

    Concurrency model: on every tick we claim every due wake (in one
    atomic transaction via :meth:`ScheduledWakeStore.get_due_wakes`) and
    then dispatch them concurrently with :func:`asyncio.gather`. A
    handler exception is logged and swallowed — a misbehaving runtime
    must not bring the scheduler down.
    """

    def __init__(
        self,
        store: ScheduledWakeStore,
        trigger_handler: TriggerHandler,
        *,
        tick_interval_seconds: float = DEFAULT_TICK_INTERVAL_SECONDS,
    ):
        if store is None:
            raise ValueError("store is required")
        if trigger_handler is None:
            raise ValueError("trigger_handler is required")
        if tick_interval_seconds <= 0:
            raise ValueError("tick_interval_seconds must be > 0")
        self._store = store
        self._handler = trigger_handler
        self._tick_interval = tick_interval_seconds
        self._task: asyncio.Task | None = None
        self._stopped = asyncio.Event()

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    async def start(self) -> None:
        """Start the tick loop. Idempotent — second call while running is a no-op."""
        if self._task is not None and not self._task.done():
            return
        self._stopped.clear()
        self._task = asyncio.create_task(self._run(), name="scheduled-wake-scheduler")

    async def stop(self) -> None:
        """Signal the loop to exit and wait for the task to finish."""
        self._stopped.set()
        task = self._task
        self._task = None
        if task is None:
            return
        try:
            await asyncio.wait_for(task, timeout=5.0)
        except TimeoutError:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    # ------------------------------------------------------------------ #
    # Tick loop
    # ------------------------------------------------------------------ #

    async def _run(self) -> None:
        """Long-lived tick loop. Survives handler exceptions; exits on stop."""
        while not self._stopped.is_set():
            try:
                await self._tick()
            except Exception as exc:
                # Defense in depth — the per-handler try/except inside
                # ``_dispatch`` should catch handler errors; this catches
                # store-side errors (e.g. a sqlite disk error during the
                # claim transaction). Either way: log and keep ticking.
                logger.error("scheduled-wake tick failed: %s", exc)
            try:
                await asyncio.wait_for(
                    self._stopped.wait(), timeout=self._tick_interval
                )
            except TimeoutError:
                continue

    async def _tick(self) -> None:
        """One tick: claim due wakes + dispatch them concurrently."""
        now = time.time()
        due = self._store.get_due_wakes(now=now)
        if not due:
            return
        logger.info("scheduled-wake: claimed %d due wake(s)", len(due))
        # Dispatch concurrently. ``return_exceptions=True`` keeps gather
        # from raising — we surface failures via the per-task try/except
        # inside ``_dispatch``.
        await asyncio.gather(
            *(self._dispatch(wake) for wake in due),
            return_exceptions=True,
        )

    async def _dispatch(self, wake: ScheduledWake) -> None:
        """Run the trigger handler for one fired wake."""
        trigger = Trigger(
            type=TriggerType.SCHEDULED_WAKE,
            agent_id=wake.agent_id,
            payload={
                "wake_id": wake.id,
                "note": wake.note,
                "scheduled_at": wake.created_at,
                "wake_at": wake.wake_at,
            },
        )
        try:
            await self._handler(trigger)
        except Exception as exc:
            # Same fail-silent shape as the heartbeat scheduler — handler
            # errors must never kill the tick loop. Hermes' cron tick has
            # the same pattern at scheduler.py:1864.
            logger.error(
                "scheduled-wake handler failed for wake_id=%s agent_id=%s: %s",
                wake.id, wake.agent_id, exc,
            )


__all__ = [
    "DEFAULT_TICK_INTERVAL_SECONDS",
    "MAX_NOTE_LENGTH",
    "MAX_PENDING_PER_AGENT",
    "ScheduledWake",
    "ScheduledWakeScheduler",
    "ScheduledWakeStore",
    "ScheduledWakeStoreError",
    "TriggerHandler",
]

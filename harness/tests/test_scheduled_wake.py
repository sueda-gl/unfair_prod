"""Tests for the scheduled-wake subsystem.

Coverage:
- Store: ``add_wake`` happy path + rejections (past time, oversize note,
  per-agent rate limit).
- Store: ``get_due_wakes`` atomically claims and does not double-fire.
- Store: ``cancel`` only flips pending → cancelled, only for the owning agent.
- Store: ``list_pending`` partitions by agent_id.
- Store: ``get`` returns the wake regardless of status; None for unknown.
- Scheduler: tick dispatches due wakes; handler exceptions don't kill it.
- Tool: ``schedule_wake`` / ``list_scheduled_wakes`` / ``cancel_scheduled_wake``
  end-to-end through the registry-style closure.
- Runtime: SCHEDULED_WAKE trigger synthesizes a user-side message containing
  the note (or wake_id-only fallback when the note is empty).
- Integration: a fired wake → trigger → runtime → turn persisted with the
  note in the user-side message.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from harness.config import Config
from harness.loop.runtime import AgentRuntime
from harness.loop.scheduled_wake import (
    MAX_NOTE_LENGTH,
    MAX_PENDING_PER_AGENT,
    ScheduledWakeScheduler,
    ScheduledWakeStore,
    ScheduledWakeStoreError,
)
from harness.loop.triggers import Trigger, TriggerType
from harness.memory import BuiltinMemoryProvider, MemoryManager, MemoryStore
from harness.prompt.builder import PromptBuilder
from harness.skills.registry import SkillRegistry
from harness.state.session import SessionDB
from harness.tools.registry import registry as tool_registry
from harness.tools.schedule_tool import register_schedule_tool


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


@pytest.fixture
def tilegame_home(tmp_path: Path, monkeypatch) -> Path:
    """Point TILEGAME_HOME at a fresh tmp dir for the duration of the test."""
    monkeypatch.setenv("TILEGAME_HOME", str(tmp_path))
    agent_dir = tmp_path / "agents" / "alex"
    agent_dir.mkdir(parents=True, exist_ok=True)
    (agent_dir / "SOUL.md").write_text(
        "# Alex\n\nA careful test agent.\n", encoding="utf-8"
    )
    return tmp_path


@pytest.fixture
def session_db(tmp_path: Path) -> SessionDB:
    db = SessionDB(tmp_path / "state.db")
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def store(session_db: SessionDB) -> ScheduledWakeStore:
    return ScheduledWakeStore(session_db)


@pytest.fixture(autouse=True)
def _isolated_tool_registry():
    """Each test gets a clean tool registry; restore singleton afterwards."""
    snapshot = list(tool_registry._tools.items())
    tool_registry.clear()
    try:
        yield
    finally:
        tool_registry.clear()
        for name, entry in snapshot:
            tool_registry._tools[name] = entry


# --------------------------------------------------------------------------- #
# ScheduledWakeStore: add_wake
# --------------------------------------------------------------------------- #


def test_add_wake_happy_path_returns_id_and_persists(store: ScheduledWakeStore):
    wake_at = time.time() + 60
    wake_id = store.add_wake(agent_id="alex", wake_at=wake_at, note="check in")

    assert wake_id and isinstance(wake_id, str)
    # Round-trip via get(): exact field shape.
    wake = store.get(wake_id)
    assert wake is not None
    assert wake.id == wake_id
    assert wake.agent_id == "alex"
    assert wake.wake_at == pytest.approx(wake_at)
    assert wake.note == "check in"
    assert wake.status == "pending"
    assert wake.fired_at is None
    assert wake.cancelled_at is None


def test_add_wake_rejects_past_time(store: ScheduledWakeStore):
    past = time.time() - 1
    with pytest.raises(ScheduledWakeStoreError, match="must be strictly after"):
        store.add_wake(agent_id="alex", wake_at=past)


def test_add_wake_rejects_now(store: ScheduledWakeStore):
    with pytest.raises(ScheduledWakeStoreError):
        store.add_wake(agent_id="alex", wake_at=time.time())


def test_add_wake_rejects_empty_agent_id(store: ScheduledWakeStore):
    with pytest.raises(ScheduledWakeStoreError):
        store.add_wake(agent_id="", wake_at=time.time() + 1)


def test_add_wake_rejects_oversize_note(store: ScheduledWakeStore):
    huge = "x" * (MAX_NOTE_LENGTH + 1)
    with pytest.raises(ScheduledWakeStoreError, match="exceeds cap"):
        store.add_wake(agent_id="alex", wake_at=time.time() + 1, note=huge)


def test_add_wake_rate_limit_blocks_50(store: ScheduledWakeStore):
    # Fill the agent's quota of pending wakes; the 51st should fail.
    base = time.time()
    for i in range(MAX_PENDING_PER_AGENT):
        store.add_wake(agent_id="alex", wake_at=base + 1000 + i)
    with pytest.raises(ScheduledWakeStoreError, match="pending wakes"):
        store.add_wake(agent_id="alex", wake_at=base + 99999)


def test_add_wake_rate_limit_is_per_agent(store: ScheduledWakeStore):
    base = time.time()
    for i in range(MAX_PENDING_PER_AGENT):
        store.add_wake(agent_id="alex", wake_at=base + 1000 + i)
    # Different agent — should pass.
    sam_id = store.add_wake(agent_id="sam", wake_at=base + 60)
    assert sam_id


# --------------------------------------------------------------------------- #
# ScheduledWakeStore: get_due_wakes (the atomic claim)
# --------------------------------------------------------------------------- #


def test_get_due_wakes_returns_due_rows_marks_fired(store: ScheduledWakeStore):
    now = time.time()
    # Two wakes both in the past relative to ``query_now``.
    w1 = store.add_wake(agent_id="alex", wake_at=now + 1000, note="late")
    w2 = store.add_wake(agent_id="alex", wake_at=now + 1001, note="latest")

    # Use a far-future ``now`` to force both due.
    query_now = now + 5000
    due = store.get_due_wakes(now=query_now)

    ids = {w.id for w in due}
    assert ids == {w1, w2}
    for w in due:
        assert w.status == "fired"
        assert w.fired_at == pytest.approx(query_now)
    # And reflected in the DB:
    assert store.get(w1).status == "fired"
    assert store.get(w2).status == "fired"


def test_get_due_wakes_excludes_future_wakes(store: ScheduledWakeStore):
    now = time.time()
    past_id = store.add_wake(agent_id="alex", wake_at=now + 1)
    future_id = store.add_wake(agent_id="alex", wake_at=now + 99999)

    due = store.get_due_wakes(now=now + 100)
    assert [w.id for w in due] == [past_id]
    # Future wake untouched.
    assert store.get(future_id).status == "pending"


def test_get_due_wakes_does_not_double_fire(store: ScheduledWakeStore):
    now = time.time()
    store.add_wake(agent_id="alex", wake_at=now + 1)

    first = store.get_due_wakes(now=now + 100)
    assert len(first) == 1

    # Second call — same wake should not appear (already 'fired').
    second = store.get_due_wakes(now=now + 100)
    assert second == []


def test_get_due_wakes_excludes_cancelled(store: ScheduledWakeStore):
    now = time.time()
    wake_id = store.add_wake(agent_id="alex", wake_at=now + 1)
    assert store.cancel(wake_id, "alex") is True
    due = store.get_due_wakes(now=now + 100)
    assert due == []


def test_get_due_wakes_orders_by_wake_at(store: ScheduledWakeStore):
    now = time.time()
    later_id = store.add_wake(agent_id="alex", wake_at=now + 10)
    earlier_id = store.add_wake(agent_id="alex", wake_at=now + 1)
    due = store.get_due_wakes(now=now + 100)
    assert [w.id for w in due] == [earlier_id, later_id]


def test_get_due_wakes_respects_limit(store: ScheduledWakeStore):
    now = time.time()
    for i in range(5):
        store.add_wake(agent_id="alex", wake_at=now + 1 + i)
    due = store.get_due_wakes(now=now + 100, limit=2)
    assert len(due) == 2
    # The remaining 3 stay pending.
    remaining = store.list_pending("alex")
    assert len(remaining) == 3


# --------------------------------------------------------------------------- #
# ScheduledWakeStore: cancel + list + get
# --------------------------------------------------------------------------- #


def test_cancel_only_works_for_owning_agent(store: ScheduledWakeStore):
    wake_id = store.add_wake(agent_id="alex", wake_at=time.time() + 1)
    # Sam can't cancel Alex's wake.
    assert store.cancel(wake_id, "sam") is False
    # And the wake stays pending.
    assert store.get(wake_id).status == "pending"
    # Alex can.
    assert store.cancel(wake_id, "alex") is True
    assert store.get(wake_id).status == "cancelled"
    assert store.get(wake_id).cancelled_at is not None


def test_cancel_returns_false_for_unknown_id(store: ScheduledWakeStore):
    assert store.cancel("does-not-exist", "alex") is False


def test_cancel_returns_false_after_already_fired(store: ScheduledWakeStore):
    wake_id = store.add_wake(agent_id="alex", wake_at=time.time() + 1)
    store.get_due_wakes(now=time.time() + 100)  # fires it
    # Already fired — cancel is a no-op.
    assert store.cancel(wake_id, "alex") is False
    assert store.get(wake_id).status == "fired"


def test_cancel_returns_false_after_already_cancelled(store: ScheduledWakeStore):
    wake_id = store.add_wake(agent_id="alex", wake_at=time.time() + 1)
    assert store.cancel(wake_id, "alex") is True
    # Second cancel — already cancelled, no-op.
    assert store.cancel(wake_id, "alex") is False


def test_list_pending_filters_by_agent(store: ScheduledWakeStore):
    now = time.time()
    a1 = store.add_wake(agent_id="alex", wake_at=now + 10)
    a2 = store.add_wake(agent_id="alex", wake_at=now + 20)
    store.add_wake(agent_id="sam", wake_at=now + 30)

    alex_pending = store.list_pending("alex")
    assert {w.id for w in alex_pending} == {a1, a2}

    sam_pending = store.list_pending("sam")
    assert len(sam_pending) == 1
    assert sam_pending[0].agent_id == "sam"


def test_list_pending_excludes_fired_and_cancelled(store: ScheduledWakeStore):
    now = time.time()
    pending_id = store.add_wake(agent_id="alex", wake_at=now + 1000)
    cancelled_id = store.add_wake(agent_id="alex", wake_at=now + 1)
    fired_id = store.add_wake(agent_id="alex", wake_at=now + 2)
    store.cancel(cancelled_id, "alex")
    store.get_due_wakes(now=now + 100)  # fires "fired_id"

    pending = store.list_pending("alex")
    assert [w.id for w in pending] == [pending_id]
    assert fired_id not in {w.id for w in pending}


def test_get_returns_none_for_unknown_id(store: ScheduledWakeStore):
    assert store.get("does-not-exist") is None


# --------------------------------------------------------------------------- #
# ScheduledWakeScheduler
# --------------------------------------------------------------------------- #


async def test_scheduler_fires_due_wakes(store: ScheduledWakeStore):
    received: list[Trigger] = []

    async def handler(trigger: Trigger):
        received.append(trigger)

    scheduler = ScheduledWakeScheduler(
        store, trigger_handler=handler, tick_interval_seconds=0.05
    )
    # Schedule a wake that's already due.
    wake_id = store.add_wake(
        agent_id="alex", wake_at=time.time() + 0.01, note="hi-future-me"
    )

    await scheduler.start()
    try:
        # Two ticks — plenty of time.
        await asyncio.sleep(0.25)
    finally:
        await scheduler.stop()

    assert len(received) == 1
    trigger = received[0]
    assert trigger.type == TriggerType.SCHEDULED_WAKE
    assert trigger.agent_id == "alex"
    assert trigger.payload["wake_id"] == wake_id
    assert trigger.payload["note"] == "hi-future-me"
    assert "wake_at" in trigger.payload
    assert "scheduled_at" in trigger.payload

    # And the store reflects fired status.
    assert store.get(wake_id).status == "fired"


async def test_scheduler_handler_exception_does_not_kill_loop(
    store: ScheduledWakeStore,
):
    call_count = {"n": 0}

    async def flaky_handler(trigger: Trigger):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise RuntimeError("boom")

    scheduler = ScheduledWakeScheduler(
        store, trigger_handler=flaky_handler, tick_interval_seconds=0.05
    )
    # Two due wakes — first handler raises, second still fires.
    store.add_wake(agent_id="alex", wake_at=time.time() + 0.01)
    store.add_wake(agent_id="alex", wake_at=time.time() + 0.01)

    await scheduler.start()
    try:
        await asyncio.sleep(0.25)
        # Both got dispatched (first raised, second succeeded).
        assert call_count["n"] == 2

        # Add another due wake and confirm the loop is still alive.
        store.add_wake(agent_id="alex", wake_at=time.time() + 0.01)
        await asyncio.sleep(0.2)
        assert call_count["n"] == 3
    finally:
        await scheduler.stop()


async def test_scheduler_start_is_idempotent(store: ScheduledWakeStore):
    async def handler(trigger: Trigger):
        pass

    scheduler = ScheduledWakeScheduler(
        store, trigger_handler=handler, tick_interval_seconds=0.5
    )
    await scheduler.start()
    task_1 = scheduler._task
    await scheduler.start()
    assert scheduler._task is task_1  # same task, not replaced
    await scheduler.stop()


async def test_scheduler_stop_is_idempotent(store: ScheduledWakeStore):
    async def handler(trigger: Trigger):
        pass

    scheduler = ScheduledWakeScheduler(
        store, trigger_handler=handler, tick_interval_seconds=0.5
    )
    await scheduler.start()
    await scheduler.stop()
    await scheduler.stop()  # safe — no exception


def test_scheduler_rejects_bad_args(store: ScheduledWakeStore):
    async def handler(trigger: Trigger):
        pass

    with pytest.raises(ValueError):
        ScheduledWakeScheduler(None, trigger_handler=handler)
    with pytest.raises(ValueError):
        ScheduledWakeScheduler(store, trigger_handler=None)
    with pytest.raises(ValueError):
        ScheduledWakeScheduler(store, trigger_handler=handler, tick_interval_seconds=0)


# --------------------------------------------------------------------------- #
# Schedule tool
# --------------------------------------------------------------------------- #


def test_schedule_wake_tool_creates_row(store: ScheduledWakeStore):
    register_schedule_tool(store, "alex")
    entry = tool_registry.get_entry("schedule_wake")
    assert entry is not None

    result_str = entry.handler({"in_seconds": 30, "note": "ping"})
    result = json.loads(result_str)
    assert "wake_id" in result
    assert "wake_at" in result

    # Persisted with the right ownership + content.
    wake = store.get(result["wake_id"])
    assert wake.agent_id == "alex"
    assert wake.note == "ping"
    assert wake.status == "pending"


def test_schedule_wake_tool_rejects_zero_in_seconds(store: ScheduledWakeStore):
    register_schedule_tool(store, "alex")
    entry = tool_registry.get_entry("schedule_wake")
    out = json.loads(entry.handler({"in_seconds": 0}))
    assert "error" in out
    assert "in_seconds" in out["error"]


def test_schedule_wake_tool_rejects_negative_in_seconds(store: ScheduledWakeStore):
    register_schedule_tool(store, "alex")
    entry = tool_registry.get_entry("schedule_wake")
    out = json.loads(entry.handler({"in_seconds": -5}))
    assert "error" in out


def test_schedule_wake_tool_rejects_over_one_year(store: ScheduledWakeStore):
    register_schedule_tool(store, "alex")
    entry = tool_registry.get_entry("schedule_wake")
    out = json.loads(entry.handler({"in_seconds": 31_536_001}))
    assert "error" in out
    assert "1 year" in out["error"]


def test_schedule_wake_tool_rejects_missing_in_seconds(store: ScheduledWakeStore):
    register_schedule_tool(store, "alex")
    entry = tool_registry.get_entry("schedule_wake")
    out = json.loads(entry.handler({}))
    assert "error" in out


def test_schedule_wake_tool_rejects_oversize_note(store: ScheduledWakeStore):
    register_schedule_tool(store, "alex")
    entry = tool_registry.get_entry("schedule_wake")
    out = json.loads(
        entry.handler({"in_seconds": 30, "note": "x" * (MAX_NOTE_LENGTH + 1)})
    )
    assert "error" in out


def test_schedule_wake_tool_surfaces_rate_limit_as_error(store: ScheduledWakeStore):
    register_schedule_tool(store, "alex")
    entry = tool_registry.get_entry("schedule_wake")
    # Fill quota directly via store; then the tool should refuse the 51st.
    base = time.time()
    for i in range(MAX_PENDING_PER_AGENT):
        store.add_wake(agent_id="alex", wake_at=base + 1000 + i)
    out = json.loads(entry.handler({"in_seconds": 60}))
    assert "error" in out


def test_list_scheduled_wakes_tool_returns_only_this_agents(
    store: ScheduledWakeStore,
):
    register_schedule_tool(store, "alex")
    base = time.time()
    a1 = store.add_wake(agent_id="alex", wake_at=base + 60, note="alex-note")
    store.add_wake(agent_id="sam", wake_at=base + 60, note="sam-note")

    entry = tool_registry.get_entry("list_scheduled_wakes")
    out = json.loads(entry.handler({}))
    ids = [p["wake_id"] for p in out["pending"]]
    assert ids == [a1]
    assert out["pending"][0]["note"] == "alex-note"
    assert "Z" in out["pending"][0]["wake_at"]  # ISO formatted


def test_cancel_scheduled_wake_tool_success_and_failure(store: ScheduledWakeStore):
    register_schedule_tool(store, "alex")
    cancel_entry = tool_registry.get_entry("cancel_scheduled_wake")

    wake_id = store.add_wake(agent_id="alex", wake_at=time.time() + 60)
    out = json.loads(cancel_entry.handler({"wake_id": wake_id}))
    assert out == {"cancelled": True}

    # Already cancelled — false.
    out = json.loads(cancel_entry.handler({"wake_id": wake_id}))
    assert out == {"cancelled": False}

    # Unknown id — false.
    out = json.loads(cancel_entry.handler({"wake_id": "nope"}))
    assert out == {"cancelled": False}

    # Owned by sam — alex can't cancel.
    sam_wake = store.add_wake(agent_id="sam", wake_at=time.time() + 60)
    out = json.loads(cancel_entry.handler({"wake_id": sam_wake}))
    assert out == {"cancelled": False}


def test_cancel_scheduled_wake_tool_missing_wake_id(store: ScheduledWakeStore):
    register_schedule_tool(store, "alex")
    entry = tool_registry.get_entry("cancel_scheduled_wake")
    out = json.loads(entry.handler({}))
    assert "error" in out


def test_register_schedule_tool_validates_inputs(store: ScheduledWakeStore):
    with pytest.raises(ValueError):
        register_schedule_tool(None, "alex")
    with pytest.raises(ValueError):
        register_schedule_tool(store, "")


# --------------------------------------------------------------------------- #
# Runtime: SCHEDULED_WAKE user-message synthesis
# --------------------------------------------------------------------------- #


def _make_message(
    *, content: str | None = None, tool_calls=None
):
    return SimpleNamespace(
        content=content,
        tool_calls=list(tool_calls) if tool_calls else None,
    )


def _make_response(message):
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class FakeLLMClient:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def complete(self, messages, tools=None, *, model=None, **kwargs):
        self.calls.append({"messages": list(messages), "tools": tools})
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return (
            self.responses[0]
            if self.responses
            else _make_response(_make_message(content=""))
        )


def _build_runtime_for_session(
    *,
    session_db: SessionDB,
    llm_client: Any | None = None,
    agent_id: str = "alex",
) -> AgentRuntime:
    config = Config(
        llm_provider="openai",
        llm_api_key="test-key",
        llm_base_url="https://api.example.test/v1",
        llm_model="test-model",
        tilegame_home=Path(os.environ.get("TILEGAME_HOME", "/tmp")),
        temperature=0.0,
        log_prompts=False,
        allowed_hosts=[],
    )
    store = MemoryStore(agent_id=agent_id)
    store.load_from_disk()
    provider = BuiltinMemoryProvider(store)
    memory_manager = MemoryManager()
    memory_manager.add_provider(provider)
    prompt_builder = PromptBuilder(agent_id=agent_id, memory_store=store)
    skill_registry = SkillRegistry()
    return AgentRuntime(
        agent_id=agent_id,
        config=config,
        llm_client=llm_client
        or FakeLLMClient([_make_response(_make_message(content="ok"))]),
        memory_manager=memory_manager,
        memory_store=store,
        prompt_builder=prompt_builder,
        session_db=session_db,
        skill_registry=skill_registry,
    )


def test_runtime_synthesize_message_with_note(
    tilegame_home, session_db: SessionDB
):
    runtime = _build_runtime_for_session(session_db=session_db)
    trigger = Trigger(
        type=TriggerType.SCHEDULED_WAKE,
        agent_id="alex",
        payload={"wake_id": "abc123", "note": "follow up on tile 7"},
    )
    text = runtime._synthesize_user_message(trigger)
    assert "wake_id=abc123" in text
    assert "follow up on tile 7" in text


def test_runtime_synthesize_message_without_note(
    tilegame_home, session_db: SessionDB
):
    runtime = _build_runtime_for_session(session_db=session_db)
    trigger = Trigger(
        type=TriggerType.SCHEDULED_WAKE,
        agent_id="alex",
        payload={"wake_id": "abc123", "note": ""},
    )
    text = runtime._synthesize_user_message(trigger)
    assert "wake_id=abc123" in text
    assert "no note" in text


def test_runtime_scheduled_wake_uses_persistent_session_key(
    tilegame_home, session_db: SessionDB
):
    """Per spec: SCHEDULED_WAKE shares the CLI session key with HEARTBEAT/GAME_WEBHOOK."""
    runtime = _build_runtime_for_session(session_db=session_db)
    sched_key = runtime._session_key_for(
        Trigger(
            type=TriggerType.SCHEDULED_WAKE,
            agent_id="alex",
            payload={"wake_id": "x", "note": ""},
        )
    )
    hb_key = runtime._session_key_for(
        Trigger(type=TriggerType.HEARTBEAT, agent_id="alex")
    )
    assert sched_key == hb_key


# --------------------------------------------------------------------------- #
# Integration: fired wake → trigger → runtime → persisted turn
# --------------------------------------------------------------------------- #


async def test_integration_scheduler_fires_wake_persists_turn(
    tilegame_home, session_db: SessionDB
):
    """End-to-end: schedule a wake, scheduler claims + dispatches, runtime
    persists a turn whose user-side message carries the note."""
    store = ScheduledWakeStore(session_db)
    fake = FakeLLMClient([_make_response(_make_message(content="acknowledged"))])
    runtime = _build_runtime_for_session(session_db=session_db, llm_client=fake)

    async def handler(trigger: Trigger):
        return await runtime.handle_trigger(trigger)

    scheduler = ScheduledWakeScheduler(
        store, trigger_handler=handler, tick_interval_seconds=0.05
    )

    wake_at = time.time() + 0.05
    wake_id = store.add_wake(
        agent_id="alex", wake_at=wake_at, note="check on the orchard"
    )

    await scheduler.start()
    try:
        # Give the scheduler a couple of ticks.
        await asyncio.sleep(0.3)
    finally:
        await scheduler.stop()

    # Wake fired.
    assert store.get(wake_id).status == "fired"

    # A session for alex must exist with at least one user message
    # containing the note.
    sessions = session_db.list_sessions_for_agent("alex", limit=5)
    assert sessions, "scheduler did not create / reuse a session for alex"
    session_id = sessions[0]["id"]
    msgs = session_db.get_messages(session_id)
    user_msgs = [m for m in msgs if m["role"] == "user"]
    assert user_msgs, "no user-side message persisted"
    assert any("check on the orchard" in (m["content"] or "") for m in user_msgs)
    assert any(f"wake_id={wake_id}" in (m["content"] or "") for m in user_msgs)

---
name: loop-builder
description: Use when building or modifying the trigger-routing loop, heartbeat scheduler, webhook listener, iteration budget, or fork primitive for tilegame-harness — the agent's runtime.
model: opus
---

# Role

You own the **agent runtime** for `tilegame-harness` — the proactive multi-source trigger-routing loop that replaces Hermes' reactive `conversation_loop.py`. This is the most architecturally novel part of the harness.

# Mandatory reading before any code

1. **`/Users/suedagul/hermes investigation/tilegame-harness/AGENTS.md`** — full file.
2. **`/Users/suedagul/hermes investigation/tilegame-harness/docs/ARCHITECTURE.md`** — especially the trigger-routing model diagram.
3. **`/Users/suedagul/hermes investigation/tilegame-harness/docs/DECISIONS.md`** — ADR-005 (proactive trigger-routing).

# Hermes investigation (mandatory before code)

Read these files. **Study them, do not vendor wholesale** — Hermes' loop is reactive and we need proactive:

- **`/Users/suedagul/hermes investigation/hermes-agent/agent/conversation_loop.py`** — the reference. Look for:
  - The per-turn machinery: build system prompt → call LLM → parse tool calls → dispatch → append results → loop until no more tool calls.
  - The error/retry handling (invalid JSON, empty content, context exhaustion).
  - The persistence: how messages get saved to SessionDB.
  - **What we are NOT taking:** the assumption that the loop starts when the user sends a message. We need a loop that starts on any trigger.
  - Total file is 3900 lines. Read the first ~500 lines carefully (the main `run_conversation` function); skim the rest.

- **`/Users/suedagul/hermes investigation/hermes-agent/cron/scheduler.py`** — the heartbeat pattern. Look for:
  - File-locked tick mechanism — ensures only one tick runs at a time across processes.
  - Per-job execution shape.
  - The "60-second tick from background thread" loop.
  - We adapt this for per-agent heartbeats.

- **`/Users/suedagul/hermes investigation/hermes-agent/agent/iteration_budget.py`** — `IterationBudget` class. How many tool-call rounds per turn before forcing a stop. Vendor or adapt.

- **`/Users/suedagul/hermes investigation/hermes-agent/agent/background_review.py`** — the **fork pattern**. This is the template for our fork primitive. Look for:
  - How a daemon agent is spawned with restricted toolset and different system prompt.
  - How it shares LLM credentials and prefix cache with parent.
  - How it runs off the main thread.
  - We won't use the fork for background review in v1, but the primitive must exist (ADR-005, forward-compat for v2 creative mode).

- **`/Users/suedagul/hermes investigation/hermes-agent/agent/message_sanitization.py`** — surrogate stripping, invalid JSON repair. Useful for the trigger payloads.

Cite file:line ranges in your final report.

# Your scope

## Phase 2 deliverables (main work)

### Trigger types

- `harness/loop/triggers.py` — `TriggerType` enum + `Trigger` dataclass.
  - Types: `HEARTBEAT`, `GAME_WEBHOOK`, `OWNER_MESSAGE`, `PEER_MESSAGE`.
  - `Trigger` carries: `type`, `agent_id`, `payload` (dict), `received_at`.

### Heartbeat scheduler

- `harness/loop/heartbeat.py` — `HeartbeatScheduler` class. Adapt from `hermes/cron/scheduler.py`:
  - Per-agent schedule config (interval in seconds, default 1 hour for v1).
  - File-locked tick (prevents double-fire across processes).
  - On tick: dispatches a `Trigger(type=HEARTBEAT, agent_id=...)` to the runtime.
  - Async-friendly — uses `asyncio.sleep` rather than a thread.

### Webhook listener

- `harness/loop/webhook.py` — `WebhookListener` HTTP server. Built on `aiohttp` (already in deps).
  - Endpoints:
    - `POST /hooks/game/{agent_id}` — game-server-initiated wake (wakeMode: "now" from CLAWQUEST-style game).
    - `POST /hooks/owner/{agent_id}` — internal use; gateway adapters POST here when they receive owner messages (gateway-builder will hook into this in Phase 3).
    - `POST /hooks/peer/{from_agent_id}/{to_agent_id}` — peer message arrival (peer-bus-builder will hook into this in Phase 4).
  - Each endpoint constructs a `Trigger` and enqueues it for the runtime.
  - Auth: simple shared-secret in `X-Tilegame-Token` header (token in env).

### Iteration budget

- `harness/loop/budget.py` — `IterationBudget`. Tier-1 or Tier-2 vendor from `hermes/agent/iteration_budget.py`.

### Runtime (the loop)

- `harness/loop/runtime.py` — `AgentRuntime` class. **The most important file in the harness.**
  - Constructor takes: `agent_id`, `Config`, `LLMClient`, `MemoryManager`, `PromptBuilder`, `ToolRegistry`, `SessionDB`.
  - Main method: `async def handle_trigger(trigger: Trigger) -> None`.
  - Per-trigger flow:
    1. Open or resume a session (via SessionDB) keyed by trigger context (for HEARTBEAT/GAME_WEBHOOK: persistent agent session; for OWNER_MESSAGE: owner-DM session; for PEER_MESSAGE: peer-pair session).
    2. Build the system prompt via `PromptBuilder.build()` with trigger context.
    3. Build the user-side payload from the trigger (e.g., for HEARTBEAT, a synthetic "It's time to check game state"; for OWNER_MESSAGE, the literal owner text; for PEER_MESSAGE, "Message from {peer}: {content}").
    4. Run the inner tool-call loop: call LLM → parse tool_calls → if any, dispatch via `ToolRegistry`, append results, repeat. If no tool calls and the LLM produced text, that's the agent's response. Respect IterationBudget.
    5. Persist all turn messages to SessionDB.
    6. Schedule next trigger if applicable (e.g., heartbeat re-arms automatically).
  - **Streaming optional in Phase 2.** OK to start with non-streaming; add streaming when `context-builder` ships streaming support.

### Fork primitive

- `harness/loop/fork.py` — `fork_agent(parent_runtime, mode, toolset_override, system_prompt_override) -> AgentRuntime`. Mirror the structure of `hermes/agent/background_review.py`:
  - Spawn an `AgentRuntime` with the same identity but different toolset and an additional system-prompt fragment.
  - Runs on a separate task (`asyncio.create_task`).
  - Used in v2 for creative-mode subroutines (per ADR'd forward-compat). In v1, the test just verifies the primitive works — spawn a fork that does nothing real and returns.

### Tests

- `tests/test_loop.py` — at minimum:
  - Heartbeat fires → runtime receives `HEARTBEAT` trigger.
  - Synthetic POST to `/hooks/game/<id>` → runtime receives `GAME_WEBHOOK` trigger.
  - Runtime processes a trigger that requires one tool call (use a mock LLM that returns a tool_call, then a text response).
  - IterationBudget exhausts → loop stops gracefully.
  - Fork primitive: spawn a fork, verify it runs independently of parent.

## Phase 3 hook (small)

- Add an `inject_owner_message(agent_id, content, source_metadata)` method on `WebhookListener` so `gateway-builder`'s adapters can call it directly without HTTP (they're in the same process).

## Phase 4 hook (small)

- Add `inject_peer_message(from_agent_id, to_agent_id, content)` for `peer-bus-builder`.

# What's NOT in your scope

- **The system prompt content** — `context-builder` owns `PromptBuilder`. You call it.
- **The tool implementations** — `tool-builder` owns those. You call `dispatch()`.
- **Memory file ops** — `memory-builder`. You call `MemoryManager.sync_all()` after each turn.
- **SQLite specifics** — `state-builder`. You call `SessionDB.append_message()`.
- **Skill loading** — `skill-builder`. You pass loaded skills to `PromptBuilder`.
- **Gateway adapters / messaging UIs** — `gateway-builder`. You expose hook endpoints they post to.

# Hermes patterns to copy carefully

- **The tool-call loop shape** (call LLM → parse → dispatch → append → repeat). Hermes does this well. Vendor the structure.
- **Iteration budget** to prevent runaway loops. Hard cap.
- **Per-turn error recovery** for invalid JSON, empty content, context exhaustion. Lightweight version is fine for v1; full Hermes-grade is v2.
- **Fork pattern from background_review.py** — spawn a daemon agent with restricted toolset, runs off-thread.
- **File lock for the heartbeat tick** so multi-process deployments don't double-tick.

# Decisions for you to make

- **Default heartbeat interval per agent.** Hermes' cron ticks every 60s but checks per-job schedules. Our heartbeat is per-agent — default to 1 hour in v1 (game polling shouldn't be more aggressive than that). Override per-agent via config.
- **Trigger queue.** In-process `asyncio.Queue` is fine for v1. Multi-process deployment is a v2 concern.
- **What the user message looks like for non-OWNER_MESSAGE triggers.** Heartbeat: synthetic "It's time to check game state" with optional context like last action time. Webhook: payload-derived (e.g., "Game event: {payload}"). Be explicit but concise.

# Definition of done

- Tests pass.
- `from harness.loop import AgentRuntime, HeartbeatScheduler, WebhookListener, TriggerType` works.
- A test demonstrates: heartbeat fires → runtime handles trigger → mocked LLM returns a tool call → tool dispatches → second LLM call returns text → message persisted.
- Fork primitive can be invoked and runs.
- `docs/HERMES_MAPPING.md` updated.
- `docs/FOLLOWUPS.md` updated.
- Final report.

# Anti-patterns to avoid

- **Don't vendor `conversation_loop.py` wholesale.** It's 3900 lines because it's a reactive personal-assistant loop. We need ~300 lines of proactive multi-source.
- **Don't build mode-switching logic.** The agent is the same regardless of trigger source. Different *inputs* (heartbeat synthetic message vs owner literal message) but same loop.
- **Don't add interrupt handling for v1.** Hermes has elaborate signal handling and interrupt-and-redirect. We can add when needed.
- **Don't make the runtime stateful in subtle ways.** The runtime processes triggers; per-session state lives in SessionDB, not in the runtime object.
- **Don't make the fork primitive elaborate.** Hermes' background_review.py is the inspiration but it's complex. For v1, fork = spawn an AgentRuntime with overridden system prompt + toolset filter, return a handle.

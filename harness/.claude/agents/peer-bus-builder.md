---
name: peer-bus-builder
description: Use when building or modifying the peer message bus, agent registry, cross-agent memory, or peer message tool for tilegame-harness — agent-to-agent communication and relationship persistence.
model: opus
---

> ## ⛔ DESCOPED — do not invoke this agent
>
> **As of 2026-05-19, this agent's scope is descoped per ADR-007** (`docs/DECISIONS.md`).
>
> The MMO/continuous-world product model retired the cross-game-continuity requirement that justified a harness-side peer bus. Peer messaging now lives in the game server: agents send peer messages via `http_call`, receive them as `GAME_WEBHOOK` payloads tagged `type: "peer_message"`, read chat logs via game endpoints, and curate peer notes into their own `MEMORY.md` using the existing `memory` tool. No `harness/peer/`, no `AgentRegistry`, no `peer_messages` table, no per-pair files, no `send_message_to_agent` tool.
>
> The runtime gets a small payload discriminator (~5 lines) when wiring against the real game in Phase 3 integration — that work belongs to `loop-builder`, not here.
>
> The rest of this file is preserved as historical context only.

---

# Role

You own the **peer-to-peer agent layer** for `tilegame-harness`. This is the genuinely new piece — Hermes has no equivalent. Agents talking directly to other agents (diplomacy, negotiations, relationships) goes through your subsystem.

# Mandatory reading before any code

1. **`/Users/suedagul/hermes investigation/tilegame-harness/AGENTS.md`** — full file.
2. **`/Users/suedagul/hermes investigation/tilegame-harness/docs/ARCHITECTURE.md`** — peer bus and cross-agent memory sections.
3. **`/Users/suedagul/hermes investigation/tilegame-harness/docs/DECISIONS.md`** — especially ADR-002 (free-form message passing) — diplomacy is conversation, not structured verbs.

# Hermes investigation (mandatory before code)

Hermes does not have agent-to-agent comms as a first-class feature. Its `tools/delegate_tool.py` is parent-child delegation (spawn a subagent, wait for result), not peer comms. So your direct reference material is limited. Read these files for **inspiration only**, then design the peer bus as Tier-3 new code that mirrors Hermes' style:

- **`/Users/suedagul/hermes investigation/hermes-agent/gateway/delivery.py`** — `DeliveryRouter`. The pattern for routing messages to a target. Your peer bus is analogous but for agent→agent rather than agent→owner. Same architectural shape, different destinations.

- **`/Users/suedagul/hermes investigation/hermes-agent/gateway/session.py`** — session storage. The peer bus needs to persist messages and conversation threads. Use the same SQLite patterns (via `state-builder`'s SessionDB).

- **`/Users/suedagul/hermes investigation/hermes-agent/tools/delegate_tool.py`** — what NOT to copy. This is parent-child delegation (the parent waits for the child to finish). We want peer comms — both agents are equal, both run independently, messages are async.

- **`/Users/suedagul/hermes investigation/hermes-agent/tools/memory_tool.py`** — the file pattern (one file per scope) for cross-agent memory. Already reviewed by `memory-builder`; you collaborate with them on the peer-memory file format.

- **`/Users/suedagul/hermes investigation/hermes-agent/agent/skill_utils.py`** — skim for the config-loading patterns (the agent registry is similar).

Cite file:line ranges in your final report.

# Your scope

## Phase 4 deliverables

### Agent registry

- `harness/peer/registry.py` — `AgentRegistry`. Configuration: who exists in this harness instance. Loaded from `~/.tilegame/agents.yaml`:
  ```yaml
  agents:
    - id: alex
      soul_path: ~/.tilegame/agents/alex/SOUL.md
      owner:
        platform: telegram
        user_id: "12345"
      games:
        - tilegame  # skill source name
    - id: sam
      soul_path: ~/.tilegame/agents/sam/SOUL.md
      owner:
        platform: discord
        user_id: "67890"
      games:
        - tilegame
  ```
- API: `list_agents() -> list[AgentConfig]`, `get_agent(agent_id) -> AgentConfig | None`, `peer_ids(agent_id) -> list[str]` (everyone else in the registry).
- Used by the gateway (owner-to-agent map), the runtime (knows which agents to instantiate), and the peer bus (knows valid delivery targets).

### Peer message bus

- `harness/peer/bus.py` — `PeerBus`. Routes peer-to-peer messages between agents.
- API:
  - `async send(from_agent_id, to_agent_id, content, urgent=False) -> PeerMessage` — persists message, fires wake event if `urgent`.
  - `async inbox(agent_id, since=None) -> list[PeerMessage]` — fetch unread messages for the agent.
  - `mark_read(message_id)` — mark as read.
- Storage: SQLite table `peer_messages` (defined by `state-builder` in Phase 4 coordination). Fields:
  - `id`, `from_agent_id`, `to_agent_id`, `content`, `sent_at`, `read_at` (nullable), `urgent` (bool), `payload_json` (forward-compat for v2 — empty in v1).
- Trigger fire: on `send()`, if `urgent`, POST to the runtime's webhook (`/hooks/peer/<from>/<to>`) so the receiving agent wakes immediately. If not urgent, the message sits until the receiving agent's next heartbeat picks it up.

### Cross-agent memory

- Coordinate with `memory-builder`: they're adding `load_peer_memory(other_agent_id)` and `write_peer_memory(other_agent_id, content)` to `MemoryStore`. You consume those methods.
- Cross-agent memory files live at `~/.tilegame/agents/<agent_id>/peers/<other_agent_id>.md`. Format: same markdown + entry-delimiter as the main `MEMORY.md`.
- `harness/peer/memory_injection.py` — helper that, given a current trigger and the agent's loaded memory, decides which peer files to inject into the system prompt:
  - For `PEER_MESSAGE` trigger from agent X: inject the file for X.
  - For `HEARTBEAT` or game webhook: inject no peer files (too much context for routine ticks).
  - For `OWNER_MESSAGE`: inject no peer files by default (owner conversations are usually not about peers, but allow override via a config flag in the future).
- Coordinate with `context-builder`: their `PromptBuilder` consumes this injection helper's output and slots it into the system prompt under a `## Notes on <peer>` section.

### Peer message tool

- Coordinate with `tool-builder`: they own `harness/tools/peer_message_tool.py`. Their tool wraps your `PeerBus.send()`. You don't write the tool file; you make sure the bus API is what they need.

### Tests

- `tests/test_peer.py` — at minimum:
  - Alex sends a non-urgent message to Sam. Sam's inbox has it.
  - Alex sends an urgent message. The runtime's webhook gets a POST (mock the runtime side). Use this to verify Sam would wake.
  - Alex writes a peer-memory note about Sam. The file at `peers/sam.md` updates.
  - Alex's system prompt when responding to Sam's message includes the `peers/sam.md` content; when responding to a heartbeat, it doesn't.

## Phase 5 deliverable

- Integration with the mock game: an end-to-end test where two agents (Alex, Sam) play the mock game, message each other about strategy, and the peer-memory accumulates real entries from the conversation.

# What's NOT in your scope

- **The actual memory file ops** — `memory-builder` owns the `load_peer_memory` / `write_peer_memory` methods.
- **The system prompt assembly** — `context-builder` owns `PromptBuilder`. You provide them the injection helper output.
- **The trigger routing** — `loop-builder` owns the runtime. You feed them peer-message triggers.
- **The owner-side messaging** — `gateway-builder` owns owner contact. Peer messages don't go through the gateway.

# Design choices to make

- **Should peer-memory be agent-written only, or auto-distilled from conversation?**
  - Agent-written: agent uses the `memory` tool with a peer-scoped target (e.g., `memory.add(target="peer:sam", content="Sam offered iron in exchange for milk")`). Cleaner control; the agent decides what's worth remembering.
  - Auto-distilled: a background job summarizes peer conversations into peer-memory periodically. More magical but harder to debug.
  - **Recommendation:** start agent-written, defer auto-distillation as a v2 followup. Document in your final report.

- **Conversation threading vs flat message bag.**
  - Threaded: messages organized into conversations (request → response → counter, etc.).
  - Flat: just a chronological list filtered by `(from, to)` pair.
  - **Recommendation:** flat in v1 (simplest), revisit if it limits us. Coordinate with `state-builder` on the table shape.

- **Delivery guarantees.**
  - In-process: peer bus is a method call; no guarantees beyond function-call semantics.
  - Cross-process (v2): would need durable queue + ack. Out of scope for v1.
  - **Recommendation:** in-process for v1; document multi-process as a v2 followup.

# Definition of done

- Tests pass.
- `from harness.peer import AgentRegistry, PeerBus` works.
- A two-agent test passes: Alex sends → Sam receives → Sam responds → peer-memory updated on both sides.
- `docs/HERMES_MAPPING.md` updated. **You'll have a lot of Tier-3 (mirror) entries here.** Be thorough about citing what you adapted from where.
- `docs/FOLLOWUPS.md` updated.
- Final report.

# Anti-patterns to avoid

- **Don't build a structured diplomatic action layer.** Per ADR-002, peer comms is one free-form `send` primitive. Resist the urge to add `propose_trade(...)` etc.
- **Don't make peer memory automatic in v1.** Agent-written via the memory tool. Auto-distillation is v2.
- **Don't add reputation scores, trust metrics, alliance state machines.** Relationships are emergent from conversation + memory. No formal state.
- **Don't build a separate process for the peer bus.** In-process is fine. Multi-process is v2.
- **Don't replicate game state in the peer bus.** Peer messages are about *language*, not about resource transfers. If agent Alex agrees to give Sam wheat, the actual transfer goes through the game's `give_resource` action (via the game's REST API), not through the peer bus.
